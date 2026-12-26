"""SQLite storage for trade caching, trader snapshots, and LLM observability traces."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterator

from polymarket_agent.models import Trade, TraderResearchReport


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS trades_cache (
    trade_id TEXT PRIMARY KEY,
    address TEXT NOT NULL,
    condition_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    market_title TEXT NOT NULL,
    category TEXT NOT NULL,
    outcome TEXT NOT NULL,
    side TEXT NOT NULL,
    price REAL NOT NULL,
    size REAL NOT NULL,
    usdc_value REAL NOT NULL,
    timestamp INTEGER NOT NULL,
    market_liquidity_usd REAL NOT NULL DEFAULT 0.0,
    tx_hash TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_trades_address_ts
    ON trades_cache (address, timestamp DESC);

CREATE TABLE IF NOT EXISTS markets_cache (
    condition_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    category TEXT NOT NULL,
    liquidity_usd REAL NOT NULL,
    volume_usd REAL NOT NULL,
    closed INTEGER NOT NULL,
    raw_json TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS trader_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    address TEXT NOT NULL,
    tag TEXT NOT NULL,
    copyability_score REAL NOT NULL,
    llm_verdict TEXT,
    report_json TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reports_address_created
    ON trader_reports (address, created_at DESC);

CREATE TABLE IF NOT EXISTS llm_traces (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trace_type TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    model TEXT NOT NULL,
    messages_json TEXT NOT NULL,
    response_text TEXT,
    prompt_tokens INTEGER DEFAULT 0,
    completion_tokens INTEGER DEFAULT 0,
    total_tokens INTEGER DEFAULT 0,
    latency_ms INTEGER DEFAULT 0,
    error TEXT,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS research_tasks (
    task_id TEXT PRIMARY KEY,
    task_type TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    current_node TEXT NOT NULL DEFAULT 'init',
    progress_current INTEGER NOT NULL DEFAULT 0,
    progress_total INTEGER NOT NULL DEFAULT 0,
    params_json TEXT NOT NULL,
    checkpoint_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT,
    error TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_created
    ON research_tasks (created_at DESC);

CREATE TABLE IF NOT EXISTS task_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    node TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_task_events_task_id
    ON task_events (task_id, id ASC);

CREATE TABLE IF NOT EXISTS copy_subscriptions (
    sub_id TEXT PRIMARY KEY,
    address TEXT NOT NULL,
    display_name TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'live',
    demo_key TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    allocation_usd REAL NOT NULL,
    max_position_pct REAL NOT NULL,
    max_delay_seconds INTEGER NOT NULL,
    max_slippage_cents REAL NOT NULL,
    stop_loss_pct REAL NOT NULL,
    max_drawdown_stop_pct REAL NOT NULL,
    avoid_categories_json TEXT NOT NULL DEFAULT '[]',
    auto_apply_ai INTEGER NOT NULL DEFAULT 1,
    review_interval_hours REAL NOT NULL DEFAULT 4.0,
    baseline_metrics_json TEXT NOT NULL DEFAULT '{}',
    cash_usd REAL NOT NULL,
    equity_usd REAL NOT NULL,
    realized_pnl_usd REAL NOT NULL DEFAULT 0.0,
    unrealized_pnl_usd REAL NOT NULL DEFAULT 0.0,
    peak_equity_usd REAL NOT NULL,
    max_drawdown_pct REAL NOT NULL DEFAULT 0.0,
    sim_step_count INTEGER NOT NULL DEFAULT 0,
    last_synced_ts INTEGER NOT NULL DEFAULT 0,
    last_review_at INTEGER NOT NULL DEFAULT 0,
    next_review_at INTEGER NOT NULL DEFAULT 0,
    stop_reason TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_copy_subs_status_next_review
    ON copy_subscriptions (status, next_review_at ASC);

CREATE TABLE IF NOT EXISTS copy_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sub_id TEXT NOT NULL,
    source_trade_id TEXT NOT NULL,
    condition_id TEXT NOT NULL,
    market_title TEXT NOT NULL,
    category TEXT NOT NULL,
    outcome TEXT NOT NULL,
    side TEXT NOT NULL,
    trader_price REAL NOT NULL,
    sim_fill_price REAL NOT NULL,
    slippage_cents REAL NOT NULL,
    shares REAL NOT NULL,
    notional_usd REAL NOT NULL,
    status TEXT NOT NULL,
    position_status TEXT NOT NULL DEFAULT 'CLOSED',
    exit_price REAL NOT NULL DEFAULT 0.0,
    closed_at INTEGER NOT NULL DEFAULT 0,
    skip_reason TEXT NOT NULL DEFAULT '',
    pnl_usd REAL NOT NULL DEFAULT 0.0,
    trade_ts INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    UNIQUE(sub_id, source_trade_id)
);

CREATE INDEX IF NOT EXISTS idx_copy_orders_sub_ts
    ON copy_orders (sub_id, trade_ts DESC, id DESC);

CREATE TABLE IF NOT EXISTS copy_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sub_id TEXT NOT NULL,
    trigger_type TEXT NOT NULL,
    action TEXT NOT NULL,
    summary TEXT NOT NULL,
    drift_signals_json TEXT NOT NULL DEFAULT '[]',
    before_params_json TEXT NOT NULL DEFAULT '{}',
    recommended_params_json TEXT NOT NULL DEFAULT '{}',
    after_params_json TEXT NOT NULL DEFAULT '{}',
    applied INTEGER NOT NULL DEFAULT 0,
    model TEXT NOT NULL DEFAULT '',
    token_usage_json TEXT NOT NULL DEFAULT '{}',
    metrics_snapshot_json TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_copy_reviews_sub_created
    ON copy_reviews (sub_id, created_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS chat_sessions (
    session_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    compacted_before_id INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chat_sessions_updated
    ON chat_sessions (updated_at DESC);

CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL DEFAULT '',
    tool_calls_json TEXT NOT NULL DEFAULT '[]',
    tool_call_id TEXT NOT NULL DEFAULT '',
    tool_name TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chat_messages_session
    ON chat_messages (session_id, id ASC);

CREATE TABLE IF NOT EXISTS user_memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category TEXT NOT NULL,
    mem_key TEXT NOT NULL UNIQUE,
    mem_value TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'user',
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_user_memories_cat
    ON user_memories (category, updated_at DESC);

CREATE TABLE IF NOT EXISTS episodic_memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    address TEXT NOT NULL DEFAULT '',
    outcome_tag TEXT NOT NULL DEFAULT 'lesson',
    lesson TEXT NOT NULL,
    metrics_json TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_episodic_created
    ON episodic_memories (created_at DESC);

CREATE TABLE IF NOT EXISTS procedural_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_key TEXT NOT NULL UNIQUE,
    rule_text TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.8,
    source TEXT NOT NULL DEFAULT 'reflection',
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS harness_runs (
    run_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL DEFAULT '',
    user_message TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ok',
    steps_used INTEGER NOT NULL DEFAULT 0,
    tool_calls_count INTEGER NOT NULL DEFAULT 0,
    doom_loop_triggers INTEGER NOT NULL DEFAULT 0,
    permission_blocks INTEGER NOT NULL DEFAULT 0,
    verifier_retries INTEGER NOT NULL DEFAULT 0,
    grounded_ok INTEGER NOT NULL DEFAULT 1,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cache_hit_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
    elapsed_ms INTEGER NOT NULL DEFAULT 0,
    tape_json TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_harness_runs_created
    ON harness_runs (created_at DESC);

CREATE TABLE IF NOT EXISTS live_copy_subscriptions (
    live_sub_id TEXT PRIMARY KEY,
    address TEXT NOT NULL,
    display_name TEXT NOT NULL,
    source_paper_sub_id TEXT NOT NULL DEFAULT '',
    paper_allocation_usd REAL NOT NULL DEFAULT 0.0,
    scale_ratio REAL NOT NULL DEFAULT 1.0,
    execution_mode TEXT NOT NULL DEFAULT 'dry_run',
    status TEXT NOT NULL DEFAULT 'active',
    max_usage_budget_usd REAL NOT NULL,
    spent_usd REAL NOT NULL DEFAULT 0.0,
    daily_spend_cap_usd REAL NOT NULL,
    max_order_usd REAL NOT NULL,
    max_position_pct REAL NOT NULL,
    max_delay_seconds INTEGER NOT NULL,
    max_slippage_cents REAL NOT NULL,
    stop_loss_pct REAL NOT NULL,
    max_drawdown_stop_pct REAL NOT NULL,
    avoid_categories_json TEXT NOT NULL DEFAULT '[]',
    auto_apply_ai INTEGER NOT NULL DEFAULT 1,
    review_interval_hours REAL NOT NULL DEFAULT 4.0,
    baseline_metrics_json TEXT NOT NULL DEFAULT '{}',
    equity_usd REAL NOT NULL,
    realized_pnl_usd REAL NOT NULL DEFAULT 0.0,
    peak_equity_usd REAL NOT NULL,
    max_drawdown_pct REAL NOT NULL DEFAULT 0.0,
    sync_step_count INTEGER NOT NULL DEFAULT 0,
    last_synced_ts INTEGER NOT NULL DEFAULT 0,
    last_review_at INTEGER NOT NULL DEFAULT 0,
    next_review_at INTEGER NOT NULL DEFAULT 0,
    stop_reason TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_live_subs_status_next_review
    ON live_copy_subscriptions (status, next_review_at ASC);

CREATE TABLE IF NOT EXISTS live_copy_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    live_sub_id TEXT NOT NULL,
    source_trade_id TEXT NOT NULL,
    condition_id TEXT NOT NULL,
    asset_id TEXT NOT NULL DEFAULT '',
    market_title TEXT NOT NULL,
    category TEXT NOT NULL,
    outcome TEXT NOT NULL,
    side TEXT NOT NULL,
    trader_price REAL NOT NULL,
    limit_price REAL NOT NULL,
    slippage_cents REAL NOT NULL,
    shares REAL NOT NULL,
    notional_usd REAL NOT NULL,
    execution_mode TEXT NOT NULL DEFAULT 'dry_run',
    exchange_order_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    position_status TEXT NOT NULL DEFAULT 'CLOSED',
    exit_price REAL NOT NULL DEFAULT 0.0,
    closed_at INTEGER NOT NULL DEFAULT 0,
    skip_reason TEXT NOT NULL DEFAULT '',
    pnl_usd REAL NOT NULL DEFAULT 0.0,
    trade_ts INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    UNIQUE(live_sub_id, source_trade_id)
);

CREATE INDEX IF NOT EXISTS idx_live_orders_sub_ts
    ON live_copy_orders (live_sub_id, trade_ts DESC, id DESC);

CREATE TABLE IF NOT EXISTS live_copy_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    live_sub_id TEXT NOT NULL,
    trigger_type TEXT NOT NULL,
    action TEXT NOT NULL,
    summary TEXT NOT NULL,
    drift_signals_json TEXT NOT NULL DEFAULT '[]',
    before_params_json TEXT NOT NULL DEFAULT '{}',
    recommended_params_json TEXT NOT NULL DEFAULT '{}',
    after_params_json TEXT NOT NULL DEFAULT '{}',
    applied INTEGER NOT NULL DEFAULT 0,
    model TEXT NOT NULL DEFAULT '',
    token_usage_json TEXT NOT NULL DEFAULT '{}',
    metrics_snapshot_json TEXT NOT NULL DEFAULT '{}',
    created_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_live_reviews_sub_created
    ON live_copy_reviews (live_sub_id, created_at DESC, id DESC);
"""


