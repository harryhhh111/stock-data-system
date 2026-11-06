import getpass
import shutil
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg2
import pytest

import config
import db
from core.announcements import store
from scripts.backfill_watchlist_news_sync_events import backfill
from web.services import hl_trader_news_sync_service as sync_service

UTC = timezone.utc


def sql(dsn, query, args=()):
    conn = psycopg2.connect(dsn)
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(query, args)
            return cur.fetchall() if cur.description else None
    finally:
        conn.close()


@pytest.fixture(scope="module")
def cluster():
    root = Path(tempfile.mkdtemp(prefix="news-sync-"))
    data = root / "data"
    started = False
    try:
        subprocess.run(["initdb", "-D", str(data), "-A", "trust", "--no-locale", "-E", "UTF8"], check=True, capture_output=True)
        result = subprocess.run(
            ["pg_ctl", "-D", str(data), "-l", str(root / "server.log"),
             "-o", f"-k {root} -p 56440 -h '' -F", "-w", "start"], capture_output=True)
        if result.returncode:
            pytest.fail("Temporary PostgreSQL startup failed: " + (root / "server.log").read_text())
        started = True
        dsn = f"host={root} port=56440 dbname=postgres user={getpass.getuser()} connect_timeout=2"
        sql(dsn, Path("scripts/watchlist_announcements.sql").read_text())
        yield dsn
    finally:
        if started:
            subprocess.run(["pg_ctl", "-D", str(data), "-m", "immediate", "-w", "stop"], check=True, capture_output=True)
        shutil.rmtree(root)


@pytest.fixture
def env(cluster, monkeypatch):
    host = cluster.split()[0].split("=")[1]
    monkeypatch.setattr(config.db, "host", host)
    monkeypatch.setattr(config.db, "port", 56440)
    monkeypatch.setattr(config.db, "dbname", "postgres")
    monkeypatch.setattr(config.db, "user", getpass.getuser())
    monkeypatch.setattr(config.db, "password", "")
    db.close_pool()
    db._pool = None
    yield cluster
    db.close_pool()
    db._pool = None
    sql(cluster, "DELETE FROM watchlist_news_sync_event")
    sql(cluster, "DELETE FROM watchlist_announcement_security")
    sql(cluster, "DELETE FROM watchlist_announcement")
    sql(cluster, "DELETE FROM watchlist_announcement_check_state")
    sql(cluster, "DELETE FROM watchlist_announcement_gap")
    sql(cluster, "DELETE FROM watchlist_announcement_source")


def connection(dsn):
    return psycopg2.connect(dsn)


def record(record_id="record-1", content_hash="hash-1", title="Example title"):
    return store.AnnouncementRecord(
        source_record_id=record_id,
        form_type="press_release",
        title=title,
        url=f"https://example.com/{record_id}",
        published_at=datetime(2026, 11, 5, tzinfo=UTC),
        published_precision="second",
        published_raw="2026-11-05T00:00:00Z",
        source_timezone="UTC",
        content_hash=content_hash,
        excerpt="short excerpt",
        content_nature="unclassified",
        relation_reason="test relation",
        media_source="Example Media",
    )


