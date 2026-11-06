import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from web.routes import hl_trader_integration as integration
from web.services import hl_trader_news_sync_service as sync_service

TOKEN = "test-only-hl-reader-token-123456"
PATH = "/api/v1/integrations/hl-trader/news/sync"


def empty_page():
    return {
        "schema_version": 1,
        "source_instance": "stock-data-production",
        "snapshot_at": "2026-11-05T00:00:00Z",
        "next_cursor": "next",
        "has_more": False,
        "sources": [],
        "items": [],
    }


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("STOCK_HL_TRADER_READ_TOKEN", TOKEN)
    integration._rate_windows.clear()
    app = FastAPI()
    app.include_router(integration.router, prefix="/api/v1")
    return TestClient(app), monkeypatch


def authorized():
    return {"Authorization": f"Bearer {TOKEN}"}


def test_token_is_fail_closed(client):
    test_client, monkeypatch = client
    monkeypatch.setattr(sync_service, "read_sync_page", lambda **kwargs: empty_page())
    assert test_client.get(PATH).status_code == 401
    assert test_client.get(PATH, headers={"Authorization": "Bearer wrong"}).status_code == 401
    monkeypatch.delenv("STOCK_HL_TRADER_READ_TOKEN")
    assert test_client.get(PATH, headers=authorized()).status_code == 503


def test_success_cache_header_limit_and_openapi(client):
    test_client, monkeypatch = client
    monkeypatch.setattr(sync_service, "read_sync_page", lambda **kwargs: empty_page())
    response = test_client.get(PATH, headers=authorized())
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert response.json()["items"] == []
    assert test_client.get(PATH + "?limit=201", headers=authorized()).status_code == 422
    schema = test_client.get("/openapi.json").json()
    assert PATH in schema["paths"]
    assert "NewsSyncResponse" in schema["components"]["schemas"]


def test_invalid_cursor_and_database_failure_are_not_empty_success(client):
    test_client, monkeypatch = client

    def invalid(**kwargs):
        raise sync_service.CursorError("bad cursor")

    monkeypatch.setattr(sync_service, "read_sync_page", invalid)
    response = test_client.get(PATH + "?cursor=bad", headers=authorized())
    assert response.status_code == 400
    assert response.json()["detail"] == "bad cursor"

    def failed(**kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(sync_service, "read_sync_page", failed)
    response = test_client.get(PATH, headers=authorized())
    assert response.status_code == 500
    assert "items" not in response.json()


def test_rate_limit_is_per_valid_token(client):
    test_client, monkeypatch = client
    monkeypatch.setattr(sync_service, "read_sync_page", lambda **kwargs: empty_page())
    for _ in range(integration.RATE_LIMIT_PER_MINUTE):
        assert test_client.get(PATH, headers=authorized()).status_code == 200
    response = test_client.get(PATH, headers=authorized())
    assert response.status_code == 429
    assert response.headers["retry-after"] == "60"


def test_sanitized_fixture_matches_response_contract():
    raw = Path("tests/fixtures/integrations/hl_trader_news_sync_v1.json").read_text()
    parsed = integration.NewsSyncResponse.model_validate_json(raw)
    assert len(parsed.sources) == 2
    assert len(parsed.items) == 2
    assert [relation.stock_code for relation in parsed.items[1].relations] == ["GOOG", "GOOGL"]
    assert parsed.items[0].published_at is None
    assert parsed.sources[1].source_status == "blocked"
    json.loads(raw)
