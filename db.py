"""
数据库层 — PostgreSQL 连接池 + 通用 CRUD

提供连接池管理、UPSERT、查询、原始 SQL 执行等基础能力。
所有操作带日志记录，连接配置从 config.py 读取。
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime
from typing import Any, Optional

import psycopg2
from psycopg2 import pool

import config

logger = logging.getLogger(__name__)

# ── 模块级连接池 ──────────────────────────────────────────
_pool: Optional[pool.ThreadedConnectionPool] = None


def _detect_db_encoding() -> str:
    """检测数据库编码。在首次调用 save_raw_snapshot 时惰性初始化。"""
    try:
        conn = _get_pool().getconn()
        cur = conn.cursor()
        cur.execute("SHOW server_encoding")
        encoding = cur.fetchone()[0]
        _get_pool().putconn(conn)
        return encoding
    except Exception:
        return "UTF8"  # 默认假设 UTF8


_db_encoding: str | None = None


def _check_db_encoding() -> str:
    """惰性获取数据库编码。"""
    global _db_encoding
    if _db_encoding is None:
        _db_encoding = _detect_db_encoding()
    return _db_encoding


def _get_pool() -> pool.ThreadedConnectionPool:
    """延迟初始化连接池（单例）。"""
    global _pool
    if _pool is None or _pool.closed:
        logger.info(
            "创建 PostgreSQL 连接池: %s:%s/%s",
            config.db.host,
            config.db.port,
            config.db.dbname,
        )
        _pool = pool.ThreadedConnectionPool(
            minconn=config.db.min_connections,
            maxconn=config.db.max_connections,
            host=config.db.host,
            port=config.db.port,
            dbname=config.db.dbname,
            user=config.db.user,
            password=config.db.password,
            # 显式固定客户端编码：psycopg2 默认跟随进程 locale，
            # 在 C/ASCII locale 下任何非 ASCII 参数（如中文 error_detail）
            # 会在客户端编码阶段直接抛错（sync_log 写入失败的根因）。
            options="-c client_encoding=utf8",
        )
    return _pool


def get_connection() -> psycopg2.extensions.connection:
    """从连接池获取一个连接。

    Returns:
        psycopg2 连接对象。

    调用方负责将连接放回池中：调用 conn.close() 即可。
    """
    return _get_pool().getconn()


def release_connection(conn: psycopg2.extensions.connection) -> None:
    """将连接归还连接池。"""
    _get_pool().putconn(conn)


def close_pool() -> None:
    """关闭连接池（程序退出时调用）。"""
    global _pool
    if _pool is not None and not _pool.closed:
        _pool.closeall()
        logger.info("连接池已关闭")


# ── 上下文管理器 ──────────────────────────────────────────
class Connection:
    """连接上下文管理器，自动获取/归还连接。"""

    def __init__(self) -> None:
        self.conn: Optional[psycopg2.extensions.connection] = None

    def __enter__(self) -> psycopg2.extensions.connection:
        self.conn = get_connection()
        # 连接池可能归还来自 BatchWorker 等 autocommit 会话的连接；
        # 进入上下文时强制恢复默认事务模式，避免 ON COMMIT DROP 临时表等异常。
        try:
            self.conn.set_session(autocommit=False)
        except Exception:
            pass
        return self.conn

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self.conn is not None:
            if exc_type is not None:
                self.conn.rollback()
            release_connection(self.conn)


# ── UPSERT ────────────────────────────────────────────────
def _filter_columns(table: str, columns: list[str]) -> list[str]:
    """过滤掉表中不存在的列，避免 UndefinedColumn 错误。

    缓存表结构信息以减少查询次数。
    """
    with _table_columns_lock:
        if table not in _table_columns_cache:
            with Connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema='public' AND table_name=%s",
                        (table,),
                    )
                    _table_columns_cache[table] = {row[0] for row in cur.fetchall()}
        valid = _table_columns_cache[table]
    filtered = [c for c in columns if c in valid]
    if len(filtered) < len(columns):
        ignored = set(columns) - valid
        logger.warning(
            "upsert(%s): %d 列被过滤（不在表中）: %s",
            table, len(ignored), sorted(ignored),
        )
    return filtered


_table_columns_cache: dict[str, set[str]] = {}
_table_columns_lock = threading.Lock()


# ── NaN / NaT 清洗 ───────────────────────────────────────
def _sanitize_records(records: list[dict]) -> list[dict]:
    """将 records 中的 NaN / NaT / numpy 数值替换为 JSON 安全值。

    - float('nan') / numpy.nan → None  (JSON null)
    - pandas.NaT               → None  (JSON null)
    - numpy.int64/float64      → Python 原生 int/float
    """
    import math as _math
    import numpy as _np
    import pandas as _pd

    cleaned: list[dict] = []
    for row in records:
        new_row: dict = {}
        for k, v in row.items():
            if isinstance(v, float) and _math.isnan(v):
                new_row[k] = None
            elif isinstance(v, _np.integer):
                new_row[k] = int(v)
            elif isinstance(v, _np.floating):
                new_row[k] = None if _np.isnan(v) else float(v)
            elif _pd.isna(v):
                # 捕获 NaT、pd.NA、None（已经是 None 的不会有害）
                new_row[k] = None
            else:
                new_row[k] = v
        cleaned.append(new_row)
    return cleaned


# ── 保存原始快照 ──────────────────────────────────────────
def save_raw_snapshot(
    stock_code: str,
    data_type: str,
    source: str,
    api_params: dict,
    raw_data: Any,
) -> None:
    """保存原始 API 响应到 raw_snapshot 表（Layer 0）。

    Args:
        stock_code: 股票代码
        data_type: 数据类型（income/balance/cashflow 等）
        source: 数据源名称
        api_params: API 请求参数
        raw_data: 原始响应数据（dict/list/DataFrame）
    """
    import json as _json

    def _ascii_sanitize(obj):
        """Recursively replace non-ASCII chars in strings for SQL_ASCII DB."""
        if isinstance(obj, dict):
            return {_ascii_sanitize(k): _ascii_sanitize(v) for k, v in obj.items()}
        elif isinstance(obj, (list, tuple)):
            return [_ascii_sanitize(v) for v in obj]
        elif isinstance(obj, str):
            return obj.encode("ascii", errors="replace").decode("ascii")
        return obj

    # 处理 DataFrame
    data_to_store = raw_data
    if hasattr(raw_data, "to_dict"):
        import pandas as _pd

        data_to_store = raw_data.to_dict(orient="records")

        # 将 NaN / NaT 替换为 None，否则 json.dumps 会产生 NaN / NaT 文本，
        # 导致 PostgreSQL JSONB 列拒绝插入（NaN / NaT 不是合法 JSON 值）。
        data_to_store = _sanitize_records(data_to_store)

    # SQL_ASCII 编码的数据库无法存储非 ASCII 字符（包括 JSONB）。
    # 国内服务器 UTF8 数据库跳过此步骤，保留中文原始文本。
    if _check_db_encoding() == "SQL_ASCII":
        data_to_store = _ascii_sanitize(data_to_store)
        raw_json = _json.dumps(data_to_store, ensure_ascii=True, default=str)
        raw_json = raw_json.encode("ascii", errors="replace").decode("ascii")
    else:
        raw_json = _json.dumps(data_to_store, ensure_ascii=False, default=str)

    api_params_json = _json.dumps(api_params, default=str)
    sql = """
        INSERT INTO raw_snapshot (stock_code, data_type, source, api_params, raw_data, sync_time)
        VALUES (%s, %s, %s, %s, %s, NOW())
        ON CONFLICT (stock_code, data_type, source, COALESCE((api_params)::text, ''::text))
        DO UPDATE SET raw_data = EXCLUDED.raw_data, sync_time = NOW()
    """
    try:
        execute(
            sql,
            (stock_code, data_type, source, api_params_json, raw_json),
        )
        logger.info("raw_snapshot 已保存: stock=%s type=%s source=%s", stock_code, data_type, source)
    except Exception as exc:
        logger.error("raw_snapshot 保存失败: stock=%s type=%s err=%s", stock_code, data_type, exc)


def _serialize_original_payload(raw_data: Any) -> str:
    import json as _json

    return _json.dumps(raw_data, sort_keys=True, ensure_ascii=True, default=str)


def get_or_create_raw_snapshot_version(
    stock_code: str,
    data_type: str,
    source: str,
    api_params: dict,
    content_hash: str,
    raw_data: Any,
    fetched_at: Optional[datetime] = None,
    source_last_modified: Optional[str] = None,
    parser_status: str = "pending",
) -> int:
    """获取或创建 raw_snapshot_version 行，按 content_hash 去重。

    相同 (stock_code, data_type, source, content_hash) 已存在时直接复用 snapshot_id；
    否则插入新行。原文以 ASCII 转义 JSON 存入不可变侧表，避免 SQL_ASCII
    数据库的 JSONB 编码转换损坏 Unicode。返回 snapshot_id。
    """
    import json as _json

    if fetched_at is None:
        fetched_at = datetime.now()

    data_to_store = raw_data
    if hasattr(raw_data, "to_dict"):
        import pandas as _pd
        data_to_store = raw_data.to_dict(orient="records")
        data_to_store = _sanitize_records(data_to_store)

    original_payload = _serialize_original_payload(data_to_store)
    if _check_db_encoding() == "SQL_ASCII":
        def _ascii_sanitize(obj):
            if isinstance(obj, dict):
                return {_ascii_sanitize(k): _ascii_sanitize(v) for k, v in obj.items()}
            elif isinstance(obj, (list, tuple)):
                return [_ascii_sanitize(v) for v in obj]
            elif isinstance(obj, str):
                return obj.encode("ascii", errors="replace").decode("ascii")
            return obj
        data_to_store = _ascii_sanitize(data_to_store)
        raw_json = _json.dumps(data_to_store, ensure_ascii=True, default=str)
        raw_json = raw_json.encode("ascii", errors="replace").decode("ascii")
    else:
        raw_json = _json.dumps(data_to_store, ensure_ascii=False, default=str)

    api_params_json = _json.dumps(api_params or {}, default=str)

    sql = """
        WITH ins AS (
            INSERT INTO raw_snapshot_version (
                stock_code, data_type, source, api_params, fetched_at,
                source_last_modified, content_hash, raw_data, parser_status
            )
            VALUES (%s, %s, %s, %s::jsonb, %s, %s, %s, %s::jsonb, %s)
            ON CONFLICT (stock_code, data_type, source, content_hash) DO NOTHING
            RETURNING snapshot_id
        )
        SELECT snapshot_id FROM ins
        UNION ALL
        SELECT snapshot_id FROM raw_snapshot_version
        WHERE stock_code = %s AND data_type = %s AND source = %s AND content_hash = %s
        LIMIT 1
    """
    # 使用原始连接并显式 commit：db.execute(fetch=True) 默认不会提交
    with Connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql,
                (
                    stock_code, data_type, source, api_params_json, fetched_at,
                    source_last_modified, content_hash, raw_json, parser_status,
                    stock_code, data_type, source, content_hash,
                ),
            )
            result = cur.fetchall()
            if not result or result[0][0] is None:
                raise RuntimeError(
                    f"无法获取或创建 raw_snapshot_version: stock={stock_code} "
                    f"data_type={data_type} hash={content_hash}"
                )
            snapshot_id = result[0][0]
            cur.execute(
                """
                INSERT INTO raw_snapshot_original_payload (
                    snapshot_id, payload_text, content_hash
                )
                VALUES (%s, %s, %s)
                ON CONFLICT (snapshot_id) DO NOTHING
                """,
                (snapshot_id, original_payload, content_hash),
            )
            cur.execute(
                "SELECT payload_text, content_hash FROM raw_snapshot_original_payload "
                "WHERE snapshot_id = %s",
                (snapshot_id,),
            )
            stored_payload, stored_hash = cur.fetchone()
            if stored_payload != original_payload or stored_hash != content_hash:
                raise RuntimeError(
                    f"raw_snapshot_original_payload 与来源不匹配: snapshot_id={snapshot_id}"
                )
        conn.commit()

    logger.info(
        "raw_snapshot_version 已就绪: stock=%s type=%s source=%s snapshot_id=%s",
        stock_code, data_type, source, snapshot_id,
    )
    return snapshot_id


def save_raw_snapshot_observation(
    snapshot_id: int,
    fetched_at: Optional[datetime] = None,
    http_status: Optional[int] = None,
    source_last_modified: Optional[str] = None,
    fetch_source: str = "network",
    request_id: Optional[str] = None,
    job_id: Optional[str] = None,
) -> None:
    """记录一次实际抓取事件，即使 snapshot 内容复用也写一条 observation。"""
    if fetched_at is None:
        fetched_at = datetime.now()
    execute(
        """
        INSERT INTO raw_snapshot_observation (
            snapshot_id, fetched_at, http_status, source_last_modified, fetch_source, request_id, job_id
        ) VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (snapshot_id, fetched_at, http_status, source_last_modified, fetch_source, request_id, job_id),
        commit=True,
    )
    logger.debug("raw_snapshot_observation 已写入: snapshot_id=%s source=%s", snapshot_id, fetch_source)


