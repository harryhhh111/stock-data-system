from __future__ import annotations

import argparse
import json

import psycopg2

import config
from core.announcements.news_sync import emit_announcement_event, emit_source_event
from core.announcements.sync import ROUND_LOCK_KEY


def connect():
    conn = psycopg2.connect(
        host=config.db.host,
        port=config.db.port,
        dbname=config.db.dbname,
        user=config.db.user,
        password=config.db.password,
        application_name="watchlist_news_sync_bootstrap",
        options="-c client_encoding=utf8",
    )
    conn.autocommit = False
    return conn


def counts(conn):
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT count(*) FROM (
                SELECT DISTINCT ON (source_id, source_record_id) id
                FROM watchlist_announcement
                ORDER BY source_id, source_record_id, revision DESC
            ) latest
            """
        )
        announcements = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM watchlist_announcement_source")
        sources = cur.fetchone()[0]
        cur.execute(
            "SELECT count(*) FROM watchlist_news_sync_event WHERE bootstrap_key IS NOT NULL"
        )
        existing = cur.fetchone()[0]
    return {"latest_announcements": announcements, "sources": sources, "existing_bootstrap": existing}


def backfill(conn, apply=False):
    summary = counts(conn)
    if not apply:
        conn.rollback()
        return {**summary, "dry_run": True, "inserted": 0}
    with conn.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (ROUND_LOCK_KEY,))
        if not cur.fetchone()[0]:
            raise RuntimeError("公告采集或另一轮 bootstrap 正在运行")
    inserted = 0
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT source_id FROM watchlist_announcement_source ORDER BY source_id")
            source_ids = [row[0] for row in cur.fetchall()]
            cur.execute(
                """
                SELECT DISTINCT ON (source_id, source_record_id) id
                FROM watchlist_announcement
                ORDER BY source_id, source_record_id, revision DESC
                """
            )
            announcement_ids = [row[0] for row in cur.fetchall()]
        for source_id in source_ids:
            inserted += bool(emit_source_event(
                conn, source_id, bootstrap_key=f"source:{source_id}", force=True))
            if inserted % 200 == 0:
                conn.commit()
        for announcement_id in announcement_ids:
            inserted += bool(emit_announcement_event(
                conn, announcement_id, bootstrap_key=f"announcement:{announcement_id}"))
            if inserted % 200 == 0:
                conn.commit()
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", (ROUND_LOCK_KEY,))
        conn.commit()
    return {**counts(conn), "dry_run": False, "inserted": inserted}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Backfill current news snapshots into the sync event log")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    conn = connect()
    try:
        result = backfill(conn, apply=args.apply)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
