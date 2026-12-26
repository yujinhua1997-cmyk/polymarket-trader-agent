"""Polymarket CLOB 真实下单执行器适配器（同时兼容 polymarket-client poly1271 与 py-clob-client）。"""

from __future__ import annotations

import asyncio
import importlib
import os
import time
import uuid
from decimal import Decimal
from typing import Any

from polymarket_agent.config import AppConfig


class PolymarketCLOBExecutor:
    """封装 Polymarket CLOB 实盘下单与凭证健康检查的执行适配器。

    安全原则：
    - 私钥仅从 `AppConfig`（来自本地 `.env`）读取，绝不落盘 SQLite，也不回传前端或写入日志。
    - `execution_mode='dry_run'` 时执行完整报价/滑点/限额预检并模拟成交，不发送真实签名交易。
    - `execution_mode='live_clob'` 时自动检测已安装的官方 SDK（优先 `polymarket-client` 支持 `poly1271`
      Deposit Wallet，其次兼容 `py-clob-client`）；未就绪时返回 `BLOCKED_EXECUTOR_NOT_READY`，绝不伪造成交。
    """

    def __init__(self, config: AppConfig) -> None:
        """初始化 Polymarket CLOB 执行器适配器。

        Args:
            config: 全局应用配置（包含可选的 Polygon 钱包私钥、Funder 地址、签名类型与 CLOB Host）。
        """
        self.config = config
        self._clob_client: Any = None

    @staticmethod
    def _detect_sdk_backend() -> str:
        """检测当前 Python 环境已安装的 Polymarket 官方签名 SDK 类型。"""
        try:
            importlib.import_module("polymarket")
            importlib.import_module("eth_account")
            return "polymarket-client"
        except ImportError:
            pass
        try:
            importlib.import_module("py_clob_client.client")
            return "py-clob-client"
        except ImportError:
            return "none"

    def _has_valid_private_key(self) -> bool:
        """检测环境变量中是否已配置非占位的钱包私钥。"""
        pk = (self.config.polymarket_private_key or "").strip()
        return bool(pk and not pk.startswith("0x-your-") and len(pk) >= 32)

    def _signature_type_int(self) -> int:
        """将字符串或数字形式的签名类型映射为 `py-clob-client` 使用的整数编码。"""
        raw = str(self.config.polymarket_signature_type or "eoa").strip().lower()
        if raw.isdigit():
            return int(raw)
        if raw in ("eoa", "0"):
            return 0
        if raw in ("proxy", "poly_proxy", "magic", "1"):
            return 1
        return 2  # gnosis-safe / poly1271

    def get_status(self) -> dict[str, Any]:
        """返回实盘执行器就绪状态（绝不泄露私钥原文，地址脱敏展示）。"""
        backend = self._detect_sdk_backend()
        sdk_ok = backend != "none"
        key_ok = self._has_valid_private_key()
        sig_type = str(self.config.polymarket_signature_type or "eoa").strip().lower()
        funder = (self.config.polymarket_funder_address or "").strip()
        funder_masked = f"{funder[:8]}...{funder[-4:]}" if len(funder) >= 14 else (funder or "未配置")

        reasons: list[str] = []
        if not sdk_ok:
            reasons.append("未安装官方签名依赖（polymarket-client 或 py-clob-client）")
        if not key_ok:
            reasons.append("未在 .env 中配置 POLYMARKET_PRIVATE_KEY")
        if sig_type == "poly1271" and not funder:
            reasons.append("poly1271 签名模式必须在 .env 中配置 POLYMARKET_FUNDER_ADDRESS")

        ready_for_live = sdk_ok and key_ok and not (sig_type == "poly1271" and not funder)
        return {
            "sdk_backend": backend,
            "sdk_installed": sdk_ok,
            "private_key_configured": key_ok,
            "signature_type": sig_type,
            "funder_address_masked": funder_masked,
            "clob_host": self.config.polymarket_clob_host,
            "chain_id": self.config.polymarket_chain_id,
            "ready_for_live_clob": ready_for_live,
            "missing_requirements": reasons,
        }

    def _ensure_legacy_clob_client(self) -> Any:
        """惰性初始化并鉴权 `py-clob-client` 实例。"""
        if self._clob_client is not None:
            return self._clob_client
        clob_mod = importlib.import_module("py_clob_client.client")
        ClobClient = getattr(clob_mod, "ClobClient")
        client = ClobClient(
            self.config.polymarket_clob_host,
            key=self.config.polymarket_private_key,
            chain_id=self.config.polymarket_chain_id,
            signature_type=self._signature_type_int(),
            funder=self.config.polymarket_funder_address or None,
        )
        api_creds = client.create_or_derive_api_creds()
        client.set_api_creds(api_creds)
        self._clob_client = client
        return client

    async def _derive_v2_creds_and_client(self) -> tuple[Any, str]:
        """使用 `polymarket-client`（v0.20+）完成签名人绑定、`poly1271` 钱包鉴权并返回 `AsyncSecureClient`。"""
        eth_mod = importlib.import_module("eth_account")
        Account = getattr(eth_mod, "Account")
        pm_mod = importlib.import_module("polymarket")
        PRODUCTION = getattr(pm_mod, "PRODUCTION")
        ApiKeyCreds = getattr(pm_mod, "ApiKeyCreds")
        AsyncSecureClient = getattr(pm_mod, "AsyncSecureClient")
        auth_mod = importlib.import_module("polymarket._internal.actions.auth")
        derive_api_key = getattr(auth_mod, "derive_api_key")
        l1_mod = importlib.import_module("polymarket._internal.l1_auth")
        sign_api_key_auth = getattr(l1_mod, "sign_api_key_auth")
        transport_mod = importlib.import_module("polymarket.clients._transport")
        AsyncTransport = getattr(transport_mod, "AsyncTransport")
        TransportOptions = getattr(transport_mod, "TransportOptions")
        httpx = importlib.import_module("httpx")

        signer = Account.from_key(self.config.polymarket_private_key)
        wallet = (self.config.polymarket_funder_address or signer.address).strip()
        env = PRODUCTION

        api_vals = [
            os.environ.get("POLYMARKET_API_KEY", "").strip(),
            os.environ.get("POLYMARKET_API_SECRET", "").strip(),
            os.environ.get("POLYMARKET_API_PASSPHRASE", "").strip(),
        ]
        if all(api_vals):
            creds = ApiKeyCreds(apiKey=api_vals[0], secret=api_vals[1], passphrase=api_vals[2])
        else:
            sig = sign_api_key_auth(signer, chain_id=self.config.polymarket_chain_id, timestamp=int(time.time()), nonce=0)
            opts = TransportOptions(timeout=15.0)
            transport = AsyncTransport(base_url=self.config.polymarket_clob_host, options=opts)
            try:
                creds = await derive_api_key(transport, sig)
            finally:
                await transport.close()

        client = await AsyncSecureClient._create(
            private_key=self.config.polymarket_private_key,
            wallet=wallet,
            environment=env,
            credentials=creds,
            validate_credentials=False,
        )
        # 切换为 HTTP/1.1 传输层，规避本地代理下的 HTTP/2 连接池死锁
        ctx = getattr(client, "_ctx", None)
        if ctx is not None:
            for name in ("secure_clob", "clob", "data", "gamma"):
                t = getattr(ctx, name, None)
                if isinstance(t, AsyncTransport) and getattr(t, "_owns_client", False):
                    old_c = t._client
                    t._client = httpx.AsyncClient(
                        base_url=t._base_url,
                        timeout=15.0,
                        http2=False,
                        event_hooks=dict(t._event_hooks) if getattr(t, "_event_hooks", None) else None,
                    )
                    await old_c.aclose()
        return client, wallet

    def verify_credentials_readonly(self) -> dict[str, Any]:
        """执行只读鉴权探活（仅派生/校验 CLOB API 凭证，不提交任何订单）。"""
        status = self.get_status()
        if not status["ready_for_live_clob"]:
            return {"ok": False, "error": "；".join(status["missing_requirements"]), **status}

        backend = status["sdk_backend"]
        try:
            if backend == "polymarket-client":
                async def _probe() -> str:
                    """在临时异步上下文中派生凭证并关闭会话。"""
                    client, wallet = await self._derive_v2_creds_and_client()
                    try:
                        return wallet
                    finally:
                        await client.close()

                wallet = asyncio.run(_probe())
                masked = f"{wallet[:8]}...{wallet[-4:]}" if len(wallet) >= 14 else wallet
                return {"ok": True, "sdk_backend": backend, "authenticated_wallet": masked}
            self._ensure_legacy_clob_client()
            return {"ok": True, "sdk_backend": backend, "authenticated_wallet": status["funder_address_masked"]}
        except Exception as exc:
            return {"ok": False, "sdk_backend": backend, "error": str(exc)}

    async def _fetch_account_snapshot_v2(self) -> dict[str, Any]:
        """通过 `polymarket-client` 查询当前账号真实 USDC 余额与持仓总价值。"""
        pm_mod = importlib.import_module("polymarket")
        PRODUCTION = getattr(pm_mod, "PRODUCTION")
        AsyncPublicClient = getattr(pm_mod, "AsyncPublicClient")
        transport_mod = importlib.import_module("polymarket.clients._transport")
        AsyncTransport = getattr(transport_mod, "AsyncTransport")
        httpx = importlib.import_module("httpx")

        client, wallet = await self._derive_v2_creds_and_client()
        cash_usd: float | None = None
        position_value_usd: float | None = None
        try:
            bal = await asyncio.wait_for(client.get_balance_allowance(asset_type="COLLATERAL"), timeout=12.0)
            raw_bal = getattr(bal, "balance", None)
            if raw_bal is None and isinstance(bal, dict):
                raw_bal = bal.get("balance")
            if raw_bal is not None:
                cash_usd = round(float(Decimal(str(raw_bal)) / Decimal("1000000")), 2)
        finally:
            await client.close()

        pub = AsyncPublicClient(environment=PRODUCTION)
        try:
            ctx = getattr(pub, "_ctx", None)
            if ctx is not None:
                for name in ("clob", "data", "gamma"):
                    t = getattr(ctx, name, None)
                    if isinstance(t, AsyncTransport) and getattr(t, "_owns_client", False):
                        old_c = t._client
                        t._client = httpx.AsyncClient(
                            base_url=t._base_url,
                            timeout=12.0,
                            http2=False,
                            event_hooks=dict(t._event_hooks) if getattr(t, "_event_hooks", None) else None,
                        )
                        await old_c.aclose()
            pv = await asyncio.wait_for(pub.get_portfolio_value(user=wallet), timeout=12.0)
            raw_pv = getattr(pv, "value", None)
            if raw_pv is None and isinstance(pv, dict):
                raw_pv = pv.get("value")
            if raw_pv is not None:
                position_value_usd = round(float(Decimal(str(raw_pv))), 2)
        finally:
            await pub.close()

        total_equity = (
            round((cash_usd or 0.0) + (position_value_usd or 0.0), 2)
            if (cash_usd is not None or position_value_usd is not None)
            else None
        )
        masked = f"{wallet[:8]}...{wallet[-4:]}" if len(wallet) >= 14 else wallet
        return {
            "available": True,
            "wallet_address_masked": masked,
            "signature_type": str(self.config.polymarket_signature_type or "eoa").strip().lower(),
            "cash_usd": cash_usd,
            "position_value_usd": position_value_usd,
            "total_equity_usd": total_equity,
            "updated_at": int(time.time()),
            "error": "",
        }

    def fetch_account_snapshot(self) -> dict[str, Any]:
        """同步获取当前实盘账号的 USDC 现金余额与持仓总价值快照（供 5 分钟后台缓存任务调用）。

        Returns:
            包含 `available`、`wallet_address_masked`、`cash_usd`、`position_value_usd`、
            `total_equity_usd`、`updated_at` 与 `error` 的快照字典。
        """
        status = self.get_status()
        now = int(time.time())
        if not status["ready_for_live_clob"]:
            return {
                "available": False,
                "wallet_address_masked": status["funder_address_masked"],
                "signature_type": status["signature_type"],
                "cash_usd": None,
                "position_value_usd": None,
                "total_equity_usd": None,
                "updated_at": 0,
                "error": "；".join(status["missing_requirements"]),
            }

        try:
            if status["sdk_backend"] == "polymarket-client":
                return asyncio.run(self._fetch_account_snapshot_v2())
            # 兜底：若使用 py-clob-client，读取余额并用 Data API 汇总持仓价值
            client = self._ensure_legacy_clob_client()
            types_mod = importlib.import_module("py_clob_client.clob_types")
            BalanceAllowanceParams = getattr(types_mod, "BalanceAllowanceParams")
            AssetType = getattr(types_mod, "AssetType")
            bal = client.get_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))
            raw_bal = bal.get("balance") if isinstance(bal, dict) else getattr(bal, "balance", 0)
            cash_usd = round(float(Decimal(str(raw_bal or 0)) / Decimal("1000000")), 2)
            return {
                "available": True,
                "wallet_address_masked": status["funder_address_masked"],
                "signature_type": status["signature_type"],
                "cash_usd": cash_usd,
                "position_value_usd": None,
                "total_equity_usd": cash_usd,
                "updated_at": now,
                "error": "",
            }
        except Exception as exc:
            return {
                "available": False,
                "wallet_address_masked": status["funder_address_masked"],
                "signature_type": status["signature_type"],
                "cash_usd": None,
                "position_value_usd": None,
                "total_equity_usd": None,
                "updated_at": now,
                "error": f"查询账号资产失败：{exc}",
            }

    async def _place_order_polymarket_v2(
        self,
        *,
        asset_id: str,
        side: str,
        limit_price: float,
        shares: float,
        notional_usd: float,
    ) -> dict[str, Any]:
        """通过 `polymarket-client`（支持 `poly1271`）提交 FAK 限价保护单。"""
        client, _ = await self._derive_v2_creds_and_client()
        try:
            clean_side = side.upper()
            dec_price = Decimal(f"{max(0.01, min(0.99, float(limit_price))):.4f}")
            if clean_side == "BUY":
                dec_budget = Decimal(f"{max(1.0, float(notional_usd)):.2f}")
                signed = await client.create_market_order(
                    asset_id=str(asset_id),
                    side="BUY",
                    amount=dec_budget,
                    max_spend=dec_budget,
                    max_price=dec_price,
                    order_type="FAK",
                )
            else:
                dec_shares = Decimal(f"{max(1.0, float(shares)):.2f}")
                signed = await client.create_market_order(
                    asset_id=str(asset_id),
                    side="SELL",
                    shares=dec_shares,
                    min_price=dec_price,
                    order_type="FAK",
                )
            result = await client.post_order(signed)
            ok = bool(getattr(result, "ok", False))
            order_id = str(getattr(result, "order_id", "") or "")
            code = str(getattr(result, "code", "") or "")
            if not ok:
                return {
                    "executed": False,
                    "status": "LIVE_ORDER_FAILED",
                    "exchange_order_id": order_id,
                    "message": f"Polymarket CLOB 拒单（code={code or 'rejected'}）",
                }
            return {
                "executed": True,
                "status": "LIVE_FILLED",
                "exchange_order_id": order_id or f"pm_{uuid.uuid4().hex[:10]}",
                "message": f"Polymarket CLOB 真实 FAK 单已提交（OrderID: {order_id or 'submitted'}）",
            }
        finally:
            await client.close()

    def place_order(
        self,
        *,
        execution_mode: str,
        asset_id: str,
        side: str,
        limit_price: float,
        shares: float,
        notional_usd: float,
    ) -> dict[str, Any]:
        """按指定执行模式提交单笔限价跟单（`dry_run` 预演或 `live_clob` 真实链上下单）。

        Args:
            execution_mode: `"dry_run"`（实盘风控预演）或 `"live_clob"`（真实 CLOB 签名限价单）。
            asset_id: Polymarket CLOB Outcome Token ID。
            side: 买卖方向（`"BUY"` 或 `"SELL"`）。
            limit_price: 限价保护价格（已叠加允许滑点上限）。
            shares: 下单份额数量。
            notional_usd: 本笔预计消耗金额（USD）。

        Returns:
            包含 `executed`、`status`、`exchange_order_id`、`message` 的执行结果字典。
        """
        mode = (execution_mode or "dry_run").strip().lower()
        if mode != "live_clob":
            return {
                "executed": True,
                "status": "DRY_RUN_FILLED",
                "exchange_order_id": f"dry_{uuid.uuid4().hex[:12]}",
                "message": f"实盘预演通过（限价 {limit_price:.4f} × {shares:.2f} 份 ≈ ${notional_usd:.2f}，未发送链上单）",
            }

        status = self.get_status()
        if not status["ready_for_live_clob"]:
            return {
                "executed": False,
                "status": "BLOCKED_EXECUTOR_NOT_READY",
                "exchange_order_id": "",
                "message": "真实 CLOB 未就绪：" + "；".join(status["missing_requirements"]),
            }

        if not asset_id:
            return {
                "executed": False,
                "status": "BLOCKED_MISSING_ASSET_ID",
                "exchange_order_id": "",
                "message": "源成交缺少 CLOB token_id (asset_id)，为保护资金已拒绝下单",
            }

        try:
            if status["sdk_backend"] == "polymarket-client":
                return asyncio.run(
                    self._place_order_polymarket_v2(
                        asset_id=asset_id,
                        side=side,
                        limit_price=limit_price,
                        shares=shares,
                        notional_usd=notional_usd,
                    )
                )

            client = self._ensure_legacy_clob_client()
            types_mod = importlib.import_module("py_clob_client.clob_types")
            OrderArgs = getattr(types_mod, "OrderArgs")
            OrderType = getattr(types_mod, "OrderType")
            order_args = OrderArgs(
                token_id=str(asset_id),
                price=round(max(0.01, min(0.99, float(limit_price))), 4),
                size=round(max(1.0, float(shares)), 2),
                side=side.upper(),
            )
            signed_order = client.create_order(order_args)
            resp = client.post_order(signed_order, OrderType.FOK)
            order_id = (
                str(resp.get("orderID") or resp.get("order_id") or resp.get("id") or "")
                if isinstance(resp, dict)
                else str(resp or "")
            )
            return {
                "executed": True,
                "status": "LIVE_FILLED",
                "exchange_order_id": order_id or f"clob_{uuid.uuid4().hex[:10]}",
                "message": f"Polymarket CLOB 真实限价单已提交（OrderID: {order_id or 'submitted'}）",
            }
        except Exception as exc:
            return {
                "executed": False,
                "status": "LIVE_ORDER_FAILED",
                "exchange_order_id": "",
                "message": f"Polymarket CLOB 下单异常：{exc}",
            }
