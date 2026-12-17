#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from db import Connection, _serialize_original_payload, execute

TICKERS = (
    "AGO", "AMG", "ATR", "CMCSA", "CRL", "IFF", "KKR",
    "KTOS", "MCO", "PFG", "STWD", "VTR", "WTM",
)
DEFAULT_ARCHIVE_ROOT = Path("/lhcos-data/sec_cache_archive/2026-11")


def _content_hash(data: dict) -> str:
    canonical = json.dumps(data, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _changed_paths(original, stored, path="$", out=None) -> list[str]:
    if out is None:
        out = []
    if type(original) is not type(stored):
        return out + [path]
    if isinstance(original, dict):
        if original.keys() != stored.keys():
            return out + [path + ".{keys}"]
        for key in original:
            out = _changed_paths(original[key], stored[key], f"{path}.{key}", out)
    elif isinstance(original, list):
        if len(original) != len(stored):
            return out + [path + ".{length}"]
        for index, (left, right) in enumerate(zip(original, stored)):
            out = _changed_paths(left, right, f"{path}[{index}]", out)
    elif original != stored:
        out.append(path)
    return out


def validate_archive_original(
    stock_code: str,
    stored_hash: str,
    stored_data: dict,
    original: dict,
) -> str:
    original_hash = _content_hash(original)
    if original_hash != stored_hash:
        raise ValueError(
            f"{stock_code}: 归档原文哈希与 snapshot 不匹配: {original_hash} vs {stored_hash}"
        )
    if original.get("facts") != stored_data.get("facts"):
        raise ValueError(f"{stock_code}: 归档原文与 JSONB 的 facts 不一致")
    changed_paths = _changed_paths(original, stored_data)
    if changed_paths != ["$.entityName"]:
        raise ValueError(f"{stock_code}: 差异不限于 entityName: {changed_paths}")
    return original_hash


def collect_candidates(archive_root: Path) -> tuple[list[dict], list[str]]:
    rows = execute(
        """
        SELECT DISTINCT ON (stock_code)
               stock_code, snapshot_id, content_hash, raw_data
        FROM raw_snapshot_version
        WHERE data_type = 'company_facts' AND stock_code = ANY(%s)
        ORDER BY stock_code, fetched_at DESC
        """,
        (list(TICKERS),),
        fetch=True,
    )
    by_stock = {row[0]: row for row in rows}
    errors = [f"{stock}: 缺少 company_facts snapshot" for stock in TICKERS if stock not in by_stock]
    if errors:
        return [], errors

    snapshot_ids = [by_stock[stock][1] for stock in TICKERS]
    existing_rows = execute(
        "SELECT snapshot_id, payload_text, content_hash "
        "FROM raw_snapshot_original_payload WHERE snapshot_id = ANY(%s)",
        (snapshot_ids,),
        fetch=True,
    )
    existing = {row[0]: (row[1], row[2]) for row in existing_rows}
    candidates = []
    for stock in TICKERS:
        _, snapshot_id, stored_hash, stored_data = by_stock[stock]
        archive_path = archive_root / f"{stock}.json"
        try:
            original = json.loads(archive_path.read_text(encoding="utf-8"))
            original_hash = validate_archive_original(stock, stored_hash, stored_data, original)
            payload = _serialize_original_payload(original)
            current = existing.get(snapshot_id)
            if current is not None and current != (payload, stored_hash):
                raise ValueError(f"{stock}: 已有 original payload 与归档原文不一致")
            candidates.append({
                "stock_code": stock,
                "snapshot_id": snapshot_id,
                "content_hash": original_hash,
                "payload_text": payload,
                "status": "existing" if current is not None else "would_insert",
            })
        except Exception as exc:
            errors.append(f"{stock}: {exc}")
    return candidates, errors


def apply_candidates(candidates: list[dict]) -> int:
    inserted = 0
    with Connection() as conn:
        with conn.cursor() as cur:
            for item in candidates:
                if item["status"] == "existing":
                    continue
                cur.execute(
                    """
                    INSERT INTO raw_snapshot_original_payload (
                        snapshot_id, payload_text, content_hash
                    )
                    VALUES (%s, %s, %s)
                    ON CONFLICT (snapshot_id) DO NOTHING
                    """,
                    (item["snapshot_id"], item["payload_text"], item["content_hash"]),
                )
                write_count = cur.rowcount
                cur.execute(
                    "SELECT payload_text, content_hash FROM raw_snapshot_original_payload "
                    "WHERE snapshot_id = %s",
                    (item["snapshot_id"],),
                )
                stored_payload, stored_hash = cur.fetchone()
                if stored_payload != item["payload_text"] or stored_hash != item["content_hash"]:
                    raise RuntimeError(f"{item['stock_code']}: 侧表写入复核失败")
                inserted += write_count
        conn.commit()
    return inserted


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-root", type=Path, default=DEFAULT_ARCHIVE_ROOT)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    candidates, errors = collect_candidates(args.archive_root)
    for item in candidates:
        print(
            f"{item['stock_code']}: snapshot={item['snapshot_id']} "
            f"hash={item['content_hash'][:12]} status={item['status']}"
        )
    for error in errors:
        print(f"ERROR: {error}")
    print(
        f"summary: valid={len(candidates)} errors={len(errors)} "
        f"would_insert={sum(item['status'] == 'would_insert' for item in candidates)} "
        f"existing={sum(item['status'] == 'existing' for item in candidates)}"
    )
    if errors or len(candidates) != len(TICKERS):
        return 1
    if args.apply:
        inserted = apply_candidates(candidates)
        print(f"applied: inserted={inserted} existing={len(candidates) - inserted}")
    else:
        print("dry-run only; no rows written")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
