from __future__ import annotations

import hashlib
import logging
import os
import secrets
import threading
import time
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict

from web.services import hl_trader_news_sync_service as sync_service


router = APIRouter()
logger = logging.getLogger(__name__)
RATE_LIMIT_PER_MINUTE = 60
_rate_lock = threading.Lock()
_rate_windows = {}


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NewsRelation(ContractModel):
    market: str
    stock_code: str
    relation_reason: str | None


class NewsItem(ContractModel):
    sync_seq: int
    event_kind: str
    market: str
    source_id: int
    source_kind: str
    platform: str | None
    issuer_identifier: str
    entry_url: str
    source_record_id: str
    revision: int
    title: str
    form_type: str | None
    original_url: str
    excerpt: str | None
    content_hash: str | None
    content_nature: str | None
    media_source: str | None
    published_at: str | None
    published_at_precision: str
    source_published_raw: str | None
    source_timezone: str | None
    first_observed_at: str
    last_seen_at: str
    is_backfill: bool
    title_zh: str | None
    summary_zh: str | None
    importance: str | None
    source_status: str
    status_reason: str | None
    parser_version: int
    relations: list[NewsRelation]


class NewsSource(ContractModel):
    sync_seq: int
    event_kind: str
    source_id: int
    market: str
    source_kind: str
    platform: str | None
    issuer_identifier: str
    entry_url: str
    source_timezone: str | None
    parser_version: int
    interval_minutes: int | None
    enabled: bool
    source_status: str
    status_reason: str | None
    effective_interval_minutes: int | None
    last_attempt_at: str | None
    last_attempt_status: str | None
    last_success_at: str | None
    next_due_at: str | None
    checked_through: str | None
    last_error_class: str | None
    open_gaps: int
    earliest_gap_start: str | None


class NewsSyncResponse(ContractModel):
    schema_version: Literal[1]
    source_instance: str
    snapshot_at: str
    next_cursor: str
    has_more: bool
    sources: list[NewsSource]
    items: list[NewsItem]


def require_read_token(authorization: str | None = Header(default=None)):
    token = os.environ.get("STOCK_HL_TRADER_READ_TOKEN", "")
    if len(token) < 24:
        raise HTTPException(503, "未配置有效的 STOCK_HL_TRADER_READ_TOKEN")
    supplied = authorization.removeprefix("Bearer ") if authorization else ""
    if not authorization or not authorization.startswith("Bearer ") \
            or not secrets.compare_digest(supplied.encode(), token.encode()):
        raise HTTPException(401, "未授权或凭据无效")
    key = hashlib.sha256(token.encode()).hexdigest()
    now = time.time()
    with _rate_lock:
        window, count = _rate_windows.get(key, (now // 60, 0))
        current_window = now // 60
        if window != current_window:
            window, count = current_window, 0
        if count >= RATE_LIMIT_PER_MINUTE:
            raise HTTPException(429, "请求过于频繁", headers={"Retry-After": "60"})
        _rate_windows[key] = (window, count + 1)


@router.get(
    "/integrations/hl-trader/news/sync",
    response_model=NewsSyncResponse,
    dependencies=[Depends(require_read_token)],
)
def news_sync(
    response: Response,
    cursor: str | None = Query(default=None, max_length=2048),
    limit: int = Query(default=200, ge=1, le=200),
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return sync_service.read_sync_page(cursor=cursor, limit=limit)
    except sync_service.CursorError as exc:
        raise HTTPException(400, str(exc)) from exc
    except sync_service.ResponseTooLarge as exc:
        logger.error("hl-trader news sync response too large: %s", exc)
        raise HTTPException(500, "上游单条事件超过响应大小上限") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        logger.exception("hl-trader news sync failed")
        raise HTTPException(500, "资讯同步查询失败") from exc