def upsert(
    table: str,
    data: list[dict[str, Any]],
    conflict_keys: list[str],
    force_null_cols: list[str] | None = None,
) -> int:
    """批量 UPSERT（INSERT ... ON CONFLICT DO UPDATE）。

    默认行为：值为 None 的字段不会覆盖数据库已有值（COALESCE 保护）。
    force_null_cols 中的列除外，允许 None 覆盖（用于显式清空场景）。

    Args:
        table: 目标表名。
        data: 字典列表，每个字典代表一行。键 = 列名，值 = 数据值。
              所有字典应具有相同的键集合。
        conflict_keys: 冲突键列表（如 ['stock_code', 'report_date', 'report_type']）。
        force_null_cols: 允许 None 覆盖的列名列表。默认 None（全部保护）。

    Returns:
        成功插入/更新的行数。

    Raises:
        ValueError: data 为空或 conflict_keys 为空。
    """
    if not data:
        logger.warning("upsert(%s): data 为空，跳过", table)
        return 0
    if not conflict_keys:
        raise ValueError("conflict_keys 不能为空")

    # 自动过滤掉表中不存在的列
    columns = _filter_columns(table, list(data[0].keys()))
    data = [{k: v for k, v in row.items() if k in columns} for row in data]

    if not columns:
        logger.warning("upsert(%s): 过滤后无有效列", table)
        return 0
    n_cols = len(columns)

    # 构建 SQL
    col_names = ", ".join(columns)
    placeholders = ", ".join(f"%({c})s" for c in columns)

    # ON CONFLICT DO UPDATE SET
    # 默认 COALESCE 保护：None 不覆盖已有值
    # force_null_cols 中的列允许 None 覆盖
    _force = set(force_null_cols or [])
    _overlap = _force & set(conflict_keys)
    if _overlap:
        logger.warning("upsert(%s): force_null_cols 含冲突键 %s，已忽略", table, _overlap)
    update_parts = []
    for c in columns:
        if c in conflict_keys:
            continue
        if c in _force:
            update_parts.append(f"{c} = EXCLUDED.{c}")
        else:
            update_parts.append(f"{c} = COALESCE(EXCLUDED.{c}, {table}.{c})")
    conflict_expr = ", ".join(conflict_keys)

    if not update_parts:
        # 全是冲突键，无字段需要更新，退化为 DO NOTHING
        sql = (
            f"INSERT INTO {table} ({col_names}) "
            f"VALUES ({placeholders}) "
            f"ON CONFLICT ({conflict_expr}) DO NOTHING"
        )
    else:
        update_str = ", ".join(update_parts)
        sql = (
            f"INSERT INTO {table} ({col_names}) "
            f"VALUES ({placeholders}) "
            f"ON CONFLICT ({conflict_expr}) "
            f"DO UPDATE SET {update_str}"
        )

    row_count = 0
    with Connection() as conn:
        with conn.cursor() as cur:
            # psycopg2.extras.execute_values 更快，但这里用 executemany 即可
            cur.executemany(sql, data)
            row_count = cur.rowcount
        conn.commit()

    logger.info("upsert(%s): %d 行已写入", table, row_count)
    return row_count


