"""Polymarket public API client (Data API, Gamma API, CLOB API) using Python stdlib."""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from polymarket_agent.models import Position, Trade
from polymarket_agent.storage.sqlite_store import SQLiteStore


class PolymarketAPIError(RuntimeError):
    """Polymarket 公开 HTTP 接口在重试后仍调用失败时抛出的异常。"""


class PolymarketClient:
    """Polymarket 公开只读接口客户端（封装 Data API、Gamma API 与 CLOB API）。"""

    DATA_API_BASE = "https://data-api.polymarket.com"
    GAMMA_API_BASE = "https://gamma-api.polymarket.com"
    CLOB_API_BASE = "https://clob.polymarket.com"

    def __init__(
        self,
        *,
        timeout: float = 20.0,
        min_request_interval: float = 0.15,
        max_retries: int = 3,
        store: SQLiteStore | None = None,
    ) -> None:
        """初始化 Polymarket HTTP 客户端。

        Args:
            timeout: 单次 HTTP 请求超时时间（秒）。
            min_request_interval: 两次请求间的最小间隔（秒），用于基础限流防触发 429。
            max_retries: 遇到 429/5xx 或网络抖动时的最大重试次数。
            store: 可选的 `SQLiteStore`，传入后会自动读写市场和成交流水缓存。
        """
        self.timeout = timeout
        self.min_request_interval = min_request_interval
        self.max_retries = max_retries
        self.store = store
        self._last_request_ts = 0.0

    def _throttle(self) -> None:
        """按最小请求间隔进行简单节流，避免高频请求触发接口限流。"""
        elapsed = time.monotonic() - self._last_request_ts
        if elapsed < self.min_request_interval:
            time.sleep(self.min_request_interval - elapsed)
        self._last_request_ts = time.monotonic()

    def _get_json(self, base_url: str, path: str, params: dict[str, Any] | None = None) -> Any:
        """发送带重试与指数退避机制的 GET 请求并解析 JSON 响应。

        Args:
            base_url: API 服务根域名。
            path: 接口路径（如 `/trades`）。
            params: 查询参数字典，值为 `None` 的键会被自动剔除。

        Returns:
            解析后的 JSON 对象（通常为 `list` 或 `dict`）。

        Raises:
            PolymarketAPIError: 多次重试后仍请求失败或响应非合法 JSON 时抛出。
        """
        query = ""
        if params:
            clean_params = {k: v for k, v in params.items() if v is not None}
            query = "?" + urllib.parse.urlencode(clean_params, doseq=True)
        url = f"{base_url}{path}{query}"

        last_exc: Exception | None = None
        for attempt in range(self.max_retries):
            self._throttle()
            req = urllib.request.Request(
                url,
                headers={
                    "Accept": "application/json",
                    "User-Agent": "polymarket-trader-agent/0.1",
                },
                method="GET",
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    body = resp.read().decode("utf-8")
                    return json.loads(body)
            except urllib.error.HTTPError as exc:
                last_exc = exc
                # Retry on 429 / 5xx with exponential backoff
                if exc.code in (429, 500, 502, 503, 504) and attempt < self.max_retries - 1:
                    time.sleep(0.8 * (2**attempt))
                    continue
                raise PolymarketAPIError(f"HTTP {exc.code} calling {url}: {exc.reason}") from exc
            except (
                urllib.error.URLError,
                http.client.HTTPException,
                OSError,
                TimeoutError,
                json.JSONDecodeError,
            ) as exc:
                last_exc = exc
                if attempt < self.max_retries - 1:
                    time.sleep(0.8 * (2**attempt))
                    continue
                raise PolymarketAPIError(f"Request failed for {url}: {exc}") from exc

        raise PolymarketAPIError(f"Failed calling {url}: {last_exc}")

    _SYBIL_AUTO_USERNAME_RE = re.compile(r"^0x[a-fA-F0-9]{40}-\d{10,}$")

    @classmethod
    def _is_suspected_sybil_farm(cls, username: str, pnl: float, vol: float) -> bool:
        """识别 Polymarket 排行榜中常见的 5 分钟二元刷子矩阵号（自动生成地址-时间戳名且 pnl/vol 异常偏高）。"""
        if pnl <= 0 or vol < 1000.0:
            return True
        if cls._SYBIL_AUTO_USERNAME_RE.match(username.strip()) and vol > 0 and (pnl / vol) > 1.5:
            return True
        return False

    def fetch_leaderboard(
        self,
        *,
        limit: int = 20,
        time_period: str = "MONTH",
        category: str = "OVERALL",
        order_by: str = "PNL",
        filter_sybil: bool = True,
    ) -> list[dict[str, Any]]:
        """从 Polymarket Data API v2 拉取排行榜前 N 名候选交易员，并默认前置剔除刷子矩阵与无效低量号。

        Args:
            limit: 拉取候选交易员数量上限（建议 5~50）。
            time_period: 统计周期（如 `DAY`、`WEEK`、`MONTH`、`ALL`）。
            category: 排行榜赛道分类（如 `OVERALL`、`POLITICS`、`ECONOMICS`、`TECH`、`CRYPTO`、`SPORTS`、`ESPORTS`）。
            order_by: 排序指标（`PNL` 或 `VOL`）。
            filter_sybil: 是否开启排行榜前置清洗（剔除 `pnl<=0`、成交量过低及 5m Split/Redeem 刷子矩阵号）。

        Returns:
            标准化后的高质量候选交易员信息字典列表（含 `address`、`username`、`leaderboard_pnl`、`leaderboard_vol`、`rank`）。
        """
        fetch_lim = 50 if filter_sybil else max(1, min(limit, 50))
        payload = self._get_json(
            self.DATA_API_BASE,
            "/v2/leaderboard",
            {
                "limit": fetch_lim,
                "time_period": time_period.upper(),
                "category": category.upper(),
                "order_by": order_by.upper(),
            },
        )
        items = payload.get("data", []) if isinstance(payload, dict) else payload if isinstance(payload, list) else []
        candidates: list[dict[str, Any]] = []
        seen: set[str] = set()
        for idx, item in enumerate(items, start=1):
            if not isinstance(item, dict):
                continue
            addr = str(
                item.get("user_id")
                or item.get("proxy_wallet")
                or item.get("proxyWallet")
                or item.get("wallet")
                or item.get("user")
                or item.get("address")
                or ""
            ).strip().lower()
            if not addr or not addr.startswith("0x") or addr in seen:
                continue
            username = str(item.get("user_name") or item.get("userName") or item.get("name") or addr[:10])
            pnl_val = self._safe_float(item.get("pnl"))
            vol_val = self._safe_float(item.get("volume") or item.get("vol"))
            if filter_sybil and self._is_suspected_sybil_farm(username, pnl_val, vol_val):
                continue
            seen.add(addr)
            candidates.append(
                {
                    "rank": int(self._safe_float(item.get("rank")) or idx),
                    "address": addr,
                    "username": username,
                    "leaderboard_pnl": pnl_val,
                    "leaderboard_vol": vol_val,
                }
            )
            if len(candidates) >= limit:
                break
        return candidates

    def fetch_trades(self, address: str, max_trades: int = 1000) -> list[Trade]:
        """基于 Polymarket Data API v2 游标分页拉取指定钱包的历史成交流水，并可选写入缓存。

        Args:
            address: Polymarket 代理钱包地址。
            max_trades: 最多拉取的成交笔数上限。

        Returns:
            按时间戳升序排列的 `Trade` 列表。
        """
        wallet = address.lower()
        trades: list[Trade] = []
        page_size = min(200, max_trades)
        cursor: str | None = None
        pages = 0

        while len(trades) < max_trades and pages < 10:
            params: dict[str, Any] = {"user": wallet, "limit": page_size}
            if cursor:
                params["cursor"] = cursor
            payload = self._get_json(self.DATA_API_BASE, "/v2/trades", params)
            items = payload.get("data", []) if isinstance(payload, dict) else payload if isinstance(payload, list) else []
            if not items:
                break

            for item in items:
                trade = self._parse_trade(wallet, item)
                if trade is not None:
                    trades.append(trade)
                if len(trades) >= max_trades:
                    break

            pages += 1
            pagination = payload.get("pagination") if isinstance(payload, dict) else None
            if isinstance(pagination, dict) and pagination.get("has_more") and pagination.get("next_cursor"):
                cursor = str(pagination["next_cursor"])
            else:
                break

        trades.sort(key=lambda t: t.timestamp)
        if self.store and trades:
            self.store.upsert_trades(trades)
        return trades

    def fetch_positions(self, address: str, limit: int = 200) -> list[Position]:
        """从 Data API v2 拉取指定钱包当前的未平仓/待赎回头寸列表。

        Args:
            address: 钱包地址。
            limit: 单页拉取条数上限。

        Returns:
            未平仓 `Position` 列表。
        """
        wallet = address.lower()
        payload = self._get_json(
            self.DATA_API_BASE,
            "/v2/positions",
            {"user": wallet, "limit": min(limit, 200)},
        )
        items = payload.get("data", []) if isinstance(payload, dict) else payload if isinstance(payload, list) else []
        return [self._parse_position(item, closed=False) for item in items if isinstance(item, dict)]

    def fetch_closed_positions(self, address: str, limit: int = 200) -> list[Position]:
        """从 Data API v2 拉取已平仓或已结算的历史仓位，用于准确获取结算后已实现盈亏。

        Args:
            address: 钱包地址。
            limit: 拉取条数上限。

        Returns:
            已结算 `Position` 列表；若接口暂不可用则降级返回空列表。
        """
        wallet = address.lower()
        positions: list[Position] = []
        cursor: str | None = None
        pages = 0
        page_size = min(limit, 200)
        try:
            while len(positions) < limit and pages < 5:
                params: dict[str, Any] = {"user": wallet, "status": "closed", "limit": page_size}
                if cursor:
                    params["cursor"] = cursor
                payload = self._get_json(self.DATA_API_BASE, "/v2/positions", params)
                items = payload.get("data", []) if isinstance(payload, dict) else payload if isinstance(payload, list) else []
                if not items:
                    break
                for item in items:
                    if isinstance(item, dict):
                        positions.append(self._parse_position(item, closed=True))
                    if len(positions) >= limit:
                        break
                pages += 1
                pagination = payload.get("pagination") if isinstance(payload, dict) else None
                if isinstance(pagination, dict) and pagination.get("has_more") and pagination.get("next_cursor"):
                    cursor = str(pagination["next_cursor"])
                else:
                    break
        except PolymarketAPIError:
            return positions
        return positions

    def enrich_markets(self, trades: list[Trade]) -> dict[str, dict[str, Any]]:
        """批量查询 Gamma API（优先命中 SQLite 缓存），为成交记录补全板块分类和市场流动性。

        Args:
            trades: 待补全元数据的 `Trade` 列表（会被原地更新标题、分类与流动性字段）。

        Returns:
            以 `condition_id` 为键的市场元数据映射字典。
        """
        condition_ids = sorted({t.condition_id for t in trades if t.condition_id})
        market_map: dict[str, dict[str, Any]] = {}
        missing_ids: list[str] = []

        for cid in condition_ids:
            cached = self.store.get_market(cid) if self.store else None
            if cached is not None:
                market_map[cid] = cached
            else:
                missing_ids.append(cid)

        # Query Gamma API in small batches
        batch_size = 20
        for i in range(0, len(missing_ids), batch_size):
            batch = missing_ids[i : i + batch_size]
            try:
                payload = self._get_json(
                    self.GAMMA_API_BASE,
                    "/markets",
                    {"condition_ids": batch},
                )
            except PolymarketAPIError:
                continue

            if not isinstance(payload, list):
                continue

            for m in payload:
                cid = str(m.get("conditionId") or m.get("condition_id") or "")
                if not cid:
                    continue
                title = str(m.get("question") or m.get("title") or cid)
                category = self._extract_category(m)
                liquidity = self._safe_float(m.get("liquidityNum") or m.get("liquidity"))
                volume = self._safe_float(m.get("volumeNum") or m.get("volume"))
                closed = bool(m.get("closed", False))
                info = {
                    "condition_id": cid,
                    "title": title,
                    "category": category,
                    "liquidity_usd": liquidity,
                    "volume_usd": volume,
                    "closed": closed,
                    "raw": m,
                }
                market_map[cid] = info
                if self.store:
                    self.store.upsert_market(
                        condition_id=cid,
                        title=title,
                        category=category,
                        liquidity_usd=liquidity,
                        volume_usd=volume,
                        closed=closed,
                        raw_data=m,
                    )

        for trade in trades:
            info = market_map.get(trade.condition_id)
            if not info:
                continue
            if not trade.market_title or trade.market_title == trade.condition_id:
                trade.market_title = info["title"]
            if trade.category in ("", "Unknown"):
                trade.category = info["category"]
            if trade.market_liquidity_usd <= 0:
                trade.market_liquidity_usd = float(info["liquidity_usd"])

        return market_map

    def fetch_market_resolutions(self, condition_ids: list[str]) -> dict[str, dict[str, Any]]:
        """批量查询 Gamma API 判定指定市场的最新结算状态及各方向最终赔付价（1.0 或 0.0）。

        Args:
            condition_ids: 待检查是否已结算的市场 `condition_id` 列表。

        Returns:
            以 `condition_id` 为键的字典，包含 `closed`、`resolved`、`outcome_payouts`（小写 outcome -> 1.0/0.0）。
        """
        unique_ids = sorted({str(c).strip() for c in condition_ids if str(c).strip()})
        resolutions: dict[str, dict[str, Any]] = {}
        if not unique_ids:
            return resolutions

        def _parse_json_list(val: Any) -> list[Any]:
            """兼容 Gamma API 返回 JSON 字符串或原生列表格式的 `outcomes`/`outcomePrices`。"""
            if isinstance(val, list):
                return val
            if isinstance(val, str):
                try:
                    parsed = json.loads(val)
                    return parsed if isinstance(parsed, list) else []
                except json.JSONDecodeError:
                    return []
            return []

        batch_size = 20
        for i in range(0, len(unique_ids), batch_size):
            batch = unique_ids[i : i + batch_size]
            try:
                # Gamma /markets 默认过滤已关闭市场，必须显式传 closed=true 才能查到已结算盘口与最终 outcomePrices
                payload = self._get_json(
                    self.GAMMA_API_BASE,
                    "/markets",
                    {"condition_ids": batch, "closed": "true"},
                )
            except PolymarketAPIError:
                continue
            if not isinstance(payload, list):
                continue

            for m in payload:
                cid = str(m.get("conditionId") or m.get("condition_id") or "").strip()
                if not cid:
                    continue
                closed = bool(m.get("closed", False))
                outcomes = [str(o).strip() for o in _parse_json_list(m.get("outcomes"))]
                prices = [self._safe_float(p) for p in _parse_json_list(m.get("outcomePrices"))]
                payouts: dict[str, float] = {}
                resolved = False
                if closed and outcomes and len(outcomes) == len(prices):
                    # 参考 polymarket-rust-copy-bot：已关闭市场出现唯一收敛至 1.0 的赢方即可确定性结算
                    winners = [idx for idx, p in enumerate(prices) if p >= 0.99]
                    if len(winners) == 1:
                        resolved = True
                        for idx, name in enumerate(outcomes):
                            payouts[name.lower()] = 1.0 if idx == winners[0] else 0.0
                resolutions[cid] = {
                    "closed": closed,
                    "resolved": resolved,
                    "outcome_payouts": payouts,
                }
        return resolutions

    def fetch_price_history(
        self, asset_id: str, start_ts: int, end_ts: int, fidelity_minutes: int = 1
    ) -> list[tuple[int, float]]:
        """从 Polymarket CLOB API 拉取指定代币的历史价格时间序列，用于延迟跟单回测。

        Args:
            asset_id: Outcome Token ID。
            start_ts: 起始 Unix 时间戳（秒）。
            end_ts: 结束 Unix 时间戳（秒）。
            fidelity_minutes: 采样粒度（分钟），默认 1 分钟。

        Returns:
            按时间升序排列的 `(timestamp, price)` 二元组列表。
        """
        if not asset_id or end_ts <= start_ts:
            return []
        try:
            payload = self._get_json(
                self.CLOB_API_BASE,
                "/prices-history",
                {
                    "market": asset_id,
                    "startTs": start_ts,
                    "endTs": end_ts,
                    "fidelity": fidelity_minutes,
                },
            )
        except PolymarketAPIError:
            return []

        history = payload.get("history", []) if isinstance(payload, dict) else []
        points: list[tuple[int, float]] = []
        for item in history:
            ts = int(self._safe_float(item.get("t")))
            price = self._safe_float(item.get("p"))
            if ts > 0 and 0.0 <= price <= 1.0:
                points.append((ts, price))
        points.sort(key=lambda x: x[0])
        return points

    @classmethod
    def _parse_trade(cls, wallet: str, item: dict[str, Any]) -> Trade | None:
        """将 Data API v2/v1 返回的单条原始成交字典清洗为强类型 `Trade` 对象。

        Args:
            wallet: 规范化后的小写钱包地址。
            item: 接口返回的单条成交 JSON 字典。

        Returns:
            合法成交返回 `Trade`；缺少时间戳或数量无效时返回 `None`。
        """
        price = cls._safe_float(item.get("price"))
        size = cls._safe_float(item.get("size"))
        usdc = cls._safe_float(item.get("usdc_size") or item.get("usdcSize"))
        if usdc <= 0 and price > 0 and size > 0:
            usdc = price * size
        if size <= 0 and usdc > 0 and price > 0:
            size = usdc / price

        raw_ts = item.get("timestamp") or item.get("matchTime") or 0
        ts = int(cls._safe_float(raw_ts))
        if ts > 10_000_000_000:  # milliseconds -> seconds
            ts //= 1000
        if ts <= 0 or size <= 0:
            return None

        condition_id = str(item.get("condition_id") or item.get("conditionId") or "")
        asset_id = str(item.get("token_id") or item.get("asset") or item.get("asset_id") or "")
        side = str(item.get("side") or "BUY").upper()
        outcome = str(item.get("outcome") or "Unknown")
        tx_hash = str(item.get("transaction_hash") or item.get("transactionHash") or item.get("txHash") or "")
        slug = str(item.get("event_slug") or item.get("slug") or "")
        title = str(item.get("title") or slug or condition_id)
        category = str(item.get("category") or "") or cls._infer_category_from_slug(slug, title)

        raw_id = item.get("id")
        if raw_id:
            trade_id = str(raw_id)
        else:
            fingerprint = f"{wallet}:{tx_hash}:{condition_id}:{asset_id}:{side}:{price}:{size}:{ts}"
            trade_id = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:24]

        return Trade(
            trade_id=trade_id,
            address=wallet,
            condition_id=condition_id,
            asset_id=asset_id,
            market_title=title,
            category=category,
            outcome=outcome,
            side=side,
            price=price,
            size=size,
            usdc_value=usdc,
            timestamp=ts,
            market_liquidity_usd=cls._safe_float(item.get("liquidity")),
            tx_hash=tx_hash,
        )

    @classmethod
    def _parse_position(cls, item: dict[str, Any], *, closed: bool) -> Position:
        """将 Data API v2/v1 返回的单条仓位字典转换为 `Position` 对象。

        Args:
            item: 原始仓位 JSON 字典。
            closed: 是否属于已结算/已平仓头寸。

        Returns:
            解析后的 `Position` 对象。
        """
        avg_price = cls._safe_float(item.get("avg_price") if "avg_price" in item else item.get("avgPrice"))
        cur_price = cls._safe_float(item.get("current_price") if "current_price" in item else item.get("curPrice"))
        size = cls._safe_float(item.get("current_size") if "current_size" in item else item.get("size"))
        initial_value = cls._safe_float(
            item.get("entry_cost_usdc")
            or item.get("total_cost_usdc")
            or item.get("initialValue")
            or item.get("totalBought")
        )
        current_value = cls._safe_float(
            item.get("current_value") if "current_value" in item else item.get("currentValue")
        )
        realized_pnl = cls._safe_float(
            item.get("realized_pnl") if "realized_pnl" in item else item.get("realizedPnl")
        )
        unrealized_pnl = cls._safe_float(
            item.get("unrealized_pnl") if "unrealized_pnl" in item else item.get("cashPnl")
        )
        if closed:
            unrealized_pnl = 0.0

        slug = str(item.get("event_slug") or item.get("slug") or "")
        title = str(item.get("title") or slug or "")
        category = str(item.get("category") or "") or cls._infer_category_from_slug(slug, title)

        return Position(
            condition_id=str(item.get("condition_id") or item.get("conditionId") or ""),
            asset_id=str(item.get("token_id") or item.get("asset") or ""),
            market_title=title,
            category=category,
            outcome=str(item.get("outcome") or "Unknown"),
            size=size,
            avg_price=avg_price,
            current_price=cur_price,
            initial_value=initial_value,
            current_value=current_value,
            realized_pnl=realized_pnl,
            unrealized_pnl=unrealized_pnl,
            closed=closed,
        )

    @staticmethod
    def _infer_category_from_slug(slug: str, title: str) -> str:
        """在 Gamma 未返回板块时，基于事件 slug 与标题关键词轻量推断预测市场板块。"""
        text = f"{slug} {title}".lower()
        if any(k in text for k in ("cs2-", "lol-", "dota", "valorant", "counter-strike", "league of legends", "esports")):
            return "Esports"
        if any(k in text for k in ("nba-", "nfl-", "nhl-", "mlb-", "atp-", "wta-", "ufc-", "soccer", "epl-", "ucl-", "premier-league", "la-liga", "serie-a", "saudi")):
            return "Sports"
        if any(k in text for k in ("btc", "bitcoin", "eth", "ethereum", "solana", "crypto", "token", "airdrop")):
            return "Crypto"
        if any(k in text for k in ("fed", "fomc", "cpi", "gdp", "inflation", "interest rate", "ecb", "boj", "treasury", "recession")):
            return "Macro"
        if any(k in text for k in ("openai", "anthropic", "deepseek", "openrouter", "gemini", "claude", "ai ", "llm", "arena")):
            return "Tech/AI"
        if any(k in text for k in ("trump", "biden", "senate", "house", "election", "president", "tariff", "congress", "minister")):
            return "Politics"
        if any(k in text for k in ("weather", "temperature", "rain", "snow", "degree")):
            return "Weather"
        if any(k in text for k in ("box office", "movie", "oscar", "grammy", "netflix", "album")):
            return "Culture"
        return "Unknown"

    @staticmethod
    def _extract_category(market: dict[str, Any]) -> str:
        """从 Gamma 市场对象中按优先级提取板块名称（category -> tags -> events）。

        Args:
            market: Gamma API 返回的单个市场字典。

        Returns:
            板块名称字符串，无法识别时返回 `"Unknown"`。
        """
        if market.get("category"):
            return str(market["category"])
        tags = market.get("tags")
        if isinstance(tags, list) and tags:
            first = tags[0]
            if isinstance(first, dict) and first.get("label"):
                return str(first["label"])
            if isinstance(first, str):
                return first
        events = market.get("events")
        if isinstance(events, list) and events and isinstance(events[0], dict):
            if events[0].get("category"):
                return str(events[0]["category"])
        return "Unknown"

    @staticmethod
    def _safe_float(value: Any) -> float:
        """安全地将任意字段转换为浮点数，空值或非法格式兜底返回 `0.0`。"""
        try:
            return float(value) if value is not None and value != "" else 0.0
        except (TypeError, ValueError):
            return 0.0
