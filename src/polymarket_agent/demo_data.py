"""Realistic synthetic trader datasets for offline demo and regression evaluation.

Includes 4 classic Polymarket archetypes:
1. swing_alpha   - Copyable Politics/Macro swing trader (PASS / COPYABLE)
2. mm_bot        - High-PnL Market-Maker trading both Yes & No (REJECT / MM_BOT)
3. lottery_whale - High-PnL one-hit wonder (REJECT / ONE_HIT_LOTTERY)
4. news_sniper   - Latency-sensitive sniper whose edge vanishes after 60s (REJECT / HIGH_SLIPPAGE)
"""

from __future__ import annotations

from dataclasses import dataclass

from polymarket_agent.models import Position, Trade


@dataclass(frozen=True)
class DemoTraderCase:
    """离线演示与回归评测使用的单个交易员测试样例封装。"""
    key: str
    label: str
    address: str
    expected_passed: bool
    expected_tag: str
    trades: list[Trade]
    open_positions: list[Position]
    closed_positions: list[Position]
    price_histories: dict[str, list[tuple[int, float]]]
    reference_now_ts: int


BASE_TS = 1_760_000_000  # fixed deterministic timestamp for reproducible tests


def _build_swing_alpha() -> DemoTraderCase:
    """构造“优质宏观/政治波段交易员”样例：多市场、高流动性、低延迟衰减，应通过过滤。"""
    addr = "0x111111111111111111111111111111111111a1fa"
    markets = [
        ("cid_sw_01", "Will Fed cut rates in December?", "Macro", 320_000.0, 0.42, 0.68, 2000.0, 52),
        ("cid_sw_02", "Will US CPI YoY print below 2.7%?", "Macro", 210_000.0, 0.48, 0.72, 1800.0, 40),
        ("cid_sw_03", "Will Senate pass budget bill before deadline?", "Politics", 280_000.0, 0.55, 0.81, 2200.0, 64),
        ("cid_sw_04", "Will Candidate A win swing state poll lead?", "Politics", 450_000.0, 0.44, 0.61, 2500.0, 72),
        ("cid_sw_05", "Will ECB hold rates steady next meeting?", "Macro", 180_000.0, 0.62, 0.84, 1500.0, 36),
        ("cid_sw_06", "Will BTC close above $110k this month?", "Crypto", 510_000.0, 0.46, 0.34, 1600.0, 30),
        ("cid_sw_07", "Will oil drop below $65 this quarter?", "Macro", 140_000.0, 0.38, 0.59, 1700.0, 80),
        ("cid_sw_08", "Will tariff exemption be announced by Friday?", "Politics", 260_000.0, 0.35, 0.22, 1400.0, 28),
        ("cid_sw_09", "Will US unemployment stay under 4.3%?", "Macro", 240_000.0, 0.58, 0.79, 2000.0, 48),
        ("cid_sw_10", "Will Governor B endorse front-runner?", "Politics", 190_000.0, 0.40, 0.66, 1900.0, 55),
        ("cid_sw_11", "Will ETH ETF weekly inflow exceed $500M?", "Crypto", 300_000.0, 0.51, 0.39, 1300.0, 24),
        ("cid_sw_12", "Will BoJ hike rates in Q1?", "Macro", 220_000.0, 0.45, 0.67, 2100.0, 90),
    ]

    trades: list[Trade] = []
    closed_positions: list[Position] = []
    price_histories: dict[str, list[tuple[int, float]]] = {}

    for i, (cid, title, cat, liq, entry_p, exit_p, usdc, hold_h) in enumerate(markets):
        asset_id = f"asset_{cid}"
        t_buy = BASE_TS + i * 86_400 * 3
        t_sell = t_buy + hold_h * 3600
        shares = usdc / entry_p
        sell_usdc = shares * exit_p
        pnl = sell_usdc - usdc

        trades.append(
            Trade(
                trade_id=f"sw_buy_{i}",
                address=addr,
                condition_id=cid,
                asset_id=asset_id,
                market_title=title,
                category=cat,
                outcome="Yes",
                side="BUY",
                price=entry_p,
                size=shares,
                usdc_value=usdc,
                timestamp=t_buy,
                market_liquidity_usd=liq,
            )
        )
        trades.append(
            Trade(
                trade_id=f"sw_sell_{i}",
                address=addr,
                condition_id=cid,
                asset_id=asset_id,
                market_title=title,
                category=cat,
                outcome="Yes",
                side="SELL",
                price=exit_p,
                size=shares,
                usdc_value=sell_usdc,
                timestamp=t_sell,
                market_liquidity_usd=liq,
            )
        )
        closed_positions.append(
            Position(
                condition_id=cid,
                asset_id=asset_id,
                market_title=title,
                category=cat,
                outcome="Yes",
                size=0.0,
                avg_price=entry_p,
                current_price=exit_p,
                initial_value=usdc,
                current_value=0.0,
                realized_pnl=pnl,
                unrealized_pnl=0.0,
                closed=True,
            )
        )
        # Mild 0.5-cent slippage after 60s -> high delay retention
        price_histories[asset_id] = [
            (t_buy, entry_p),
            (t_buy + 60, min(0.99, entry_p + 0.005)),
            (t_sell, exit_p),
            (t_sell + 60, max(0.01, exit_p - 0.005)),
        ]

    open_positions = [
        Position(
            condition_id="cid_sw_open",
            asset_id="asset_cid_sw_open",
            market_title="Will US 10Y Treasury yield close below 4.0% this month?",
            category="Macro",
            outcome="Yes",
            size=4000.0,
            avg_price=0.45,
            current_price=0.51,
            initial_value=1800.0,
            current_value=2040.0,
            realized_pnl=0.0,
            unrealized_pnl=240.0,
            closed=False,
        )
    ]

    return DemoTraderCase(
        key="swing_alpha",
        label="优质宏观/政治波段交易员（推荐跟单样本）",
        address=addr,
        expected_passed=True,
        expected_tag="COPYABLE",
        trades=trades,
        open_positions=open_positions,
        closed_positions=closed_positions,
        price_histories=price_histories,
        reference_now_ts=BASE_TS + 45 * 86_400,
    )