class SQLiteStore:
    """基于本地 SQLite 的轻量级持久化仓库（交易缓存、研报快照、LLM 追踪日志）。"""

    def __init__(self, db_path: Path | str) -> None:
        """初始化数据库连接并确保所需数据表与索引已创建。

        Args:
            db_path: SQLite 文件路径，传入 `":memory:"` 时使用内存数据库。
        """
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextlib.contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """创建启用 `sqlite3.Row` 的 SQLite 连接上下文，自动提交事务并在退出时关闭连接。"""
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        """执行建表 DDL、幂等列迁移（缓存命中监控）及可选 FTS5 全文检索索引初始化。"""
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            # 幂等升级旧库 llm_traces 表，增加 DeepSeek 前缀缓存命中与推理链统计字段
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(llm_traces)").fetchall()}
            if "cache_hit_tokens" not in cols:
                conn.execute("ALTER TABLE llm_traces ADD COLUMN cache_hit_tokens INTEGER DEFAULT 0")
            if "cache_miss_tokens" not in cols:
                conn.execute("ALTER TABLE llm_traces ADD COLUMN cache_miss_tokens INTEGER DEFAULT 0")
            if "reasoning_chars" not in cols:
                conn.execute("ALTER TABLE llm_traces ADD COLUMN reasoning_chars INTEGER DEFAULT 0")
            # 幂等升级旧库 copy_orders 表，增加未平仓/已平仓生命周期字段
            co_cols = {r["name"] for r in conn.execute("PRAGMA table_info(copy_orders)").fetchall()}
            if "position_status" not in co_cols:
                conn.execute("ALTER TABLE copy_orders ADD COLUMN position_status TEXT NOT NULL DEFAULT 'CLOSED'")
            if "exit_price" not in co_cols:
                conn.execute("ALTER TABLE copy_orders ADD COLUMN exit_price REAL NOT NULL DEFAULT 0.0")
            if "closed_at" not in co_cols:
                conn.execute("ALTER TABLE copy_orders ADD COLUMN closed_at INTEGER NOT NULL DEFAULT 0")
            # 将历史被风控拦截的订单统一标记为 SKIPPED，避免混入已平仓统计
            conn.execute(
                """
                UPDATE copy_orders
                SET position_status = 'SKIPPED'
                WHERE status LIKE 'SKIPPED%' AND position_status != 'SKIPPED'
                """
            )
            # 将真实交易员模拟盘中尚未真正平仓/结算的历史快照单（status='FILLED' 且 exit_price=0）纠正为未平仓 OPEN
            conn.execute(
                """
                UPDATE copy_orders
                SET status = 'OPEN', position_status = 'OPEN', pnl_usd = 0.0
                WHERE status = 'FILLED'
                  AND exit_price = 0.0
                  AND closed_at = 0
                  AND sub_id IN (SELECT sub_id FROM copy_subscriptions WHERE source = 'live')
                """
            )
            # 尝试初始化 SQLite 原生 FTS5 虚拟表（用于零依赖 BM25 记忆检索）
            try:
                conn.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                        layer, ref_id UNINDEXED, title, body
                    )
                    """
                )
                self._fts_enabled = True
            except sqlite3.OperationalError:
                self._fts_enabled = False

    def upsert_trades(self, trades: list[Trade]) -> int:
        """批量写入或覆盖交易员的历史成交流水缓存。

        Args:
            trades: 待入库的 `Trade` 列表。

        Returns:
            成功写入的记录条数。
        """
        if not trades:
            return 0
        sql = """
        INSERT OR REPLACE INTO trades_cache (
            trade_id, address, condition_id, asset_id, market_title,
            category, outcome, side, price, size, usdc_value,
            timestamp, market_liquidity_usd, tx_hash
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        rows = [
            (
                t.trade_id,
                t.address.lower(),
                t.condition_id,
                t.asset_id,
                t.market_title,
                t.category,
                t.outcome,
                t.side,
                t.price,
                t.size,
                t.usdc_value,
                t.timestamp,
                t.market_liquidity_usd,
                t.tx_hash,
            )
            for t in trades
        ]
        with self._connect() as conn:
            conn.executemany(sql, rows)
        return len(rows)

    def get_trades(self, address: str) -> list[Trade]:
        """按时间升序读取指定钱包地址的本地缓存成交记录。

        Args:
            address: 钱包地址（不区分大小写）。

        Returns:
            该地址对应的 `Trade` 列表。
        """
        sql = """
        SELECT * FROM trades_cache
        WHERE address = ?
        ORDER BY timestamp ASC
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (address.lower(),)).fetchall()
        return [
            Trade(
                trade_id=row["trade_id"],
                address=row["address"],
                condition_id=row["condition_id"],
                asset_id=row["asset_id"],
                market_title=row["market_title"],
                category=row["category"],
                outcome=row["outcome"],
                side=row["side"],
                price=row["price"],
                size=row["size"],
                usdc_value=row["usdc_value"],
                timestamp=row["timestamp"],
                market_liquidity_usd=row["market_liquidity_usd"],
                tx_hash=row["tx_hash"],
            )
            for row in rows
        ]

    def upsert_market(
        self,
        condition_id: str,
        title: str,
        category: str,
        liquidity_usd: float,
        volume_usd: float,
        closed: bool,
        raw_data: dict[str, Any],
    ) -> None:
        """写入或刷新单个预测市场的 Gamma 元数据缓存。

        Args:
            condition_id: 市场唯一标识。
            title: 市场问题标题。
            category: 所属板块分类（如 Macro / Politics / Crypto）。
            liquidity_usd: 市场流动性（美元）。
            volume_usd: 累计成交量（美元）。
            closed: 是否已结算关闭。
            raw_data: 接口返回的原始 JSON 字典。
        """
        sql = """
        INSERT OR REPLACE INTO markets_cache (
            condition_id, title, category, liquidity_usd,
            volume_usd, closed, raw_json, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """
        with self._connect() as conn:
            conn.execute(
                sql,
                (
                    condition_id,
                    title,
                    category,
                    liquidity_usd,
                    volume_usd,
                    1 if closed else 0,
                    json.dumps(raw_data, ensure_ascii=False),
                    int(time.time()),
                ),
            )

    def get_market(self, condition_id: str, max_age_seconds: int = 3600) -> dict[str, Any] | None:
        """读取未过期的市场元数据缓存；若不存在或超过 TTL 则返回 `None`。

        Args:
            condition_id: 市场唯一标识。
            max_age_seconds: 缓存有效期（秒），默认 3600 秒（1 小时）。

        Returns:
            命中且未过期时返回市场信息字典，否则返回 `None`。
        """
        sql = "SELECT * FROM markets_cache WHERE condition_id = ?"
        with self._connect() as conn:
            row = conn.execute(sql, (condition_id,)).fetchone()
        if not row:
            return None
        if int(time.time()) - int(row["updated_at"]) > max_age_seconds:
            return None
        return {
            "condition_id": row["condition_id"],
            "title": row["title"],
            "category": row["category"],
            "liquidity_usd": float(row["liquidity_usd"]),
            "volume_usd": float(row["volume_usd"]),
            "closed": bool(row["closed"]),
            "raw": json.loads(row["raw_json"]),
        }

    def save_report(self, report: TraderResearchReport) -> int:
        """持久化保存一份交易员体检报告快照。

        Args:
            report: 已完成的 `TraderResearchReport` 报告对象。

        Returns:
            新插入记录的自增主键 ID。
        """
        sql = """
        INSERT INTO trader_reports (
            address, tag, copyability_score, llm_verdict, report_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """
        llm_verdict = report.llm_profile.verdict if report.llm_profile else None
        with self._connect() as conn:
            cur = conn.execute(
                sql,
                (
                    report.address.lower(),
                    report.metrics.filter_verdict.tag,
                    report.metrics.copyability_score,
                    llm_verdict,
                    json.dumps(report.to_dict(), ensure_ascii=False),
                    report.analyzed_at,
                ),
            )
            return int(cur.lastrowid)

    def list_recent_reports(self, limit: int = 20) -> list[dict[str, Any]]:
        """按时间倒序列出最近保存的体检报告摘要。

        Args:
            limit: 返回条数上限，默认 20 条。

        Returns:
            包含报告 ID、地址、风控标签、评分与 LLM 结论的字典列表。
        """
        sql = """
        SELECT id, address, tag, copyability_score, llm_verdict, created_at
        FROM trader_reports
        ORDER BY created_at DESC, id DESC
        LIMIT ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (limit,)).fetchall()
        return [dict(row) for row in rows]

    def log_llm_trace(
        self,
        *,
        trace_type: str,
        prompt_version: str,
        model: str,
        messages: list[dict[str, Any]],
        response_text: str | None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        cache_hit_tokens: int = 0,
        cache_miss_tokens: int = 0,
        reasoning_chars: int = 0,
        latency_ms: int = 0,
        error: str | None = None,
    ) -> int:
        """记录单次 LLM 调用的全链路观测日志（含 DeepSeek 前缀缓存命中与推理链统计）。

        Args:
            trace_type: 业务调用类型（如 `trader_profiler`、`chat_react`）。
            prompt_version: 本次使用的 Prompt 模板版本号。
            model: 模型名称（`deepseek-chat` 或 `deepseek-reasoner`）。
            messages: 发送给模型的完整消息数组。
            response_text: 模型返回的原始文本，失败时为 `None`。
            prompt_tokens: 输入 Token 数。
            completion_tokens: 输出 Token 数。
            total_tokens: 总 Token 数。
            cache_hit_tokens: 命中 DeepSeek KV-Cache 前缀缓存的 Token 数。
            cache_miss_tokens: 未命中前缀缓存的输入 Token 数。
            reasoning_chars: 推理模型思维链字符长度。
            latency_ms: 请求总耗时（毫秒）。
            error: 异常错误信息（成功时为 `None`）。

        Returns:
            新插入日志记录的自增主键 ID。
        """
        sql = """
        INSERT INTO llm_traces (
            trace_type, prompt_version, model, messages_json,
            response_text, prompt_tokens, completion_tokens,
            total_tokens, cache_hit_tokens, cache_miss_tokens,
            reasoning_chars, latency_ms, error, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        with self._connect() as conn:
            cur = conn.execute(
                sql,
                (
                    trace_type,
                    prompt_version,
                    model,
                    json.dumps(messages, ensure_ascii=False),
                    response_text,
                    prompt_tokens,
                    completion_tokens,
                    total_tokens,
                    cache_hit_tokens,
                    cache_miss_tokens,
                    reasoning_chars,
                    latency_ms,
                    error,
                    int(time.time()),
                ),
            )
            return int(cur.lastrowid)

    def count_llm_traces(self) -> int:
        """统计 `llm_traces` 表中已记录的 LLM 调用总次数。"""
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM llm_traces").fetchone()
        return int(row["cnt"]) if row else 0

    def get_report_by_id(self, report_id: int) -> dict[str, Any] | None:
        """按主键 ID 读取单份完整交易员体检报告 JSON。

        Args:
            report_id: `trader_reports` 表的自增主键 ID。

        Returns:
            包含报告元信息与反序列化后 `report` 字典的对象；不存在时返回 `None`。
        """
        sql = "SELECT * FROM trader_reports WHERE id = ?"
        with self._connect() as conn:
            row = conn.execute(sql, (report_id,)).fetchone()
        if not row:
            return None
        return {
            "id": int(row["id"]),
            "address": row["address"],
            "tag": row["tag"],
            "copyability_score": float(row["copyability_score"]),
            "llm_verdict": row["llm_verdict"],
            "created_at": int(row["created_at"]),
            "report": json.loads(row["report_json"]),
        }

    def list_llm_traces(self, limit: int = 30) -> list[dict[str, Any]]:
        """按时间倒序列出最近的 LLM 调用追踪记录摘要，便于在页面监控 Token 与耗时。

        Args:
            limit: 返回条数上限，默认 30 条。

        Returns:
            包含模型名、Prompt 版本、Token 数、耗时与错误状态的字典列表。
        """
        sql = """
        SELECT id, trace_type, prompt_version, model,
               prompt_tokens, completion_tokens, total_tokens,
               COALESCE(cache_hit_tokens, 0) AS cache_hit_tokens,
               COALESCE(cache_miss_tokens, 0) AS cache_miss_tokens,
               COALESCE(reasoning_chars, 0) AS reasoning_chars,
               latency_ms, error, created_at
        FROM llm_traces
        ORDER BY id DESC
        LIMIT ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (limit,)).fetchall()
        return [dict(row) for row in rows]

    def create_task(
        self,
        *,
        task_id: str,
        task_type: str,
        title: str,
        params: dict[str, Any],
        status: str = "pending",
        current_node: str = "init",
    ) -> None:
        """在 `research_tasks` 表中创建一条新的异步调研长任务记录。

        Args:
            task_id: 全局唯一任务 ID。
            task_type: 任务类型（如 `batch_scan` 或 `single_inspect`）。
            title: 展示给用户的任务标题。
            params: 任务初始请求参数字典。
            status: 初始状态，默认为 `pending`。
            current_node: 工作流当前所处节点名。
        """
        now = int(time.time())
        sql = """
        INSERT INTO research_tasks (
            task_id, task_type, title, status, current_node,
            progress_current, progress_total, params_json,
            checkpoint_json, result_json, error, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, 0, 0, ?, '{}', NULL, NULL, ?, ?)
        """
        with self._connect() as conn:
            conn.execute(
                sql,
                (
                    task_id,
                    task_type,
                    title,
                    status,
                    current_node,
                    json.dumps(params, ensure_ascii=False),
                    now,
                    now,
                ),
            )

    def update_task(
        self,
        task_id: str,
        *,
        status: str | None = None,
        current_node: str | None = None,
        progress_current: int | None = None,
        progress_total: int | None = None,
        checkpoint: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        """增量更新异步任务状态、工作流节点进度、Checkpoint 快照或最终结果。

        Args:
            task_id: 目标任务 ID。
            status: 新状态（`pending/running/waiting_review/completed/failed/cancelled`）。
            current_node: 当前执行的工作流节点名称。
            progress_current: 当前已完成子项计数。
            progress_total: 子项总数。
            checkpoint: 工作流状态机快照字典，用于人工介入恢复与断点续跑。
            result: 最终结构化输出字典。
            error: 失败时的异常信息。
        """
        updates: list[str] = ["updated_at = ?"]
        values: list[Any] = [int(time.time())]

        if status is not None:
            updates.append("status = ?")
            values.append(status)
        if current_node is not None:
            updates.append("current_node = ?")
            values.append(current_node)
        if progress_current is not None:
            updates.append("progress_current = ?")
            values.append(progress_current)
        if progress_total is not None:
            updates.append("progress_total = ?")
            values.append(progress_total)
        if checkpoint is not None:
            updates.append("checkpoint_json = ?")
            values.append(json.dumps(checkpoint, ensure_ascii=False))
        if result is not None:
            updates.append("result_json = ?")
            values.append(json.dumps(result, ensure_ascii=False))
        if error is not None:
            updates.append("error = ?")
            values.append(error)

        values.append(task_id)
        sql = f"UPDATE research_tasks SET {', '.join(updates)} WHERE task_id = ?"
        with self._connect() as conn:
            conn.execute(sql, values)

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        """查询单个异步任务的完整状态、Checkpoint 快照与执行结果。

        Args:
            task_id: 任务 ID。

        Returns:
            反序列化后的任务详情字典；若不存在返回 `None`。
        """
        sql = "SELECT * FROM research_tasks WHERE task_id = ?"
        with self._connect() as conn:
            row = conn.execute(sql, (task_id,)).fetchone()
        if not row:
            return None
        return {
            "task_id": row["task_id"],
            "task_type": row["task_type"],
            "title": row["title"],
            "status": row["status"],
            "current_node": row["current_node"],
            "progress_current": int(row["progress_current"]),
            "progress_total": int(row["progress_total"]),
            "params": json.loads(row["params_json"]),
            "checkpoint": json.loads(row["checkpoint_json"] or "{}"),
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "error": row["error"],
            "created_at": int(row["created_at"]),
            "updated_at": int(row["updated_at"]),
        }

    def list_tasks(self, limit: int = 30) -> list[dict[str, Any]]:
        """按创建时间倒序列出历史异步任务摘要（不含大体积 checkpoint 详情）。

        Args:
            limit: 返回条数上限。

        Returns:
            任务摘要字典列表。
        """
        sql = """
        SELECT task_id, task_type, title, status, current_node,
               progress_current, progress_total, error, created_at, updated_at
        FROM research_tasks
        ORDER BY created_at DESC, rowid DESC
        LIMIT ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (limit,)).fetchall()
        return [dict(row) for row in rows]

    def append_task_event(
        self,
        *,
        task_id: str,
        event_type: str,
        message: str,
        node: str = "",
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """追加一条异步任务进度事件，同时持久化到 SQLite 供 SSE 断线重连回放。

        Args:
            task_id: 所属任务 ID。
            event_type: 事件类型（如 `node_enter`、`progress`、`waiting_review`、`completed`）。
            message: 面向用户的可读进度文案。
            node: 关联的工作流节点名称。
            payload: 附带结构化数据字典。

        Returns:
            包含自增事件 `id` 与完整字段的事件字典。
        """
        now = int(time.time())
        body = payload or {}
        sql = """
        INSERT INTO task_events (task_id, event_type, node, message, payload_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """
        with self._connect() as conn:
            cur = conn.execute(
                sql,
                (task_id, event_type, node, message, json.dumps(body, ensure_ascii=False), now),
            )
            event_id = int(cur.lastrowid)
        return {
            "id": event_id,
            "task_id": task_id,
            "event_type": event_type,
            "node": node,
            "message": message,
            "payload": body,
            "created_at": now,
        }

    def list_task_events(self, task_id: str, after_id: int = 0) -> list[dict[str, Any]]:
        """按事件 ID 升序读取某任务的增量进度事件，支持 SSE 断线续传。

        Args:
            task_id: 任务 ID。
            after_id: 仅返回 `id > after_id` 的新事件。

        Returns:
            事件字典列表。
        """
        sql = """
        SELECT id, task_id, event_type, node, message, payload_json, created_at
        FROM task_events
        WHERE task_id = ? AND id > ?
        ORDER BY id ASC
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (task_id, after_id)).fetchall()
        return [
            {
                "id": int(r["id"]),
                "task_id": r["task_id"],
                "event_type": r["event_type"],
                "node": r["node"],
                "message": r["message"],
                "payload": json.loads(r["payload_json"] or "{}"),
                "created_at": int(r["created_at"]),
            }
            for r in rows
        ]

    # ---------- 智能模拟跟单（Paper Copy-Trading）持久化 ----------

    @staticmethod
    def _row_to_subscription(row: sqlite3.Row) -> dict[str, Any]:
        """将 `copy_subscriptions` 表行转换为结构化字典并反序列化 JSON 字段。"""
        return {
            "sub_id": row["sub_id"],
            "address": row["address"],
            "display_name": row["display_name"],
            "source": row["source"],
            "demo_key": row["demo_key"],
            "status": row["status"],
            "allocation_usd": float(row["allocation_usd"]),
            "max_position_pct": float(row["max_position_pct"]),
            "max_delay_seconds": int(row["max_delay_seconds"]),
            "max_slippage_cents": float(row["max_slippage_cents"]),
            "stop_loss_pct": float(row["stop_loss_pct"]),
            "max_drawdown_stop_pct": float(row["max_drawdown_stop_pct"]),
            "avoid_categories": json.loads(row["avoid_categories_json"] or "[]"),
            "auto_apply_ai": bool(row["auto_apply_ai"]),
            "review_interval_hours": float(row["review_interval_hours"]),
            "baseline_metrics": json.loads(row["baseline_metrics_json"] or "{}"),
            "cash_usd": float(row["cash_usd"]),
            "equity_usd": float(row["equity_usd"]),
            "realized_pnl_usd": float(row["realized_pnl_usd"]),
            "unrealized_pnl_usd": float(row["unrealized_pnl_usd"]),
            "peak_equity_usd": float(row["peak_equity_usd"]),
            "max_drawdown_pct": float(row["max_drawdown_pct"]),
            "sim_step_count": int(row["sim_step_count"]),
            "last_synced_ts": int(row["last_synced_ts"]),
            "last_review_at": int(row["last_review_at"]),
            "next_review_at": int(row["next_review_at"]),
            "stop_reason": row["stop_reason"] or "",
            "created_at": int(row["created_at"]),
            "updated_at": int(row["updated_at"]),
        }

    def create_copy_subscription(self, sub: dict[str, Any]) -> dict[str, Any]:
        """新增一条智能模拟跟单订阅配置并初始化模拟资金账本。

        Args:
            sub: 包含 `sub_id`、交易员地址、资金与风控参数的字典。

        Returns:
            持久化后的订阅记录字典。
        """
        now = int(time.time())
        interval_sec = max(60, int(float(sub.get("review_interval_hours", 4.0)) * 3600))
        allocation = float(sub["allocation_usd"])
        sql = """
        INSERT INTO copy_subscriptions (
            sub_id, address, display_name, source, demo_key, status,
            allocation_usd, max_position_pct, max_delay_seconds, max_slippage_cents,
            stop_loss_pct, max_drawdown_stop_pct, avoid_categories_json,
            auto_apply_ai, review_interval_hours, baseline_metrics_json,
            cash_usd, equity_usd, realized_pnl_usd, unrealized_pnl_usd,
            peak_equity_usd, max_drawdown_pct, sim_step_count,
            last_synced_ts, last_review_at, next_review_at, stop_reason,
            created_at, updated_at
        ) VALUES (
            ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?,
            ?, ?, ?,
            ?, ?, ?,
            ?, ?, 0.0, 0.0,
            ?, 0.0, 0,
            ?, 0, ?, '',
            ?, ?
        )
        """
        with self._connect() as conn:
            conn.execute(
                sql,
                (
                    sub["sub_id"],
                    sub["address"].lower(),
                    sub["display_name"],
                    sub.get("source", "live"),
                    sub.get("demo_key", ""),
                    sub.get("status", "active"),
                    allocation,
                    float(sub.get("max_position_pct", 5.0)),
                    int(sub.get("max_delay_seconds", 60)),
                    float(sub.get("max_slippage_cents", 0.025)),
                    float(sub.get("stop_loss_pct", 0.30)),
                    float(sub.get("max_drawdown_stop_pct", 0.15)),
                    json.dumps(sub.get("avoid_categories") or [], ensure_ascii=False),
                    1 if sub.get("auto_apply_ai", True) else 0,
                    float(sub.get("review_interval_hours", 4.0)),
                    json.dumps(sub.get("baseline_metrics") or {}, ensure_ascii=False),
                    allocation,
                    allocation,
                    allocation,
                    int(sub.get("last_synced_ts", now)),
                    int(sub.get("next_review_at", now + interval_sec)),
                    now,
                    now,
                ),
            )
        return self.get_copy_subscription(sub["sub_id"]) or sub

    def get_copy_subscription(self, sub_id: str) -> dict[str, Any] | None:
        """按 `sub_id` 查询单条模拟跟单订阅详情。"""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM copy_subscriptions WHERE sub_id = ?", (sub_id,)).fetchone()
        return self._row_to_subscription(row) if row else None

    def list_copy_subscriptions(self, status: str | None = None) -> list[dict[str, Any]]:
        """列出模拟跟单订阅列表，可按状态（`active/paused/stopped`）过滤。

        Args:
            status: 可选状态过滤值；为 `None` 时返回全部记录。

        Returns:
            按创建时间倒序排列的订阅字典列表。
        """
        if status:
            sql = """
            SELECT s.*,
                   (SELECT COUNT(*) FROM copy_orders o WHERE o.sub_id = s.sub_id) AS orders_count,
                   (SELECT COUNT(*) FROM copy_reviews r WHERE r.sub_id = s.sub_id) AS reviews_count
            FROM copy_subscriptions s
            WHERE s.status = ?
            ORDER BY s.created_at DESC
            """
            params: tuple[Any, ...] = (status,)
        else:
            sql = """
            SELECT s.*,
                   (SELECT COUNT(*) FROM copy_orders o WHERE o.sub_id = s.sub_id) AS orders_count,
                   (SELECT COUNT(*) FROM copy_reviews r WHERE r.sub_id = s.sub_id) AS reviews_count
            FROM copy_subscriptions s
            ORDER BY s.created_at DESC
            """
            params = ()
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        results: list[dict[str, Any]] = []
        for r in rows:
            item = self._row_to_subscription(r)
            item["orders_count"] = int(r["orders_count"])
            item["reviews_count"] = int(r["reviews_count"])
            results.append(item)
        return results

    def list_due_copy_subscriptions(self, now_ts: int | None = None) -> list[dict[str, Any]]:
        """查询已到 4 小时 AI 复盘时间的活跃（`active`）模拟跟单列表。

        Args:
            now_ts: 基准 Unix 时间戳；未传时取当前系统时间。

        Returns:
            所有满足 `status = 'active'` 且 `next_review_at <= now_ts` 的订阅列表。
        """
        ts = now_ts if now_ts is not None else int(time.time())
        sql = """
        SELECT * FROM copy_subscriptions
        WHERE status = 'active' AND next_review_at <= ?
        ORDER BY next_review_at ASC
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (ts,)).fetchall()
        return [self._row_to_subscription(r) for r in rows]

    def update_copy_subscription(self, sub_id: str, fields: dict[str, Any]) -> dict[str, Any] | None:
        """按需增量更新模拟跟单的参数、账本净值、状态或下次复盘时间。

        Args:
            sub_id: 目标订阅 ID。
            fields: 要更新的字段键值对字典。

        Returns:
            更新后的完整订阅记录；若不存在返回 `None`。
        """
        if not fields:
            return self.get_copy_subscription(sub_id)
        allowed_json = {
            "avoid_categories": "avoid_categories_json",
            "baseline_metrics": "baseline_metrics_json",
        }
        allowed_direct = {
            "display_name",
            "status",
            "allocation_usd",
            "max_position_pct",
            "max_delay_seconds",
            "max_slippage_cents",
            "stop_loss_pct",
            "max_drawdown_stop_pct",
            "auto_apply_ai",
            "review_interval_hours",
            "cash_usd",
            "equity_usd",
            "realized_pnl_usd",
            "unrealized_pnl_usd",
            "peak_equity_usd",
            "max_drawdown_pct",
            "sim_step_count",
            "last_synced_ts",
            "last_review_at",
            "next_review_at",
            "stop_reason",
        }
        updates: list[str] = ["updated_at = ?"]
        values: list[Any] = [int(time.time())]

        for key, val in fields.items():
            if key in allowed_json:
                updates.append(f"{allowed_json[key]} = ?")
                values.append(json.dumps(val, ensure_ascii=False))
            elif key in allowed_direct:
                updates.append(f"{key} = ?")
                if key == "auto_apply_ai":
                    values.append(1 if val else 0)
                else:
                    values.append(val)

        values.append(sub_id)
        sql = f"UPDATE copy_subscriptions SET {', '.join(updates)} WHERE sub_id = ?"
        with self._connect() as conn:
            conn.execute(sql, values)
        return self.get_copy_subscription(sub_id)

    def insert_copy_order(self, order: dict[str, Any]) -> bool:
        """幂等插入一条模拟跟单开仓、平仓或拦截记录（按 `sub_id + source_trade_id` 去重）。

        Args:
            order: 模拟跟单订单字段字典。

        Returns:
            成功新插入返回 `True`，重复忽略返回 `False`。
        """
        st = str(order["status"])
        pos_status = str(
            order.get("position_status")
            or ("OPEN" if st == "OPEN" else "SKIPPED" if st.startswith("SKIPPED") else "CLOSED")
        )
        sql = """
        INSERT OR IGNORE INTO copy_orders (
            sub_id, source_trade_id, condition_id, market_title, category,
            outcome, side, trader_price, sim_fill_price, slippage_cents,
            shares, notional_usd, status, position_status, exit_price, closed_at,
            skip_reason, pnl_usd, trade_ts, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        with self._connect() as conn:
            cur = conn.execute(
                sql,
                (
                    order["sub_id"],
                    order["source_trade_id"],
                    order["condition_id"],
                    order["market_title"],
                    order.get("category", "Unknown"),
                    order.get("outcome", "Yes"),
                    order.get("side", "BUY"),
                    float(order["trader_price"]),
                    float(order["sim_fill_price"]),
                    float(order.get("slippage_cents", 0.0)),
                    float(order.get("shares", 0.0)),
                    float(order.get("notional_usd", 0.0)),
                    st,
                    pos_status,
                    float(order.get("exit_price", 0.0)),
                    int(order.get("closed_at", 0)),
                    order.get("skip_reason", ""),
                    float(order.get("pnl_usd", 0.0)),
                    int(order["trade_ts"]),
                    int(time.time()),
                ),
            )
            return cur.rowcount > 0

    def list_open_copy_orders(self, sub_id: str) -> list[dict[str, Any]]:
        """按开仓时间升序列出指定模拟跟单账户当前所有未平仓（`OPEN`）持仓单。"""
        sql = """
        SELECT * FROM copy_orders
        WHERE sub_id = ? AND position_status = 'OPEN'
        ORDER BY trade_ts ASC, id ASC
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (sub_id,)).fetchall()
        return [dict(r) for r in rows]

    def close_copy_order(
        self,
        order_id: int,
        *,
        status: str,
        exit_price: float,
        pnl_usd: float,
        closed_at: int,
        skip_reason: str = "",
    ) -> bool:
        """将一条未平仓模拟跟单更新为已平仓（跟卖或结算）并写入精确已实现盈亏。

        Args:
            order_id: `copy_orders.id` 主键。
            status: 平仓状态（如 `CLOSED_SOLD` 或 `CLOSED_SETTLED`）。
            exit_price: 卖出平仓价或市场结算赔付价（赢方 `1.0` / 输方 `0.0`）。
            pnl_usd: 该笔最终已实现净盈亏（USD）。
            closed_at: 平仓或结算时间戳。
            skip_reason: 平仓说明文案（如跟卖平仓或市场结算赢/输）。

        Returns:
            成功由 `OPEN` 转为 `CLOSED` 返回 `True`。
        """
        sql = """
        UPDATE copy_orders
        SET status = ?,
            position_status = 'CLOSED',
            exit_price = ?,
            pnl_usd = ?,
            closed_at = ?,
            skip_reason = ?
        WHERE id = ? AND position_status = 'OPEN'
        """
        with self._connect() as conn:
            cur = conn.execute(
                sql,
                (status, round(float(exit_price), 4), round(float(pnl_usd), 2), int(closed_at), skip_reason, int(order_id)),
            )
            return cur.rowcount > 0

    def list_copy_orders(self, sub_id: str, limit: int = 100) -> list[dict[str, Any]]:
        """按成交时间倒序列出指定模拟跟单账户的成交与拦截明细。

        Args:
            sub_id: 订阅 ID。
            limit: 返回条数上限。

        Returns:
            模拟跟单记录字典列表。
        """
        sql = """
        SELECT * FROM copy_orders
        WHERE sub_id = ?
        ORDER BY trade_ts DESC, id DESC
        LIMIT ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (sub_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def insert_copy_review(self, review: dict[str, Any]) -> int:
        """持久化保存一次 AI 4 小时复盘评估结论与参数调整快照。

        Args:
            review: 复盘结论、漂移信号、前后参数快照与模型消耗字典。

        Returns:
            新插入复盘记录的自增 ID。
        """
        sql = """
        INSERT INTO copy_reviews (
            sub_id, trigger_type, action, summary,
            drift_signals_json, before_params_json, recommended_params_json,
            after_params_json, applied, model, token_usage_json,
            metrics_snapshot_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        with self._connect() as conn:
            cur = conn.execute(
                sql,
                (
                    review["sub_id"],
                    review.get("trigger_type", "scheduled_4h"),
                    review["action"],
                    review["summary"],
                    json.dumps(review.get("drift_signals") or [], ensure_ascii=False),
                    json.dumps(review.get("before_params") or {}, ensure_ascii=False),
                    json.dumps(review.get("recommended_params") or {}, ensure_ascii=False),
                    json.dumps(review.get("after_params") or {}, ensure_ascii=False),
                    1 if review.get("applied") else 0,
                    review.get("model", ""),
                    json.dumps(review.get("token_usage") or {}, ensure_ascii=False),
                    json.dumps(review.get("metrics_snapshot") or {}, ensure_ascii=False),
                    int(time.time()),
                ),
            )
            return int(cur.lastrowid)

    def list_copy_reviews(self, sub_id: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        """按时间倒序列出 AI 4 小时复盘历史记录（可指定单订阅或查全局）。

        Args:
            sub_id: 可选订阅 ID；为 `None` 时返回全局最新复盘记录。
            limit: 返回条数上限。

        Returns:
            反序列化 JSON 后的复盘记录字典列表。
        """
        if sub_id:
            sql = "SELECT * FROM copy_reviews WHERE sub_id = ? ORDER BY created_at DESC, id DESC LIMIT ?"
            params: tuple[Any, ...] = (sub_id, limit)
        else:
            sql = "SELECT * FROM copy_reviews ORDER BY created_at DESC, id DESC LIMIT ?"
            params = (limit,)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        results: list[dict[str, Any]] = []
        for r in rows:
            results.append(
                {
                    "id": int(r["id"]),
                    "sub_id": r["sub_id"],
                    "trigger_type": r["trigger_type"],
                    "action": r["action"],
                    "summary": r["summary"],
                    "drift_signals": json.loads(r["drift_signals_json"] or "[]"),
                    "before_params": json.loads(r["before_params_json"] or "{}"),
                    "recommended_params": json.loads(r["recommended_params_json"] or "{}"),
                    "after_params": json.loads(r["after_params_json"] or "{}"),
                    "applied": bool(r["applied"]),
                    "model": r["model"],
                    "token_usage": json.loads(r["token_usage_json"] or "{}"),
                    "metrics_snapshot": json.loads(r["metrics_snapshot_json"] or "{}"),
                    "created_at": int(r["created_at"]),
                }
            )
        return results

    def mark_copy_review_applied(self, review_id: int, after_params: dict[str, Any]) -> None:
        """将某条待人工确认的 AI 复盘建议标记为已采纳并记录生效参数。

        Args:
            review_id: `copy_reviews` 表主键 ID。
            after_params: 采纳后实际生效的参数字典。
        """
        sql = "UPDATE copy_reviews SET applied = 1, after_params_json = ? WHERE id = ?"
        with self._connect() as conn:
            conn.execute(sql, (json.dumps(after_params, ensure_ascii=False), review_id))

    # ---------- V2 会话管理与长期记忆持久化 ----------

    def create_chat_session(self, session_id: str, title: str = "新调研对话") -> dict[str, Any]:
        """创建一个新的多轮调研对话会话记录。

        Args:
            session_id: 全局唯一会话 ID。
            title: 会话标题。

        Returns:
            创建后的会话字典。
        """
        now = int(time.time())
        sql = """
        INSERT INTO chat_sessions (session_id, title, summary, compacted_before_id, created_at, updated_at)
        VALUES (?, ?, '', 0, ?, ?)
        """
        with self._connect() as conn:
            conn.execute(sql, (session_id, title, now, now))
        return self.get_chat_session(session_id) or {"session_id": session_id, "title": title}

    def get_chat_session(self, session_id: str) -> dict[str, Any] | None:
        """按 `session_id` 查询单个对话会话的元信息与滚动摘要。"""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM chat_sessions WHERE session_id = ?", (session_id,)).fetchone()
        return dict(row) if row else None

    def list_chat_sessions(self, limit: int = 30) -> list[dict[str, Any]]:
        """按最近更新时间倒序列出历史对话会话及其消息总数。

        Args:
            limit: 返回会话数量上限。

        Returns:
            含 `message_count` 字段的会话字典列表。
        """
        sql = """
        SELECT s.*,
               (SELECT COUNT(*) FROM chat_messages m WHERE m.session_id = s.session_id AND m.role IN ('user', 'assistant')) AS message_count
        FROM chat_sessions s
        ORDER BY s.updated_at DESC
        LIMIT ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (limit,)).fetchall()
        return [dict(r) for r in rows]

    def update_chat_session(
        self,
        session_id: str,
        *,
        title: str | None = None,
        summary: str | None = None,
        compacted_before_id: int | None = None,
    ) -> dict[str, Any] | None:
        """更新会话标题、滚动摘要或上下文压缩水位线 `compacted_before_id`。

        Args:
            session_id: 目标会话 ID。
            title: 新标题（可选）。
            summary: 压缩后的早期对话滚动摘要（可选）。
            compacted_before_id: 已压缩消息的最大 ID 水位线（可选）。

        Returns:
            更新后的会话字典；不存在时返回 `None`。
        """
        updates: list[str] = ["updated_at = ?"]
        values: list[Any] = [int(time.time())]
        if title is not None:
            updates.append("title = ?")
            values.append(title)
        if summary is not None:
            updates.append("summary = ?")
            values.append(summary)
        if compacted_before_id is not None:
            updates.append("compacted_before_id = ?")
            values.append(int(compacted_before_id))
        values.append(session_id)
        sql = f"UPDATE chat_sessions SET {', '.join(updates)} WHERE session_id = ?"
        with self._connect() as conn:
            conn.execute(sql, values)
        return self.get_chat_session(session_id)

    def delete_chat_session(self, session_id: str) -> None:
        """删除指定会话及其全部历史消息记录。"""
        with self._connect() as conn:
            conn.execute("DELETE FROM chat_messages WHERE session_id = ?", (session_id,))
            conn.execute("DELETE FROM chat_sessions WHERE session_id = ?", (session_id,))

    def append_chat_message(
        self,
        *,
        session_id: str,
        role: str,
        content: str = "",
        tool_calls: list[dict[str, Any]] | None = None,
        tool_call_id: str = "",
        tool_name: str = "",
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """向指定会话追加一条消息（支持 `user`、`assistant`、`tool` 角色及工具调用轨迹）。

        Args:
            session_id: 会话 ID。
            role: 消息角色（`user` / `assistant` / `tool`）。
            content: 文本内容。
            tool_calls: 助手发起的工具调用数组（OpenAI 格式）。
            tool_call_id: `tool` 角色消息对应的调用 ID。
            tool_name: 工具名称。
            meta: 扩展元数据（如本次耗时、Token 用量、调用轨迹摘要）。

        Returns:
            包含自增 `id` 的消息字典。
        """
        now = int(time.time())
        sql = """
        INSERT INTO chat_messages (
            session_id, role, content, tool_calls_json,
            tool_call_id, tool_name, meta_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """
        with self._connect() as conn:
            cur = conn.execute(
                sql,
                (
                    session_id,
                    role,
                    content,
                    json.dumps(tool_calls or [], ensure_ascii=False),
                    tool_call_id,
                    tool_name,
                    json.dumps(meta or {}, ensure_ascii=False),
                    now,
                ),
            )
            msg_id = int(cur.lastrowid)
            conn.execute("UPDATE chat_sessions SET updated_at = ? WHERE session_id = ?", (now, session_id))
        return {
            "id": msg_id,
            "session_id": session_id,
            "role": role,
            "content": content,
            "tool_calls": tool_calls or [],
            "tool_call_id": tool_call_id,
            "tool_name": tool_name,
            "meta": meta or {},
            "created_at": now,
        }

    def list_chat_messages(self, session_id: str, *, after_id: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        """按消息 ID 升序读取会话历史消息，支持通过 `after_id` 只读取未压缩窗口。

        Args:
            session_id: 会话 ID。
            after_id: 仅返回 `id > after_id` 的消息。
            limit: 返回条数上限。

        Returns:
            反序列化 JSON 后的消息字典列表。
        """
        sql = """
        SELECT * FROM chat_messages
        WHERE session_id = ? AND id > ?
        ORDER BY id ASC
        LIMIT ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (session_id, after_id, limit)).fetchall()
        return [
            {
                "id": int(r["id"]),
                "session_id": r["session_id"],
                "role": r["role"],
                "content": r["content"],
                "tool_calls": json.loads(r["tool_calls_json"] or "[]"),
                "tool_call_id": r["tool_call_id"],
                "tool_name": r["tool_name"],
                "meta": json.loads(r["meta_json"] or "{}"),
                "created_at": int(r["created_at"]),
            }
            for r in rows
        ]

    def upsert_user_memory(
        self, *, category: str, mem_key: str, mem_value: str, source: str = "agent"
    ) -> dict[str, Any]:
        """写入或更新一条跨会话持久化的长期记忆（如跟单本金、赛道偏好、钱包黑白名单）。

        Args:
            category: 记忆分类（如 `preference`、`risk_rule`、`watchlist_note`、`blacklist`）。
            mem_key: 唯一记忆键名（用于去重覆写）。
            mem_value: 记忆内容文本。
            source: 写入来源（`user` 手动 或 `agent` 自动提取）。

        Returns:
            最新落库的记忆记录字典。
        """
        now = int(time.time())
        sql = """
        INSERT INTO user_memories (category, mem_key, mem_value, source, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(mem_key) DO UPDATE SET
            category = excluded.category,
            mem_value = excluded.mem_value,
            source = excluded.source,
            updated_at = excluded.updated_at
        """
        with self._connect() as conn:
            conn.execute(sql, (category.strip(), mem_key.strip(), mem_value.strip(), source, now))
            row = conn.execute("SELECT * FROM user_memories WHERE mem_key = ?", (mem_key.strip(),)).fetchone()
            if getattr(self, "_fts_enabled", False) and row:
                ref_id = f"semantic:{row['id']}"
                conn.execute("DELETE FROM memory_fts WHERE ref_id = ?", (ref_id,))
                conn.execute(
                    "INSERT INTO memory_fts (layer, ref_id, title, body) VALUES (?, ?, ?, ?)",
                    ("semantic", ref_id, f"{category} {mem_key}", mem_value.strip()),
                )
        return dict(row) if row else {"category": category, "mem_key": mem_key, "mem_value": mem_value}

    def list_user_memories(self, category: str | None = None) -> list[dict[str, Any]]:
        """读取所有或指定分类的跨会话长期记忆，用于注入对话 System Prompt。

        Args:
            category: 可选记忆分类过滤；为 `None` 时返回全部记忆。

        Returns:
            按更新时间倒序排列的记忆字典列表。
        """
        if category:
            sql = "SELECT * FROM user_memories WHERE category = ? ORDER BY updated_at DESC"
            params: tuple[Any, ...] = (category,)
        else:
            sql = "SELECT * FROM user_memories ORDER BY category ASC, updated_at DESC"
            params = ()
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def delete_user_memory(self, mem_id: int) -> None:
        """按主键 ID 删除单条用户语义记忆并同步清理 FTS5 索引。"""
        with self._connect() as conn:
            conn.execute("DELETE FROM user_memories WHERE id = ?", (mem_id,))
            if getattr(self, "_fts_enabled", False):
                conn.execute("DELETE FROM memory_fts WHERE ref_id = ?", (f"semantic:{mem_id}",))

    # ---------- V3 三层认知记忆（情景记忆 / 程序规则 / FTS5 混合检索）与崩溃自愈 ----------

    def add_episodic_memory(
        self,
        *,
        title: str,
        lesson: str,
        address: str = "",
        outcome_tag: str = "lesson",
        metrics: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """写入一条情景记忆（Episodic Memory），记录真实踩坑或成功复盘教训供后续检索。

        Args:
            title: 情景简短标题（如 `streajjkti888 浮亏陷阱`）。
            lesson: 结构化教训总结。
            address: 关联钱包地址（可选）。
            outcome_tag: 结果标签（如 `STOP`、`ADJUST_PARAMS`、`AVOID`、`ALPHA`）。
            metrics: 关联量化指标快照。

        Returns:
            持久化后的情景记忆字典。
        """
        now = int(time.time())
        sql = """
        INSERT INTO episodic_memories (title, address, outcome_tag, lesson, metrics_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """
        with self._connect() as conn:
            cur = conn.execute(
                sql,
                (
                    title.strip(),
                    address.lower().strip(),
                    outcome_tag.strip(),
                    lesson.strip(),
                    json.dumps(metrics or {}, ensure_ascii=False),
                    now,
                ),
            )
            ep_id = int(cur.lastrowid)
            if getattr(self, "_fts_enabled", False):
                conn.execute(
                    "INSERT INTO memory_fts (layer, ref_id, title, body) VALUES (?, ?, ?, ?)",
                    ("episodic", f"episodic:{ep_id}", f"{title} {outcome_tag}", f"{address} {lesson}"),
                )
        return {
            "id": ep_id,
            "title": title.strip(),
            "address": address.lower().strip(),
            "outcome_tag": outcome_tag.strip(),
            "lesson": lesson.strip(),
            "metrics": metrics or {},
            "created_at": now,
        }

    def list_episodic_memories(self, limit: int = 30) -> list[dict[str, Any]]:
        """按时间倒序列出已沉淀的情景记忆案例列表。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM episodic_memories ORDER BY created_at DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "title": r["title"],
                "address": r["address"],
                "outcome_tag": r["outcome_tag"],
                "lesson": r["lesson"],
                "metrics": json.loads(r["metrics_json"] or "{}"),
                "created_at": int(r["created_at"]),
            }
            for r in rows
        ]

    def upsert_procedural_rule(
        self,
        *,
        rule_key: str,
        rule_text: str,
        confidence: float = 0.85,
        source: str = "reflection",
    ) -> dict[str, Any]:
        """写入或更新一条程序记忆规则（Procedural Memory，即沉淀的方法论启发式规则）。

        Args:
            rule_key: 规则唯一键名。
            rule_text: 可执行的选人或风控方法论规则文本。
            confidence: 规则置信度（0~1）。
            source: 规则来源（`reflection` / `user`）。

        Returns:
            持久化后的程序规则字典。
        """
        now = int(time.time())
        sql = """
        INSERT INTO procedural_rules (rule_key, rule_text, confidence, source, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(rule_key) DO UPDATE SET
            rule_text = excluded.rule_text,
            confidence = excluded.confidence,
            source = excluded.source,
            updated_at = excluded.updated_at
        """
        with self._connect() as conn:
            conn.execute(sql, (rule_key.strip(), rule_text.strip(), float(confidence), source, now))
            row = conn.execute("SELECT * FROM procedural_rules WHERE rule_key = ?", (rule_key.strip(),)).fetchone()
            if getattr(self, "_fts_enabled", False) and row:
                ref_id = f"procedural:{row['id']}"
                conn.execute("DELETE FROM memory_fts WHERE ref_id = ?", (ref_id,))
                conn.execute(
                    "INSERT INTO memory_fts (layer, ref_id, title, body) VALUES (?, ?, ?, ?)",
                    ("procedural", ref_id, rule_key.strip(), rule_text.strip()),
                )
        return dict(row) if row else {"rule_key": rule_key, "rule_text": rule_text}

    def list_procedural_rules(self, limit: int = 30) -> list[dict[str, Any]]:
        """按置信度与更新时间列出所有程序记忆规则。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM procedural_rules ORDER BY confidence DESC, updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def search_memories_hybrid(self, query: str, limit: int = 8) -> list[dict[str, Any]]:
        """跨三层记忆（Semantic/Episodic/Procedural）执行 SQLite FTS5 BM25 + 关键词混合召回。

        Args:
            query: 用户当前提问文本或关键词。
            limit: 最多召回的相关记忆条数。

        Returns:
            按相关度排序的记忆命中列表（每项含 `layer`、`title`、`body`、`score`）。
        """
        clean_q = (query or "").strip()
        hits: list[dict[str, Any]] = []
        seen_refs: set[str] = set()

        # 1. 优先使用 SQLite FTS5 BM25 检索英文/数字/分词词元
        if clean_q and getattr(self, "_fts_enabled", False):
            tokens = [tok for tok in "".join(ch if ch.isalnum() else " " for ch in clean_q).split() if len(tok) >= 2]
            if tokens:
                fts_expr = " OR ".join(f'"{t}"' for t in tokens[:8])
                try:
                    with self._connect() as conn:
                        rows = conn.execute(
                            """
                            SELECT layer, ref_id, title, body, bm25(memory_fts) AS rank_score
                            FROM memory_fts
                            WHERE memory_fts MATCH ?
                            ORDER BY rank_score ASC
                            LIMIT ?
                            """,
                            (fts_expr, limit),
                        ).fetchall()
                    for r in rows:
                        seen_refs.add(r["ref_id"])
                        hits.append(
                            {
                                "layer": r["layer"],
                                "ref_id": r["ref_id"],
                                "title": r["title"],
                                "body": r["body"],
                                "score": round(abs(float(r["rank_score"])), 3),
                            }
                        )
                except sqlite3.OperationalError:
                    pass

        # 2. 中文子串/关键词打分补充（弥补默认 FTS5 unicode61 对中文不切词的短板）
        q_lower = clean_q.lower()
        q_bigrams = {q_lower[i : i + 2] for i in range(max(0, len(q_lower) - 1)) if q_lower[i : i + 2].strip()}

        def _overlap_score(text: str) -> float:
            """计算查询词与记忆文本的字符二元组重合得分。"""
            if not q_bigrams:
                return 0.1
            tl = text.lower()
            matched = sum(1 for bg in q_bigrams if bg in tl)
            return matched / max(1, len(q_bigrams))

        candidates: list[dict[str, Any]] = []
        for m in self.list_user_memories():
            ref = f"semantic:{m['id']}"
            if ref in seen_refs:
                continue
            body = f"[{m['category']}] {m['mem_key']}: {m['mem_value']}"
            candidates.append({"layer": "semantic", "ref_id": ref, "title": m["mem_key"], "body": body, "score": _overlap_score(body) + 0.15})
        for e in self.list_episodic_memories(limit=30):
            ref = f"episodic:{e['id']}"
            if ref in seen_refs:
                continue
            body = f"[{e['outcome_tag']}] {e['title']} - {e['lesson']}"
            candidates.append({"layer": "episodic", "ref_id": ref, "title": e["title"], "body": body, "score": _overlap_score(body)})
        for p in self.list_procedural_rules(limit=20):
            ref = f"procedural:{p['id']}"
            if ref in seen_refs:
                continue
            body = f"{p['rule_key']}: {p['rule_text']}"
            candidates.append({"layer": "procedural", "ref_id": ref, "title": p["rule_key"], "body": body, "score": _overlap_score(body) + 0.1})

        candidates.sort(key=lambda x: x["score"], reverse=True)
        for item in candidates:
            if len(hits) >= limit:
                break
            if item["score"] > 0.05 or len(hits) < 3:
                item["score"] = round(float(item["score"]), 3)
                hits.append(item)
        return hits[:limit]

    def list_interrupted_tasks(self) -> list[dict[str, Any]]:
        """查找服务异常退出或重启前仍停留在 `running` / `pending` 的未完结异步任务（供崩溃自愈）。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT task_id FROM research_tasks WHERE status IN ('running', 'pending') ORDER BY created_at ASC"
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            t = self.get_task(r["task_id"])
            if t:
                out.append(t)
        return out

    # ---------- Harness 黑匣子轨迹录屏与统计持久化 ----------

    def save_harness_run(self, run_record: dict[str, Any]) -> None:
        """保存一次完整的 Agent Harness 运行黑匣子轨迹（Trajectory Tape）至 SQLite。

        Args:
            run_record: 包含 `run_id`、状态、预算/费用、死循环/校验计数及完整 `tape` 的字典。
        """
        sql = """
        INSERT OR REPLACE INTO harness_runs (
            run_id, session_id, user_message, model, status,
            steps_used, tool_calls_count, doom_loop_triggers,
            permission_blocks, verifier_retries, grounded_ok,
            prompt_tokens, completion_tokens, cache_hit_tokens,
            estimated_cost_usd, elapsed_ms, tape_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        with self._connect() as conn:
            conn.execute(
                sql,
                (
                    run_record["run_id"],
                    run_record.get("session_id", ""),
                    run_record.get("user_message", "")[:500],
                    run_record.get("model", ""),
                    run_record.get("status", "ok"),
                    int(run_record.get("steps_used", 0)),
                    int(run_record.get("tool_calls_count", 0)),
                    int(run_record.get("doom_loop_triggers", 0)),
                    int(run_record.get("permission_blocks", 0)),
                    int(run_record.get("verifier_retries", 0)),
                    1 if run_record.get("grounded_ok", True) else 0,
                    int(run_record.get("prompt_tokens", 0)),
                    int(run_record.get("completion_tokens", 0)),
                    int(run_record.get("cache_hit_tokens", 0)),
                    float(run_record.get("estimated_cost_usd", 0.0)),
                    int(run_record.get("elapsed_ms", 0)),
                    json.dumps(run_record.get("tape") or {}, ensure_ascii=False),
                    int(run_record.get("created_at") or int(time.time())),
                ),
            )

    def get_harness_run(self, run_id: str) -> dict[str, Any] | None:
        """按 `run_id` 读取单条完整的 Harness 黑匣子录屏记录（含反序列化 `tape`）。"""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM harness_runs WHERE run_id = ?", (run_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["grounded_ok"] = bool(d["grounded_ok"])
        d["tape"] = json.loads(d.pop("tape_json") or "{}")
        return d

    def list_harness_runs(self, limit: int = 30) -> list[dict[str, Any]]:
        """按时间倒序列出最近的 Harness 黑匣子运行摘要（不含大体积 `tape_json`）。"""
        sql = """
        SELECT run_id, session_id, user_message, model, status,
               steps_used, tool_calls_count, doom_loop_triggers,
               permission_blocks, verifier_retries, grounded_ok,
               prompt_tokens, completion_tokens, cache_hit_tokens,
               estimated_cost_usd, elapsed_ms, created_at
        FROM harness_runs
        ORDER BY created_at DESC, rowid DESC
        LIMIT ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (limit,)).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["grounded_ok"] = bool(d["grounded_ok"])
            out.append(d)
        return out

    def get_harness_stats(self) -> dict[str, Any]:
        """汇总全部历史 Harness 运行的总体费用、缓存命中率、零幻觉通过率与拦截统计。"""
        sql = """
        SELECT
            COUNT(*) AS total_runs,
            COALESCE(SUM(estimated_cost_usd), 0.0) AS total_cost_usd,
            COALESCE(SUM(prompt_tokens), 0) AS total_prompt_tokens,
            COALESCE(SUM(cache_hit_tokens), 0) AS total_cache_hit_tokens,
            COALESCE(SUM(doom_loop_triggers), 0) AS total_doom_loops,
            COALESCE(SUM(permission_blocks), 0) AS total_permission_blocks,
            COALESCE(SUM(verifier_retries), 0) AS total_verifier_retries,
            COALESCE(SUM(grounded_ok), 0) AS grounded_ok_runs,
            COALESCE(AVG(elapsed_ms), 0) AS avg_elapsed_ms
        FROM harness_runs
        """
        with self._connect() as conn:
            row = conn.execute(sql).fetchone()
        if not row:
            return {"total_runs": 0}
        total_runs = int(row["total_runs"])
        total_pt = int(row["total_prompt_tokens"])
        total_hit = int(row["total_cache_hit_tokens"])
        return {
            "total_runs": total_runs,
            "total_cost_usd": round(float(row["total_cost_usd"]), 5),
            "avg_cache_hit_rate": round(total_hit / total_pt, 4) if total_pt > 0 else 0.0,
            "grounded_pass_rate": round(int(row["grounded_ok_runs"]) / total_runs, 4) if total_runs > 0 else 1.0,
            "total_doom_loops": int(row["total_doom_loops"]),
            "total_permission_blocks": int(row["total_permission_blocks"]),
            "total_verifier_retries": int(row["total_verifier_retries"]),
            "avg_elapsed_ms": int(row["avg_elapsed_ms"]),
        }

    def list_latest_reports_per_trader(self, limit: int = 100) -> list[dict[str, Any]]:
        """按地址去重返回每位已分析交易员的最新一份完整体检报告，供对话查库工具高速检索。

        Args:
            limit: 返回交易员数量上限。

        Returns:
            包含 `id`、`address`、`tag`、`copyability_score`、`llm_verdict` 与反序列化 `report` 的列表。
        """
        sql = """
        SELECT r.*
        FROM trader_reports r
        INNER JOIN (
            SELECT address, MAX(id) AS max_id
            FROM trader_reports
            GROUP BY address
        ) latest ON r.id = latest.max_id
        ORDER BY r.copyability_score DESC, r.id DESC
        LIMIT ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (limit,)).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            out.append(
                {
                    "id": int(r["id"]),
                    "address": r["address"],
                    "tag": r["tag"],
                    "copyability_score": float(r["copyability_score"]),
                    "llm_verdict": r["llm_verdict"],
                    "created_at": int(r["created_at"]),
                    "report": json.loads(r["report_json"]),
                }
            )
        return out

    # ---------- 真实跟单（Live Copy-Trading）持久化 ----------

    @staticmethod
    def _row_to_live_subscription(row: sqlite3.Row) -> dict[str, Any]:
        """将 `live_copy_subscriptions` 表行转换为结构化字典并计算剩余可用额度。"""
        budget = float(row["max_usage_budget_usd"])
        spent = float(row["spent_usd"])
        remaining = round(max(0.0, budget - spent), 2)
        util_pct = round(min(1.0, spent / budget), 4) if budget > 0 else 0.0
        return {
            "live_sub_id": row["live_sub_id"],
            "address": row["address"],
            "display_name": row["display_name"],
            "source_paper_sub_id": row["source_paper_sub_id"] or "",
            "paper_allocation_usd": float(row["paper_allocation_usd"]),
            "scale_ratio": float(row["scale_ratio"]),
            "execution_mode": row["execution_mode"],
            "status": row["status"],
            "max_usage_budget_usd": budget,
            "spent_usd": spent,
            "remaining_budget_usd": remaining,
            "budget_utilization_pct": util_pct,
            "daily_spend_cap_usd": float(row["daily_spend_cap_usd"]),
            "max_order_usd": float(row["max_order_usd"]),
            "max_position_pct": float(row["max_position_pct"]),
            "max_delay_seconds": int(row["max_delay_seconds"]),
            "max_slippage_cents": float(row["max_slippage_cents"]),
            "stop_loss_pct": float(row["stop_loss_pct"]),
            "max_drawdown_stop_pct": float(row["max_drawdown_stop_pct"]),
            "avoid_categories": json.loads(row["avoid_categories_json"] or "[]"),
            "auto_apply_ai": bool(row["auto_apply_ai"]),
            "review_interval_hours": float(row["review_interval_hours"]),
            "baseline_metrics": json.loads(row["baseline_metrics_json"] or "{}"),
            "equity_usd": float(row["equity_usd"]),
            "realized_pnl_usd": float(row["realized_pnl_usd"]),
            "peak_equity_usd": float(row["peak_equity_usd"]),
            "max_drawdown_pct": float(row["max_drawdown_pct"]),
            "sync_step_count": int(row["sync_step_count"]),
            "last_synced_ts": int(row["last_synced_ts"]),
            "last_review_at": int(row["last_review_at"]),
            "next_review_at": int(row["next_review_at"]),
            "stop_reason": row["stop_reason"] or "",
            "created_at": int(row["created_at"]),
            "updated_at": int(row["updated_at"]),
        }

    def create_live_subscription(self, sub: dict[str, Any]) -> dict[str, Any]:
        """创建一条真实跟单订阅配置并初始化最大金额额度与实盘净值基线。

        Args:
            sub: 包含 `live_sub_id`、交易员地址、最大使用金额额度、同比例参数与执行模式的字典。

        Returns:
            持久化后的真实跟单订阅字典。
        """
        now = int(time.time())
        interval_sec = max(60, int(float(sub.get("review_interval_hours", 4.0)) * 3600))
        budget = float(sub["max_usage_budget_usd"])
        sql = """
        INSERT INTO live_copy_subscriptions (
            live_sub_id, address, display_name, source_paper_sub_id, paper_allocation_usd,
            scale_ratio, execution_mode, status,
            max_usage_budget_usd, spent_usd, daily_spend_cap_usd, max_order_usd,
            max_position_pct, max_delay_seconds, max_slippage_cents,
            stop_loss_pct, max_drawdown_stop_pct, avoid_categories_json,
            auto_apply_ai, review_interval_hours, baseline_metrics_json,
            equity_usd, realized_pnl_usd, peak_equity_usd, max_drawdown_pct,
            sync_step_count, last_synced_ts, last_review_at, next_review_at, stop_reason,
            created_at, updated_at
        ) VALUES (
            ?, ?, ?, ?, ?,
            ?, ?, ?,
            ?, 0.0, ?, ?,
            ?, ?, ?,
            ?, ?, ?,
            ?, ?, ?,
            ?, 0.0, ?, 0.0,
            0, ?, 0, ?, '',
            ?, ?
        )
        """
        with self._connect() as conn:
            conn.execute(
                sql,
                (
                    sub["live_sub_id"],
                    sub["address"].lower(),
                    sub["display_name"],
                    str(sub.get("source_paper_sub_id") or ""),
                    float(sub.get("paper_allocation_usd", 0.0)),
                    float(sub.get("scale_ratio", 1.0)),
                    str(sub.get("execution_mode") or "dry_run"),
                    str(sub.get("status") or "active"),
                    budget,
                    float(sub["daily_spend_cap_usd"]),
                    float(sub["max_order_usd"]),
                    float(sub["max_position_pct"]),
                    int(sub["max_delay_seconds"]),
                    float(sub["max_slippage_cents"]),
                    float(sub["stop_loss_pct"]),
                    float(sub["max_drawdown_stop_pct"]),
                    json.dumps(sub.get("avoid_categories") or [], ensure_ascii=False),
                    1 if sub.get("auto_apply_ai", True) else 0,
                    float(sub.get("review_interval_hours", 4.0)),
                    json.dumps(sub.get("baseline_metrics") or {}, ensure_ascii=False),
                    budget,
                    budget,
                    int(sub.get("last_synced_ts", now)),
                    int(sub.get("next_review_at", now + interval_sec)),
                    now,
                    now,
                ),
            )
        return self.get_live_subscription(sub["live_sub_id"]) or sub

    def get_live_subscription(self, live_sub_id: str) -> dict[str, Any] | None:
        """按 `live_sub_id` 查询单条真实跟单订阅详情。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM live_copy_subscriptions WHERE live_sub_id = ?", (live_sub_id,)
            ).fetchone()
        return self._row_to_live_subscription(row) if row else None

    def list_live_subscriptions(self, status: str | None = None) -> list[dict[str, Any]]:
        """列出全部真实跟单订阅记录，并附带订单数、复盘数与近 24h 已用额度。

        Args:
            status: 可选状态过滤（`active/paused/stopped`）。

        Returns:
            按创建时间倒序排列的真实跟单订阅字典列表。
        """
        day_ago = int(time.time()) - 86400
        if status:
            sql = """
            SELECT s.*,
                   (SELECT COUNT(*) FROM live_copy_orders o WHERE o.live_sub_id = s.live_sub_id) AS orders_count,
                   (SELECT COUNT(*) FROM live_copy_reviews r WHERE r.live_sub_id = s.live_sub_id) AS reviews_count,
                   (SELECT COALESCE(SUM(o.notional_usd), 0.0) FROM live_copy_orders o
                    WHERE o.live_sub_id = s.live_sub_id
                      AND o.status IN ('LIVE_FILLED', 'DRY_RUN_FILLED', 'STOPPED_OUT')
                      AND o.created_at >= ?) AS daily_spent_usd
            FROM live_copy_subscriptions s
            WHERE s.status = ?
            ORDER BY s.created_at DESC
            """
            params: tuple[Any, ...] = (day_ago, status)
        else:
            sql = """
            SELECT s.*,
                   (SELECT COUNT(*) FROM live_copy_orders o WHERE o.live_sub_id = s.live_sub_id) AS orders_count,
                   (SELECT COUNT(*) FROM live_copy_reviews r WHERE r.live_sub_id = s.live_sub_id) AS reviews_count,
                   (SELECT COALESCE(SUM(o.notional_usd), 0.0) FROM live_copy_orders o
                    WHERE o.live_sub_id = s.live_sub_id
                      AND o.status IN ('LIVE_FILLED', 'DRY_RUN_FILLED', 'STOPPED_OUT')
                      AND o.created_at >= ?) AS daily_spent_usd
            FROM live_copy_subscriptions s
            ORDER BY s.created_at DESC
            """
            params = (day_ago,)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        results: list[dict[str, Any]] = []
        for r in rows:
            item = self._row_to_live_subscription(r)
            item["orders_count"] = int(r["orders_count"])
            item["reviews_count"] = int(r["reviews_count"])
            item["daily_spent_usd"] = round(float(r["daily_spent_usd"] or 0.0), 2)
            results.append(item)
        return results

    def list_due_live_subscriptions(self, now_ts: int | None = None) -> list[dict[str, Any]]:
        """查询已到 4 小时 AI 复盘时间的活跃（`active`）真实跟单订阅列表。"""
        ts = now_ts if now_ts is not None else int(time.time())
        sql = """
        SELECT * FROM live_copy_subscriptions
        WHERE status = 'active' AND next_review_at <= ?
        ORDER BY next_review_at ASC
        """
        with self._connect() as conn:
            rows = conn.execute(sql, (ts,)).fetchall()
        return [self._row_to_live_subscription(r) for r in rows]

    def update_live_subscription(self, live_sub_id: str, fields: dict[str, Any]) -> dict[str, Any] | None:
        """增量更新真实跟单参数、额度消耗、执行模式、状态或下次复盘时间。"""
        if not fields:
            return self.get_live_subscription(live_sub_id)
        sets: list[str] = ["updated_at = ?"]
        params: list[Any] = [int(time.time())]
        direct_cols = {
            "display_name", "execution_mode", "status", "max_usage_budget_usd",
            "spent_usd", "daily_spend_cap_usd", "max_order_usd", "max_position_pct",
            "max_delay_seconds", "max_slippage_cents", "stop_loss_pct",
            "max_drawdown_stop_pct", "review_interval_hours", "equity_usd",
            "realized_pnl_usd", "peak_equity_usd", "max_drawdown_pct",
            "sync_step_count", "last_synced_ts", "last_review_at", "next_review_at",
            "stop_reason", "scale_ratio",
        }
        for key, val in fields.items():
            if key == "avoid_categories":
                sets.append("avoid_categories_json = ?")
                params.append(json.dumps(val or [], ensure_ascii=False))
            elif key == "auto_apply_ai":
                sets.append("auto_apply_ai = ?")
                params.append(1 if val else 0)
            elif key in direct_cols:
                sets.append(f"{key} = ?")
                params.append(val)
        params.append(live_sub_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE live_copy_subscriptions SET {', '.join(sets)} WHERE live_sub_id = ?", params)
        return self.get_live_subscription(live_sub_id)

    def sum_live_orders_spent_since(self, live_sub_id: str, since_ts: int) -> float:
        """统计指定真实跟单自 `since_ts` 以来已实际占用额度的成交总金额（用于日限额硬校验）。"""
        sql = """
        SELECT COALESCE(SUM(notional_usd), 0.0) AS total_spent
        FROM live_copy_orders
        WHERE live_sub_id = ?
          AND status IN ('LIVE_FILLED', 'DRY_RUN_FILLED', 'STOPPED_OUT')
          AND created_at >= ?
        """
        with self._connect() as conn:
            row = conn.execute(sql, (live_sub_id, since_ts)).fetchone()
        return round(float(row["total_spent"] or 0.0), 2) if row else 0.0

    def insert_live_order(self, order: dict[str, Any]) -> bool:
        """幂等写入一条真实跟单执行或风控拦截记录（按 `live_sub_id + source_trade_id` 去重）。"""
        sql = """
        INSERT OR IGNORE INTO live_copy_orders (
            live_sub_id, source_trade_id, condition_id, asset_id, market_title,
            category, outcome, side, trader_price, limit_price, slippage_cents,
            shares, notional_usd, execution_mode, exchange_order_id, status,
            skip_reason, pnl_usd, trade_ts, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        with self._connect() as conn:
            cur = conn.execute(
                sql,
                (
                    order["live_sub_id"],
                    order["source_trade_id"],
                    order["condition_id"],
                    str(order.get("asset_id") or ""),
                    order["market_title"],
                    order["category"],
                    order["outcome"],
                    order["side"],
                    float(order["trader_price"]),
                    float(order["limit_price"]),
                    float(order["slippage_cents"]),
                    float(order["shares"]),
                    float(order["notional_usd"]),
                    str(order.get("execution_mode") or "dry_run"),
                    str(order.get("exchange_order_id") or ""),
                    order["status"],
                    str(order.get("skip_reason") or ""),
                    float(order.get("pnl_usd", 0.0)),
                    int(order["trade_ts"]),
                    int(time.time()),
                ),
            )
            return cur.rowcount > 0

    def list_live_orders(self, live_sub_id: str, limit: int = 100) -> list[dict[str, Any]]:
        """按时间倒序查询某条真实跟单的订单与拦截记录。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM live_copy_orders WHERE live_sub_id = ? ORDER BY trade_ts DESC, id DESC LIMIT ?",
                (live_sub_id, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def insert_live_review(self, review: dict[str, Any]) -> int:
        """持久化一条真实跟单的 4 小时 AI 复盘决策记录并返回自增 ID。"""
        sql = """
        INSERT INTO live_copy_reviews (
            live_sub_id, trigger_type, action, summary, drift_signals_json,
            before_params_json, recommended_params_json, after_params_json,
            applied, model, token_usage_json, metrics_snapshot_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        with self._connect() as conn:
            cur = conn.execute(
                sql,
                (
                    review["live_sub_id"],
                    review.get("trigger_type", "manual"),
                    review["action"],
                    review["summary"],
                    json.dumps(review.get("drift_signals") or [], ensure_ascii=False),
                    json.dumps(review.get("before_params") or {}, ensure_ascii=False),
                    json.dumps(review.get("recommended_params") or {}, ensure_ascii=False),
                    json.dumps(review.get("after_params") or {}, ensure_ascii=False),
                    1 if review.get("applied") else 0,
                    str(review.get("model") or ""),
                    json.dumps(review.get("token_usage") or {}, ensure_ascii=False),
                    json.dumps(review.get("metrics_snapshot") or {}, ensure_ascii=False),
                    int(time.time()),
                ),
            )
            return int(cur.lastrowid or 0)

    def list_live_reviews(self, live_sub_id: str, limit: int = 30) -> list[dict[str, Any]]:
        """按时间倒序查询某条真实跟单的 4 小时 AI 复盘历史。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM live_copy_reviews WHERE live_sub_id = ? ORDER BY created_at DESC, id DESC LIMIT ?",
                (live_sub_id, limit),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            out.append(
                {
                    "id": int(r["id"]),
                    "live_sub_id": r["live_sub_id"],
                    "trigger_type": r["trigger_type"],
                    "action": r["action"],
                    "summary": r["summary"],
                    "drift_signals": json.loads(r["drift_signals_json"] or "[]"),
                    "before_params": json.loads(r["before_params_json"] or "{}"),
                    "recommended_params": json.loads(r["recommended_params_json"] or "{}"),
                    "after_params": json.loads(r["after_params_json"] or "{}"),
                    "applied": bool(r["applied"]),
                    "model": r["model"],
                    "token_usage": json.loads(r["token_usage_json"] or "{}"),
                    "metrics_snapshot": json.loads(r["metrics_snapshot_json"] or "{}"),
                    "created_at": int(r["created_at"]),
                }
            )
        return out

    def mark_live_review_applied(self, review_id: int, after_params: dict[str, Any]) -> None:
        """将某条待人工审批的真实跟单 AI 复盘建议标记为已采纳生效。"""
        with self._connect() as conn:
            conn.execute(
                "UPDATE live_copy_reviews SET applied = 1, after_params_json = ? WHERE id = ?",
                (json.dumps(after_params, ensure_ascii=False), review_id),
            )
