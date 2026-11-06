from __future__ import annotations

import json
from datetime import datetime, timezone


SOURCE_SEMANTIC_FIELDS = (
    "market", "source_kind", "platform", "issuer_identifier", "entry_url",
    "enabled", "source_status", "status_reason", "parser_version",
    "effective_interval_minutes", "last_attempt_status", "last_error_class",
    "open_gaps", "earliest_gap_start",
)


def _iso(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return str(value)


def _rows(cur):
    columns = [column.name for column in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


def announcement_payload(conn, announcement_id: int) -> dict:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT a.id AS announcement_id, a.market, a.source_id, s.source_kind,
                   s.platform, a.issuer_identifier, s.entry_url,
                   a.source_record_id, a.revision, a.title, a.form_type,
                   a.original_url, a.excerpt, a.content_hash, a.content_nature,
                   a.media_source, a.published_at, a.published_at_precision,
                   a.source_published_raw, a.source_timezone, a.first_observed_at,
                   a.last_seen_at, a.is_backfill, a.title_zh, a.summary_zh,
                   a.importance, s.source_status, s.status_reason, s.parser_version
            FROM watchlist_announcement a
            JOIN watchlist_announcement_source s ON s.source_id=a.source_id
            WHERE a.id=%s
            """,
            (announcement_id,),
        )
        rows = _rows(cur)
        if not rows:
            raise LookupError(f"announcement not found: {announcement_id}")
        item = rows[0]
        cur.execute(
            """
            SELECT sec.market, sec.stock_code, first.relation_reason
            FROM watchlist_announcement_security sec
            JOIN watchlist_announcement first ON first.id=sec.announcement_id
            WHERE first.source_id=%s AND first.source_record_id=%s
            ORDER BY sec.market, sec.stock_code
            """,
            (item["source_id"], item["source_record_id"]),
        )
        item["relations"] = _rows(cur)
    for field in ("published_at", "first_observed_at", "last_seen_at"):
        item[field] = _iso(item[field])
    item.pop("announcement_id", None)
    return item


def source_payload(conn, source_id: int) -> dict:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT s.source_id, s.market, s.source_kind, s.platform,
                   s.issuer_identifier, s.entry_url, s.source_timezone,
                   s.parser_version, s.interval_minutes, s.enabled,
                   s.source_status, s.status_reason, c.effective_interval_minutes,
                   c.last_attempt_at, c.last_attempt_status, c.last_success_at,
                   c.next_due_at, c.checked_through, c.last_error_class
            FROM watchlist_announcement_source s
            LEFT JOIN watchlist_announcement_check_state c
              ON c.market=s.market AND c.issuer_identifier=s.issuer_identifier
             AND c.source_id=s.source_id
            WHERE s.source_id=%s
            """,
            (source_id,),
        )
        rows = _rows(cur)
        if not rows:
            raise LookupError(f"source not found: {source_id}")
        payload = rows[0]
        cur.execute(
            """
            SELECT count(*) AS open_gaps, min(lower(gap_range)) AS earliest_gap_start
            FROM watchlist_announcement_gap
            WHERE source_id=%s AND resolved_at IS NULL
            """,
            (source_id,),
        )
        gaps = cur.fetchone()
    payload["open_gaps"] = int(gaps[0])
    payload["earliest_gap_start"] = _iso(gaps[1])
    for field in ("last_attempt_at", "last_success_at", "next_due_at", "checked_through"):
        payload[field] = _iso(payload[field])
    return payload


def _insert_event(conn, event_kind: str, payload: dict, *,
                  announcement_id=None, source_id=None, bootstrap_key=None) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO watchlist_news_sync_event
                (event_kind, announcement_id, source_id, bootstrap_key, payload)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (bootstrap_key) WHERE bootstrap_key IS NOT NULL DO NOTHING
            RETURNING sync_seq
            """,
            (event_kind, announcement_id, source_id, bootstrap_key,
             json.dumps(payload, ensure_ascii=True, separators=(",", ":"))),
        )
        row = cur.fetchone()
    return int(row[0]) if row else 0


def emit_announcement_event(conn, announcement_id: int, *,
                            event_kind="announcement", bootstrap_key=None) -> int:
    payload = announcement_payload(conn, announcement_id)
    return _insert_event(
        conn,
        event_kind,
        payload,
        announcement_id=announcement_id,
        source_id=payload["source_id"],
        bootstrap_key=bootstrap_key,
    )


def emit_source_event(conn, source_id: int, *, bootstrap_key=None, force=False) -> int:
    payload = source_payload(conn, source_id)
    if not force:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT payload FROM watchlist_news_sync_event
                WHERE event_kind='source' AND source_id=%s
                ORDER BY sync_seq DESC LIMIT 1
                """,
                (source_id,),
            )
            row = cur.fetchone()
        if row:
            previous = row[0]
            if isinstance(previous, str):
                previous = json.loads(previous)
            if all(previous.get(field) == payload.get(field)
                   for field in SOURCE_SEMANTIC_FIELDS):
                return 0
    return _insert_event(
        conn,
        "source",
        payload,
        source_id=source_id,
        bootstrap_key=bootstrap_key,
    )


def latest_announcement_id(conn, source_id: int, source_record_id: str, revision: int) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id FROM watchlist_announcement
            WHERE source_id=%s AND source_record_id=%s AND revision=%s
            """,
            (source_id, source_record_id, revision),
        )
        row = cur.fetchone()
    if not row:
        raise LookupError("announcement revision not found")
    return int(row[0])