def _build_mm_bot() -> DemoTraderCase:
    """构造“双边挂单做市机器人”样例：高频同时买入 Yes/No 赚点差，应被识别为 `MM_BOT`。"""
    addr = "0x222222222222222222222222222222222222b077"
    trades: list[Trade] = []
    closed_positions: list[Position] = []
    price_histories: dict[str, list[tuple[int, float]]] = {}

    for m in range(10):
        cid = f"cid_mm_{m:02d}"
        title = f"High-volume Daily Crypto Market #{m+1}"
        asset_yes = f"asset_{cid}_yes"
        asset_no = f"asset_{cid}_no"
        t0 = BASE_TS + m * 3600 * 6
        # Rapidly buys BOTH Yes and No around 0.49 + 0.49 = 0.98 to capture spread/rewards
        for k in range(12):
            ts = t0 + k * 90
            trades.append(
                Trade(
                    trade_id=f"mm_{m}_{k}_y",
                    address=addr,
                    condition_id=cid,
                    asset_id=asset_yes,
                    market_title=title,
                    category="Crypto",
                    outcome="Yes",
                    side="BUY",
                    price=0.485,
                    size=500.0,
                    usdc_value=242.5,
                    timestamp=ts,
                    market_liquidity_usd=400_000.0,
                )
            )
            trades.append(
                Trade(
                    trade_id=f"mm_{m}_{k}_n",
                    address=addr,
                    condition_id=cid,
                    asset_id=asset_no,
                    market_title=title,
                    category="Crypto",
                    outcome="No",
                    side="BUY",
                    price=0.490,
                    size=500.0,
                    usdc_value=245.0,
                    timestamp=ts + 15,
                    market_liquidity_usd=400_000.0,
                )
            )
        closed_positions.append(
            Position(
                condition_id=cid,
                asset_id=asset_yes,
                market_title=title,
                category="Crypto",
                outcome="Yes",
                size=0.0,
                avg_price=0.485,
                current_price=1.0,
                initial_value=5850.0,
                current_value=0.0,
                realized_pnl=150.0,
                unrealized_pnl=0.0,
                closed=True,
            )
        )
        price_histories[asset_yes] = [(t0, 0.485), (t0 + 60, 0.505)]
        price_histories[asset_no] = [(t0, 0.490), (t0 + 60, 0.510)]

    return DemoTraderCase(
        key="mm_bot",
        label="双边挂单做市机器人（高收益但不可跟单）",
        address=addr,
        expected_passed=False,
        expected_tag="MM_BOT",
        trades=trades,
        open_positions=[],
        closed_positions=closed_positions,
        price_histories=price_histories,
        reference_now_ts=BASE_TS + 10 * 86_400,
    )