# ── 简单查询 ──────────────────────────────────────────────
def query(
    table: str,
    where: str = "",
    params: Optional[tuple[Any, ...]] = None,
    columns: Optional[list[str]] = None,
    limit: int = 0,
) -> list[dict[str, Any]]:
    """简单查询。

    Args:
        table: 表名。
        where: WHERE 子句（不含 WHERE 关键字），如 "stock_code = %s"。
        params: 查询参数。
        columns: 需要返回的列，None 表示 SELECT *。
        limit: 最大返回行数，0 表示不限制。

    Returns:
        字典列表。
    """
    col_str = ", ".join(columns) if columns else "*"
    sql = f"SELECT {col_str} FROM {table}"

    if where:
        sql += f" WHERE {where}"
    if limit > 0:
        sql += f" LIMIT {limit}"

    with Connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params or ())
            if columns:
                col_names = [desc[0] for desc in cur.description]
            else:
                col_names = [desc[0] for desc in cur.description]
            rows = [dict(zip(col_names, row)) for row in cur.fetchall()]

    logger.debug("query(%s): 返回 %d 行", table, len(rows))
    return rows


# ── 原始 SQL 执行 ─────────────────────────────────────────
def execute(
    sql: str,
    params: Optional[tuple[Any, ...]] = None,
    *,
    fetch: bool = False,
    commit: bool = True,
) -> Optional[list[tuple[Any, ...]]]:
    """执行原始 SQL。

    Args:
        sql: SQL 语句。
        params: 查询参数。
        fetch: 是否返回结果集。
        commit: 是否自动 commit（DML 语句）。

    Returns:
        若 fetch=True，返回行列表；否则返回 None。
    """
    result = None
    with Connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params or ())
            if fetch:
                result = cur.fetchall()
                logger.debug("execute: 返回 %d 行", len(result))
            else:
                if commit:
                    conn.commit()
                affected = cur.rowcount
                logger.info("execute: 影响 %d 行", affected)
    return result