def event_count(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM watchlist_news_sync_event")
        return cur.fetchone()[0]


def test_business_changes_emit_transactional_events(env):
    conn = connection(env)
    try:
        source_id = store.ensure_sec_source(conn, "0000000001", parser_version=1)
        assert event_count(conn) == 1
        outcome, revision = store.upsert_announcement(
            conn, source_id=source_id, issuer="0000000001", stock_codes=["GOOG"],
            record=record(), is_backfill=False, observed_at=datetime.now(UTC))
        assert (outcome, revision) == ("inserted", 1)
        assert event_count(conn) == 2

        store.upsert_announcement(
            conn, source_id=source_id, issuer="0000000001", stock_codes=["GOOG"],
            record=record(), is_backfill=False, observed_at=datetime.now(UTC))
        assert event_count(conn) == 2

        store.upsert_announcement(
            conn, source_id=source_id, issuer="0000000001", stock_codes=["GOOG", "GOOGL"],
            record=record(), is_backfill=False, observed_at=datetime.now(UTC))
        assert event_count(conn) == 3
        with conn.cursor() as cur:
            cur.execute("SELECT event_kind, payload FROM watchlist_news_sync_event ORDER BY sync_seq DESC LIMIT 1")
            relation_event = cur.fetchone()
        assert relation_event[0] == "relation"
        relation_payload = __import__("json").loads(relation_event[1])
        assert [row["stock_code"] for row in relation_payload["relations"]] == ["GOOG", "GOOGL"]

        store.update_llm_fields(conn, source_id=source_id, source_record_id="record-1", revision=1,
                                title_zh="中文标题", summary_zh="中文摘要", importance="normal")
        store.update_llm_fields(conn, source_id=source_id, source_record_id="record-1", revision=1,
                                title_zh="中文标题", summary_zh="中文摘要", importance="normal")
        assert event_count(conn) == 4

        store.upsert_announcement(
            conn, source_id=source_id, issuer="0000000001", stock_codes=["GOOG", "GOOGL"],
            record=record(content_hash="hash-2", title="Revised title"), is_backfill=False,
            observed_at=datetime.now(UTC))
        assert event_count(conn) == 5

        now = datetime.now(UTC)
        store.upsert_check_state_attempt(conn, "0000000001", source_id, interval_minutes=60,
                                         attempt_at=now, status="success_empty", next_due_at=now + timedelta(hours=1))
        store.upsert_check_state_attempt(conn, "0000000001", source_id, interval_minutes=60,
                                         attempt_at=now + timedelta(hours=1), status="success_empty",
                                         next_due_at=now + timedelta(hours=2))
        assert event_count(conn) == 6
        store.upsert_check_state_attempt(conn, "0000000001", source_id, interval_minutes=60,
                                         attempt_at=now + timedelta(hours=2), status="failed",
                                         next_due_at=now + timedelta(hours=3), error_class="transport")
        assert event_count(conn) == 7
        conn.commit()

        before = event_count(conn)
        store.upsert_announcement(
            conn, source_id=source_id, issuer="0000000001", stock_codes=["GOOG"],
            record=record("rollback", "rollback-hash"), is_backfill=False,
            observed_at=datetime.now(UTC))
        assert event_count(conn) == before + 1
        conn.rollback()
        assert event_count(conn) == before
        assert sql(env, "SELECT count(*) FROM watchlist_announcement WHERE source_record_id='rollback'")[0][0] == 0
    finally:
        conn.close()


def test_bootstrap_is_idempotent_and_cursor_has_stable_upper(env):
    conn = connection(env)
    try:
        source_id = store.ensure_sec_source(conn, "0000000001", parser_version=1)
        for record_id in ("a", "b"):
            store.upsert_announcement(
                conn, source_id=source_id, issuer="0000000001", stock_codes=["MU"],
                record=record(record_id, f"hash-{record_id}"), is_backfill=True,
                observed_at=datetime.now(UTC))
        store.upsert_announcement(
            conn, source_id=source_id, issuer="0000000001", stock_codes=["MU"],
            record=record("a", "hash-a-2", "Latest A"), is_backfill=True,
            observed_at=datetime.now(UTC))
        conn.commit()

        dry = backfill(conn, apply=False)
        assert dry["dry_run"] is True and dry["inserted"] == 0
        applied = backfill(conn, apply=True)
        assert applied["inserted"] == 3
        assert backfill(conn, apply=True)["inserted"] == 0
        bootstrap = sql(env, "SELECT payload FROM watchlist_news_sync_event WHERE bootstrap_key IS NOT NULL AND event_kind<>'source' ORDER BY sync_seq")
        assert len(bootstrap) == 2
        assert {__import__("json").loads(row[0])["title"] for row in bootstrap} == {"Latest A", "Example title"}

        first = sync_service.read_sync_page(limit=1)
        assert first["has_more"] is True
        upper = sync_service.decode_cursor(first["next_cursor"])["upper"]
        expected_events = event_count(conn)
        store.upsert_announcement(
            conn, source_id=source_id, issuer="0000000001", stock_codes=["MU"],
            record=record("new-after-page", "new-hash"), is_backfill=False,
            observed_at=datetime.now(UTC))
        conn.commit()

        cursor = first["next_cursor"]
        seen = first["items"] + first["sources"]
        while True:
            page = sync_service.read_sync_page(cursor=cursor, limit=1)
            seen.extend(page["items"] + page["sources"])
            cursor = page["next_cursor"]
            if not page["has_more"]:
                break
        assert all(event["source_record_id"] != "new-after-page" for event in seen if "source_record_id" in event)
        assert len(seen) == expected_events

        following = sync_service.read_sync_page(cursor=cursor, limit=200)
        assert any(item["source_record_id"] == "new-after-page" for item in following["items"])
        empty = sync_service.read_sync_page(cursor=following["next_cursor"], limit=200)
        assert empty["items"] == [] and empty["sources"] == [] and empty["has_more"] is False
        with pytest.raises(sync_service.CursorError):
            sync_service.read_sync_page(cursor="not-a-cursor", limit=1)
    finally:
        conn.close()


def test_response_byte_limit_shrinks_without_losing_cursor(env):
    conn = connection(env)
    try:
        source_id = store.ensure_sec_source(conn, "0000000001", parser_version=1)
        for number in range(3):
            store.upsert_announcement(
                conn, source_id=source_id, issuer="0000000001", stock_codes=["MU"],
                record=record(f"large-{number}", f"hash-{number}", "x" * 5000),
                is_backfill=False, observed_at=datetime.now(UTC))
        conn.commit()
        original_limit = sync_service.MAX_RESPONSE_BYTES
        sync_service.MAX_RESPONSE_BYTES = 6500
        try:
            page = sync_service.read_sync_page(limit=200)
            encoded_size = len(__import__("json").dumps(
                page, ensure_ascii=False, separators=(",", ":")).encode())
            assert encoded_size <= 6500
            assert page["has_more"] is True
            resumed = sync_service.read_sync_page(cursor=page["next_cursor"], limit=200)
            assert resumed["items"] or resumed["sources"]
            sync_service.MAX_RESPONSE_BYTES = 100
            with pytest.raises(sync_service.ResponseTooLarge):
                sync_service.read_sync_page(limit=200)
        finally:
            sync_service.MAX_RESPONSE_BYTES = original_limit
    finally:
        conn.close()


def test_real_api_and_gzip_against_temp_database(env, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from starlette.middleware.gzip import GZipMiddleware
    from web.routes import hl_trader_integration as integration

    monkeypatch.setenv("STOCK_HL_TRADER_READ_TOKEN", "temp-real-api-token-123456789")
    integration._rate_windows.clear()
    conn = connection(env)
    try:
        source_id = store.ensure_sec_source(conn, "0000000001", parser_version=1)
        store.upsert_announcement(
            conn, source_id=source_id, issuer="0000000001", stock_codes=["MU"],
            record=record(), is_backfill=False, observed_at=datetime.now(UTC))
        conn.commit()
    finally:
        conn.close()
    app = FastAPI()
    app.add_middleware(GZipMiddleware, compresslevel=5, minimum_size=1024)
    app.include_router(integration.router, prefix="/api/v1")
    client = TestClient(app)
    response = client.get(
        "/api/v1/integrations/hl-trader/news/sync",
        headers={"Authorization": "Bearer temp-real-api-token-123456789",
                 "Accept-Encoding": "gzip"})
    assert response.status_code == 200
    assert response.headers.get("content-encoding") == "gzip"
    body = response.json()
    assert body["items"][0]["source_record_id"] == "record-1"
    assert body["items"][0]["relations"][0]["stock_code"] == "MU"
    assert client.get("/api/v1/integrations/hl-trader/news/sync").status_code == 401