def _build_lottery_whale() -> DemoTraderCase:
    """构造“一次性彩票大户”样例：仅 3 个市场且 90%+ 利润来自单笔押注，应被拦截为 `ONE_HIT_LOTTERY`。"""
    addr = "0x3333333333333333333333333333333333337777"
    rows = [
        ("cid_lot_1", "Will surprise merger be announced this week?", "Business", 0.08, 1.00, 12_000.0, 36),
        ("cid_lot_2", "Will Team X win Sunday match?", "Sports", 0.52, 0.60, 2_000.0, 12),
        ("cid_lot_3", "Will Movie Y top weekend box office?", "Culture", 0.60, 0.55, 1_500.0, 18),
    ]
    trades: list[Trade] = []
    closed_positions: list[Position] = []
    price_histories: dict[str, list[tuple[int, float]]] = {}

    for i, (cid, title, cat, ep, xp, usdc, hold_h) in enumerate(rows):
        asset_id = f"asset_{cid}"
        t_buy = BASE_TS + i * 86_400 * 5
        t_sell = t_buy + hold_h * 3600
        shares = usdc / ep
        pnl = shares * xp - usdc
        trades.append(
            Trade(
                trade_id=f"lot_b_{i}",
                address=addr,
                condition_id=cid,
                asset_id=asset_id,
                market_title=title,
                category=cat,
                outcome="Yes",
                side="BUY",
                price=ep,
                size=shares,
                usdc_value=usdc,
                timestamp=t_buy,
                market_liquidity_usd=80_000.0,
            )
        )
        trades.append(
            Trade(
                trade_id=f"lot_s_{i}",
                address=addr,
                condition_id=cid,
                asset_id=asset_id,
                market_title=title,
                category=cat,
                outcome="Yes",
                side="SELL",
                price=xp,
                size=shares,
                usdc_value=shares * xp,
                timestamp=t_sell,
                market_liquidity_usd=80_000.0,
            )
        )
        closed_positions.append(
            Position(
                condition_id=cid,
                asset_id=asset_id,
                market_title=title,
                category=cat,
                outcome="Yes",
                size=0.0,
                avg_price=ep,
                current_price=xp,
                initial_value=usdc,
                current_value=0.0,
                realized_pnl=pnl,
                unrealized_pnl=0.0,
                closed=True,
            )
        )
        price_histories[asset_id] = [(t_buy, ep), (t_buy + 60, ep + 0.01), (t_sell, xp)]

    return DemoTraderCase(
        key="lottery_whale",
        label="一次性彩票/疑似内幕大户（样本极少且利润全靠单笔）",
        address=addr,
        expected_passed=False,
        expected_tag="ONE_HIT_LOTTERY",
        trades=trades,
        open_positions=[],
        closed_positions=closed_positions,
        price_histories=price_histories,
        reference_now_ts=BASE_TS + 20 * 86_400,
    )


def _build_news_sniper() -> DemoTraderCase:
    """构造“抢新闻秒杀型交易员”样例：60 秒后价格跳空吞噬全部利润，应被拦截为 `HIGH_SLIPPAGE`。"""
    addr = "0x4444444444444444444444444444444444445910"
    trades: list[Trade] = []
    closed_positions: list[Position] = []
    price_histories: dict[str, list[tuple[int, float]]] = {}

    for i in range(10):
        cid = f"cid_snipe_{i:02d}"
        asset_id = f"asset_{cid}"
        title = f"Breaking News Event #{i+1}"
        t_buy = BASE_TS + i * 86_400 * 2
        t_sell = t_buy + 4 * 3600  # holds 4h so passes holding filter
        entry_p = 0.40
        exit_p = 0.56
        usdc = 2000.0
        shares = usdc / entry_p
        pnl = shares * exit_p - usdc  # +$800 original profit

        trades.append(
            Trade(
                trade_id=f"sn_b_{i}",
                address=addr,
                condition_id=cid,
                asset_id=asset_id,
                market_title=title,
                category="Politics",
                outcome="Yes",
                side="BUY",
                price=entry_p,
                size=shares,
                usdc_value=usdc,
                timestamp=t_buy,
                market_liquidity_usd=180_000.0,
            )
        )
        trades.append(
            Trade(
                trade_id=f"sn_s_{i}",
                address=addr,
                condition_id=cid,
                asset_id=asset_id,
                market_title=title,
                category="Politics",
                outcome="Yes",
                side="SELL",
                price=exit_p,
                size=shares,
                usdc_value=shares * exit_p,
                timestamp=t_sell,
                market_liquidity_usd=180_000.0,
            )
        )
        closed_positions.append(
            Position(
                condition_id=cid,
                asset_id=asset_id,
                market_title=title,
                category="Politics",
                outcome="Yes",
                size=0.0,
                avg_price=entry_p,
                current_price=exit_p,
                initial_value=usdc,
                current_value=0.0,
                realized_pnl=pnl,
                unrealized_pnl=0.0,
                closed=True,
            )
        )
        # Price spikes from 0.40 -> 0.58 within 60 seconds after breaking news!
        price_histories[asset_id] = [
            (t_buy, entry_p),
            (t_buy + 60, 0.58),
            (t_sell, exit_p),
            (t_sell + 60, 0.55),
        ]

    return DemoTraderCase(
        key="news_sniper",
        label="抢新闻秒杀型交易员（60秒延迟跟单即亏损）",
        address=addr,
        expected_passed=False,
        expected_tag="HIGH_SLIPPAGE",
        trades=trades,
        open_positions=[],
        closed_positions=closed_positions,
        price_histories=price_histories,
        reference_now_ts=BASE_TS + 25 * 86_400,
    )


