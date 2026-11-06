-- stock_data -> hl-trader 资讯增量同步事件表。
-- 事件 payload 是写入时的不可变 JSON 文本快照；分页只按 sync_seq 读取。
-- 生产库使用 SQL_ASCII，JSONB 输入含中文转义也会发生编码转换，故使用 TEXT。

CREATE TABLE IF NOT EXISTS watchlist_news_sync_event (
    sync_seq            BIGSERIAL PRIMARY KEY,
    event_kind          TEXT NOT NULL,
    announcement_id     BIGINT,
    source_id           BIGINT,
    bootstrap_key       TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    payload             TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_watchlist_news_sync_bootstrap
    ON watchlist_news_sync_event (bootstrap_key)
    WHERE bootstrap_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_watchlist_news_sync_announcement
    ON watchlist_news_sync_event (announcement_id, sync_seq);

CREATE INDEX IF NOT EXISTS idx_watchlist_news_sync_source
    ON watchlist_news_sync_event (source_id, sync_seq);
