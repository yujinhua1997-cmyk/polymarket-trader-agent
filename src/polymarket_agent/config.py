"""Configuration loader with zero external dependencies (.env + environment variables)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def load_dotenv(env_path: Path | str = ".env") -> None:
    """从 `.env` 文件读取环境变量并写入 `os.environ`（不覆盖系统已有变量）。

    Args:
        env_path: `.env` 文件路径，默认为当前目录下的 `.env`。
    """
    path = Path(env_path)
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


@dataclass(frozen=True)
class AppConfig:
    """应用全局运行配置（DeepSeek 接口、SQLite 路径、抓取上限与可选实盘 CLOB 凭证）。"""

    deepseek_api_key: str
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-chat"
    db_path: Path = Path("data/polymarket_agent.db")
    http_timeout: float = 20.0
    max_trades_per_wallet: int = 1000
    prompts_dir: Path = Path("prompts")
    # 实盘 Polymarket CLOB 可选配置（仅从环境变量读取，绝不写入数据库或前端日志）
    polymarket_private_key: str = ""
    polymarket_funder_address: str = ""
    polymarket_signature_type: str = "eoa"
    polymarket_clob_host: str = "https://clob.polymarket.com"
    polymarket_chain_id: int = 137

    @classmethod
    def from_env(cls, project_root: Path | None = None) -> "AppConfig":
        """从 `.env` 和系统环境变量组装 `AppConfig` 实例。

        Args:
            project_root: 项目根目录；未传时默认使用当前工作目录。

        Returns:
            填充好默认值的 `AppConfig` 只读配置对象。
        """
        root = project_root or Path.cwd()
        load_dotenv(root / ".env")
        db_raw = os.environ.get("POLYMARKET_DB_PATH", "data/polymarket_agent.db")
        db_path = Path(db_raw)
        if not db_path.is_absolute():
            db_path = root / db_path

        prompts_dir = root / "prompts"
        return cls(
            deepseek_api_key=os.environ.get("DEEPSEEK_API_KEY", "").strip(),
            deepseek_base_url=os.environ.get(
                "DEEPSEEK_BASE_URL", "https://api.deepseek.com"
            ).rstrip("/"),
            deepseek_model=os.environ.get("DEEPSEEK_MODEL", "deepseek-chat").strip(),
            db_path=db_path,
            http_timeout=float(os.environ.get("POLYMARKET_HTTP_TIMEOUT", "20")),
            max_trades_per_wallet=int(os.environ.get("POLYMARKET_MAX_TRADES", "1000")),
            prompts_dir=prompts_dir,
            polymarket_private_key=os.environ.get("POLYMARKET_PRIVATE_KEY", "").strip(),
            polymarket_funder_address=os.environ.get("POLYMARKET_FUNDER_ADDRESS", "").strip(),
            polymarket_signature_type=os.environ.get("POLYMARKET_SIGNATURE_TYPE", "eoa").strip().lower() or "eoa",
            polymarket_clob_host=os.environ.get("POLYMARKET_CLOB_HOST", "https://clob.polymarket.com").rstrip("/"),
            polymarket_chain_id=int(os.environ.get("POLYMARKET_CHAIN_ID", "137")),
        )


@dataclass(frozen=True)
class CopyConstraints:
    """用户自定义的跟单风控约束，供量化过滤引擎与延迟模拟回测使用。"""

    capital_usd: float = 5000.0
    sim_delay_seconds: int = 60
    min_markets: int = 8
    min_median_holding_hours: float = 2.0
    min_market_liquidity_usd: float = 20000.0
    max_single_market_profit_share: float = 0.65
    max_both_sides_ratio: float = 0.35
    max_trades_per_day: float = 40.0
    recent_active_days: int = 0
    min_recent_volume_usd: float = 0.0
    recent_pnl_days: int = 0
    require_positive_recent_pnl: bool = False