def _build_politics_specialist() -> DemoTraderCase:
    """构造“政治与地缘事件专精选手”样例：专注 Politics/Geopolitics、持仓稳健、与 Macro 选手互补。"""
    addr = "0x555555555555555555555555555555555555p011"
    markets = [
        ("cid_pol_01", "Will Prime Minister survive no-confidence vote?", "Politics", 290_000.0, 0.52, 0.78, 1800.0, 72),
        ("cid_pol_02", "Will EU approve trade deal before summit?", "Geopolitics", 180_000.0, 0.36, 0.62, 1600.0, 96),
        ("cid_pol_03", "Will House pass infrastructure amendment?", "Politics", 340_000.0, 0.45, 0.71, 2100.0, 60),
        ("cid_pol_04", "Will diplomatic ceasefire talks resume this month?", "Geopolitics", 220_000.0, 0.31, 0.55, 1500.0, 84),
        ("cid_pol_05", "Will Party X win regional election seat majority?", "Politics", 410_000.0, 0.58, 0.83, 2000.0, 110),
        ("cid_pol_06", "Will Supreme Court grant expedited hearing?", "Politics", 195_000.0, 0.40, 0.27, 1300.0, 44),
        ("cid_pol_07", "Will UN resolution pass without veto?", "Geopolitics", 160_000.0, 0.48, 0.72, 1700.0, 68),
        ("cid_pol_08", "Will cabinet minister resign before Friday?", "Politics", 250_000.0, 0.34, 0.21, 1200.0, 36),
        ("cid_pol_09", "Will coalition agreement be signed this week?", "Politics", 230_000.0, 0.50, 0.77, 1900.0, 58),
        ("cid_pol_10", "Will bilateral summit occur in Q2?", "Geopolitics", 175_000.0, 0.42, 0.65, 1600.0, 120),
    ]
    trades: list[Trade] = []
    closed_positions: list[Position] = []
    price_histories: dict[str, list[tuple[int, float]]] = {}

    for i, (cid, title, cat, liq, entry_p, exit_p, usdc, hold_h) in enumerate(markets):
        asset_id = f"asset_{cid}"
        t_buy = BASE_TS + i * 86_400 * 3 + 3600
        t_sell = t_buy + hold_h * 3600
        shares = usdc / entry_p
        sell_usdc = shares * exit_p
        pnl = sell_usdc - usdc

        trades.append(
            Trade(
                trade_id=f"pol_b_{i}",
                address=addr,
                condition_id=cid,
                asset_id=asset_id,
                market_title=title,
                category=cat,
                outcome="Yes",
                side="BUY",
                price=entry_p,
                size=shares,
                usdc_value=usdc,
                timestamp=t_buy,
                market_liquidity_usd=liq,
            )
        )
        trades.append(
            Trade(
                trade_id=f"pol_s_{i}",
                address=addr,
                condition_id=cid,
                asset_id=asset_id,
                market_title=title,
                category=cat,
                outcome="Yes",
                side="SELL",
                price=exit_p,
                size=shares,
                usdc_value=sell_usdc,
                timestamp=t_sell,
                market_liquidity_usd=liq,
            )
        )
        closed_positions.append(
            Position(
                condition_id=cid,
                asset_id=asset_id,
                market_title=title,
                category=cat,
                outcome="Yes",
                size=0.0,
                avg_price=entry_p,
                current_price=exit_p,
                initial_value=usdc,
                current_value=0.0,
                realized_pnl=pnl,
                unrealized_pnl=0.0,
                closed=True,
            )
        )
        price_histories[asset_id] = [
            (t_buy, entry_p),
            (t_buy + 60, min(0.99, entry_p + 0.006)),
            (t_sell, exit_p),
            (t_sell + 60, max(0.01, exit_p - 0.006)),
        ]

    open_positions = [
        Position(
            condition_id="cid_pol_open",
            asset_id="asset_cid_pol_open",
            market_title="Will G7 announce coordinated tariff rollback this quarter?",
            category="Geopolitics",
            outcome="Yes",
            size=3000.0,
            avg_price=0.41,
            current_price=0.46,
            initial_value=1230.0,
            current_value=1380.0,
            realized_pnl=0.0,
            unrealized_pnl=150.0,
            closed=False,
        )
    ]

    return DemoTraderCase(
        key="politics_specialist",
        label="政治/地缘专精稳健波段手（推荐跟单样本2）",
        address=addr,
        expected_passed=True,
        expected_tag="COPYABLE",
        trades=trades,
        open_positions=open_positions,
        closed_positions=closed_positions,
        price_histories=price_histories,
        reference_now_ts=BASE_TS + 45 * 86_400,
    )