# ── 健康检查 ──────────────────────────────────────────────
def health_check() -> bool:
    """测试数据库连接是否正常。"""
    try:
        with Connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 AS ok")
                row = cur.fetchone()
                return row is not None and row[0] == 1
    except Exception as e:
        logger.error("数据库健康检查失败: %s", e)
        return False


# ── 数据迁移 ──────────────────────────────────────────────
def migrate_market_check() -> bool:
    """执行 market 字段 CHECK 约束迁移。

    - 检查并清理脏数据（'HK' → 'CN_HK'，删除其他非法值）
    - 添加 CHECK (market IN ('CN_A', 'CN_HK', 'US')) 约束
    - 同时处理 stock_info 和 sync_progress 表

    Returns:
        True 表示迁移成功或约束已存在。
    """
    migration_sql = """
    -- 检查并清理 stock_info 脏数据
    DO $$
    BEGIN
        -- 将 'HK' 统一为 'CN_HK'
        UPDATE stock_info SET market = 'CN_HK' WHERE market = 'HK';
        -- 删除其他非法值
        DELETE FROM stock_info WHERE market IS NULL OR market NOT IN ('CN_A', 'CN_HK', 'US');
    END $$;

    -- 添加 stock_info CHECK 约束
    DO $$
    BEGIN
        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint WHERE conname = 'chk_stock_info_market'
        ) THEN
            ALTER TABLE stock_info ADD CONSTRAINT chk_stock_info_market
                CHECK (market IN ('CN_A', 'CN_HK', 'US'));
        END IF;
    END $$;

    -- 清理 sync_progress 并添加约束
    DO $$
    BEGIN
        DELETE FROM sync_progress WHERE market IS NULL OR market NOT IN ('CN_A', 'CN_HK', 'US');
        IF NOT EXISTS (
            SELECT 1 FROM pg_constraint WHERE conname = 'chk_sync_progress_market'
        ) THEN
            ALTER TABLE sync_progress ADD CONSTRAINT chk_sync_progress_market
                CHECK (market IN ('CN_A', 'CN_HK', 'US'));
        END IF;
    END $$;
    """

    try:
        execute(migration_sql, commit=True)
        logger.info("market CHECK 约束迁移完成")
        return True
    except Exception as exc:
        logger.error("market CHECK 约束迁移失败: %s", exc)
        return False


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    print("=== db.py 自检 ===")

    # 1. 健康检查
    print("\n[1] 健康检查...")
    ok = health_check()
    print(f"    数据库连接: {'✅ 正常' if ok else '❌ 失败'}")

    if not ok:
        print("数据库不可用，后续测试跳过。")
        exit(1)

    # 2. 查询当前表列表
    print("\n[2] 查询数据库表列表...")
    tables = execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema='public' ORDER BY table_name",
        fetch=True,
    )
    if tables:
        for (t,) in tables:
            print(f"    - {t}")
    else:
        print("    （无表）")

    # 3. 测试 UPSERT（用 stock_info 表）
    print("\n[3] 测试 UPSERT (stock_info)...")
    try:
        test_data = [
            {
                "stock_code": "000001",
                "stock_name": "测试股票",
                "market": "CN_A",
                "exchange": "SSE",
                "currency": "CNY",
            }
        ]
        count = upsert("stock_info", test_data, ["stock_code"])
        print(f"    UPSERT {count} 行")

        # 读回验证
        rows = query(
            "stock_info",
            where="stock_code = %s",
            params=("000001",),
        )
        if rows:
            print(f"    验证: {rows[0]['stock_name']} / {rows[0]['market']}")
        else:
            print("    ⚠️ 未查到写入的行")
    except Exception as e:
        print(f"    ❌ UPSERT 失败: {e}")

    close_pool()
    print("\n✅ 全部测试完成，连接池已关闭。")


