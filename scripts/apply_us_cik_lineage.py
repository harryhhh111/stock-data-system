"""Apply a reviewed current-CIK migration without rewriting historical facts."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from core.us_security_identity import CikLineageRow, load_cik_lineage
from db import Connection


def _lineage_for(stock_code: str, path: str | Path | None = None) -> CikLineageRow:
    code = stock_code.strip().upper()
    rows = [row for row in load_cik_lineage(path) if row.stock_code == code]
    if len(rows) != 1:
        raise ValueError(f"{code} 必须且只能有一条当前 CIK 迁移登记")
    return rows[0]


def _submissions(cik: str, stock_code: str) -> dict:
    from core import sec_client

    url = f"https://data.sec.gov/submissions/CIK{cik}.json"
    response = sec_client.get(
        url, task="us_cik_lineage", identity=f"{stock_code}/{cik}")
    try:
        data = response.json()
    except ValueError as exc:
        raise ValueError(f"SEC submissions 非 JSON: {url}") from exc
    if str(data.get("cik") or "").zfill(10) != cik:
        raise ValueError(f"SEC submissions CIK 不符: {url}")
    return data


def verify_sec_lineage(entry: CikLineageRow) -> dict:
    previous = _submissions(entry.previous_cik, entry.stock_code)
    current = _submissions(entry.current_cik, entry.stock_code)
    tickers = {str(ticker).upper() for ticker in current.get("tickers", [])}
    if entry.stock_code not in tickers:
        raise ValueError(
            f"SEC 当前主体 {entry.current_cik} 不含 ticker {entry.stock_code}")

    def accessions(data: dict) -> set[str]:
        values = data.get("filings", {}).get("recent", {}).get("accessionNumber")
        if not isinstance(values, list):
            raise ValueError("SEC submissions 缺少 filings.recent.accessionNumber")
        return {str(value) for value in values}

    previous_accessions = accessions(previous)
    current_accessions = accessions(current)
    accession = entry.evidence_accession_no
    if accession not in previous_accessions or accession not in current_accessions:
        raise ValueError(f"共同 accession 未同时出现在新旧 SEC 主体: {accession}")
    return {
        "previous_entity_name": previous.get("name"),
        "current_entity_name": current.get("name"),
        "current_tickers": sorted(tickers),
        "evidence_accession_no": accession,
        "previous_cik": entry.previous_cik,
        "current_cik": entry.current_cik,
    }


def _database_state(conn, entry: CikLineageRow) -> dict:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT stock_code, stock_name, cik FROM stock_info "
            "WHERE stock_code=%s AND market='US'",
            (entry.stock_code,),
        )
        stock = cur.fetchone()
        if stock is None:
            raise ValueError(f"{entry.stock_code} 不在 US stock_info")
        cur.execute(
            "SELECT stock_code, cik FROM stock_info WHERE market='US' "
            "AND cik IN (%s, %s) ORDER BY stock_code",
            (entry.previous_cik, entry.current_cik),
        )
        occupants = [(row[0], row[1]) for row in cur.fetchall()]
        counts = {}
        for table in ("us_filing", "us_financial_fact_version"):
            cur.execute(
                f"SELECT cik, count(*) FROM {table} "
                "WHERE stock_code=%s AND cik IN (%s, %s) GROUP BY cik",
                (entry.stock_code, entry.previous_cik, entry.current_cik),
            )
            counts[table] = {row[0]: row[1] for row in cur.fetchall()}
    current_cik = str(stock[2] or "").zfill(10)
    if current_cik not in {entry.previous_cik, entry.current_cik}:
        raise ValueError(
            f"{entry.stock_code} 当前 CIK {current_cik} 不在登记迁移路径内")
    for owner, cik in occupants:
        if owner != entry.stock_code:
            raise ValueError(f"迁移路径 CIK {cik} 已被 {owner} 占用")
    return {
        "stock_code": stock[0],
        "stock_name": stock[1],
        "database_cik": current_cik,
        "already_applied": current_cik == entry.current_cik,
        "history_counts": counts,
    }


def run_lineage_migration(
    stock_code: str,
    *,
    apply: bool = False,
    lineage_path: str | Path | None = None,
    verify_sec: bool = True,
) -> dict:
    entry = _lineage_for(stock_code, lineage_path)
    sec_evidence = verify_sec_lineage(entry) if verify_sec else {
        "status": "not_run",
        "previous_cik": entry.previous_cik,
        "current_cik": entry.current_cik,
    }
    with Connection() as conn:
        state = _database_state(conn, entry)
        before = state["database_cik"]
        if not apply:
            conn.rollback()
            return {
                "stock_code": entry.stock_code,
                "mode": "preview",
                "status": "already_applied" if state["already_applied"] else "preview_not_applied",
                "database_cik_before": before,
                "database_cik_after": before,
                "target_cik": entry.current_cik,
                "sec_evidence": sec_evidence,
                "history_counts": state["history_counts"],
                "business_writes": 0,
            }
        with conn.cursor() as cur:
            cur.execute("SET LOCAL lock_timeout = '5s'")
            cur.execute("LOCK TABLE stock_info IN SHARE ROW EXCLUSIVE MODE")
        state = _database_state(conn, entry)
        before = state["database_cik"]
        if not state["already_applied"]:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE stock_info SET cik=%s, updated_at=NOW() "
                    "WHERE stock_code=%s AND market='US' AND cik=%s",
                    (entry.current_cik, entry.stock_code, entry.previous_cik),
                )
                if cur.rowcount != 1:
                    raise RuntimeError(f"{entry.stock_code} 当前 CIK 条件更新未完成")
        after = _database_state(conn, entry)
        conn.commit()
    return {
        "stock_code": entry.stock_code,
        "mode": "apply",
        "status": "already_applied" if before == entry.current_cik else "applied",
        "database_cik_before": before,
        "database_cik_after": after["database_cik"],
        "target_cik": entry.current_cik,
        "sec_evidence": sec_evidence,
        "history_counts": after["history_counts"],
        "business_writes": 0 if before == entry.current_cik else 1,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="受控当前 CIK 迁移（默认只预览）")
    parser.add_argument("--stock-code", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--lineage-path")
    args = parser.parse_args()
    result = run_lineage_migration(
        args.stock_code, apply=args.apply, lineage_path=args.lineage_path)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