def _build_low_liquidity_degen() -> DemoTraderCase:
    """构造“冷门小盘口玩家”样例：虽账面盈利但中位流动性不足 $10k，应被拦截为 `LOW_LIQUIDITY`。"""
    addr = "0x6666666666666666666666666666666666661010"
    trades: list[Trade] = []
    closed_positions: list[Position] = []
    price_histories: dict[str, list[tuple[int, float]]] = {}

    for i in range(9):
        cid = f"cid_thin_{i:02d}"
        asset_id = f"asset_{cid}"
        title = f"Obscure Niche Pop-Culture Prop #{i+1}"
        t_buy = BASE_TS + i * 86_400 * 2
        t_sell = t_buy + 16 * 3600
        ep, xp = 0.35, 0.58
        usdc = 600.0
        shares = usdc / ep
        pnl = shares * xp - usdc

        trades.append(
            Trade(
                trade_id=f"th_b_{i}",
                address=addr,
                condition_id=cid,
                asset_id=asset_id,
                market_title=title,
                category="Culture",
                outcome="Yes",
                side="BUY",
                price=ep,
                size=shares,
                usdc_value=usdc,
                timestamp=t_buy,
                market_liquidity_usd=6_500.0,
            )
        )
        trades.append(
            Trade(
                trade_id=f"th_s_{i}",
                address=addr,
                condition_id=cid,
                asset_id=asset_id,
                market_title=title,
                category="Culture",
                outcome="Yes",
                side="SELL",
                price=xp,
                size=shares,
                usdc_value=shares * xp,
                timestamp=t_sell,
                market_liquidity_usd=6_500.0,
            )
        )
        closed_positions.append(
            Position(
                condition_id=cid,
                asset_id=asset_id,
                market_title=title,
                category="Culture",
                outcome="Yes",
                size=0.0,
                avg_price=ep,
                current_price=xp,
                initial_value=usdc,
                current_value=0.0,
                realized_pnl=pnl,
                unrealized_pnl=0.0,
                closed=True,
            )
        )
        price_histories[asset_id] = [(t_buy, ep), (t_buy + 60, ep + 0.015), (t_sell, xp)]

    return DemoTraderCase(
        key="low_liq_niche",
        label="冷门小盘口玩家（流动性极薄、跟单滑点过高）",
        address=addr,
        expected_passed=False,
        expected_tag="LOW_LIQUIDITY",
        trades=trades,
        open_positions=[],
        closed_positions=closed_positions,
        price_histories=price_histories,
        reference_now_ts=BASE_TS + 25 * 86_400,
    )


def get_demo_cases() -> dict[str, DemoTraderCase]:
    """返回全部 6 类内置典型交易员样例的映射字典（键为样例短名）。"""
    cases = [
        _build_swing_alpha(),
        _build_politics_specialist(),
        _build_mm_bot(),
        _build_lottery_whale(),
        _build_news_sniper(),
        _build_low_liquidity_degen(),
    ]
    return {c.key: c for c in cases}