def update_stock_industry(stock_code: str, market: str, industry: str) -> None:
    """更新 stock_info.industry 字段。"""
    sql = (
        "UPDATE stock_info SET industry = %s, updated_at = NOW() "
        "WHERE stock_code = %s AND market = %s"
    )
    execute(sql, (industry, stock_code, market), commit=True)
    logger.debug("update_stock_industry: %s (%s) → %s", stock_code, market, industry)


def batch_update_industry(
    code_industry: dict[str, str],
    market: str,
    batch_size: int = 500,
) -> int:
    """批量更新 stock_info.industry（使用 CASE WHEN 语句）。"""
    if not code_industry:
        return 0

    codes = list(code_industry.keys())
    total_updated = 0

    for offset in range(0, len(codes), batch_size):
        batch = codes[offset : offset + batch_size]
        when_clauses = []
        params = []
        for code in batch:
            when_clauses.append("WHEN %s THEN %s")
            params.extend([code, code_industry[code]])
        params.extend([market, *batch])

        sql = f"""
            UPDATE stock_info
            SET industry = CASE stock_code
                {' '.join(when_clauses)}
                ELSE industry END,
                updated_at = NOW()
            WHERE market = %s AND stock_code IN ({','.join(['%s'] * len(batch))})
        """

        rows = execute(sql, params, commit=True)
        if isinstance(rows, (list, tuple)):
            total_updated += len(rows)
        else:
            total_updated += (rows or 0)

    logger.info("batch_update_industry: %s 市场 %d 只已更新", market, total_updated)
    return total_updated
