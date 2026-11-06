from __future__ import annotations

import base64
import json
import os
from datetime import datetime, timezone

from db import Connection


SCHEMA_VERSION = 1
DEFAULT_LIMIT = 200
MAX_LIMIT = 200
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class CursorError(ValueError):
    pass


class ResponseTooLarge(RuntimeError):
    pass


def _now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def encode_cursor(after: int, upper: int | None, snapshot_at: str) -> str:
    raw = json.dumps(
        {"v": 1, "after": after, "upper": upper, "snapshot_at": snapshot_at},
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(value: str) -> dict:
    try:
        if not value or len(value) > 2048:
            raise CursorError("游标为空或过长")
        padded = value + "=" * (-len(value) % 4)
        raw = base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
        cursor = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError, json.JSONDecodeError) as exc:
        raise CursorError("游标格式非法") from exc
    if not isinstance(cursor, dict) or set(cursor) != {"v", "after", "upper", "snapshot_at"}:
        raise CursorError("游标字段非法")
    if type(cursor["v"]) is not int or cursor["v"] != 1:
        raise CursorError("游标版本不支持")
    after, upper = cursor["after"], cursor["upper"]
    if type(after) is not int or after < 0:
        raise CursorError("游标 after 非法")
    if upper is not None and (type(upper) is not int or upper < after):
        raise CursorError("游标 upper 非法")
    try:
        snapshot = datetime.fromisoformat(cursor["snapshot_at"].replace("Z", "+00:00"))
    except (ValueError, AttributeError) as exc:
        raise CursorError("游标 snapshot_at 非法") from exc
    if snapshot.tzinfo is None:
        raise CursorError("游标 snapshot_at 必须带时区")
    return cursor


def _serialize_event(row) -> dict:
    sync_seq, event_kind, payload = row
    if isinstance(payload, str):
        payload = json.loads(payload)
    return {"sync_seq": int(sync_seq), "event_kind": event_kind, **payload}


def read_sync_page(cursor: str | None = None, limit: int = DEFAULT_LIMIT) -> dict:
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit 必须为 1..{MAX_LIMIT}")
    decoded = decode_cursor(cursor) if cursor else None
    with Connection() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COALESCE(max(sync_seq), 0) FROM watchlist_news_sync_event")
            current_upper = int(cur.fetchone()[0])
            if decoded is None:
                after = 0
                upper = current_upper
                snapshot_at = _now()
            else:
                after = decoded["after"]
                upper = decoded["upper"]
                snapshot_at = decoded["snapshot_at"]
                if after > current_upper or (upper is not None and upper > current_upper):
                    raise CursorError("游标超过当前事件上界")
                if upper is None:
                    upper = current_upper
                    snapshot_at = _now()
            cur.execute(
                """
                SELECT sync_seq, event_kind, payload
                FROM watchlist_news_sync_event
                WHERE sync_seq>%s AND sync_seq<=%s
                ORDER BY sync_seq
                LIMIT %s
                """,
                (after, upper, limit + 1),
            )
            rows = cur.fetchall()
        conn.rollback()
    has_more = len(rows) > limit
    rows = rows[:limit]

    def response(page_rows, more):
        next_after = int(page_rows[-1][0]) if page_rows else after
        next_cursor = (
            encode_cursor(next_after, upper, snapshot_at)
            if more else encode_cursor(upper, None, snapshot_at)
        )
        items, sources = [], []
        for row in page_rows:
            event = _serialize_event(row)
            (sources if row[1] == "source" else items).append(event)
        return {
            "schema_version": SCHEMA_VERSION,
            "source_instance": os.environ.get(
                "STOCK_NEWS_SOURCE_INSTANCE", "stock-data-production"),
            "snapshot_at": snapshot_at,
            "next_cursor": next_cursor,
            "has_more": more,
            "sources": sources,
            "items": items,
        }

    result = response(rows, has_more)
    while len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > MAX_RESPONSE_BYTES:
        if len(rows) <= 1:
            raise ResponseTooLarge("单条同步事件超过响应大小上限")
        rows = rows[:-1]
        has_more = True
        result = response(rows, has_more)
    return result
