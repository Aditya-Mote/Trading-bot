"""Settings, read from environment variables (or a local .env file).

API keys are never written in code. Put them in your shell environment or in a
`.env` file next to this repo (it is git-ignored). See `.env.example`.
"""

import os
from dataclasses import dataclass
from pathlib import Path

from .filters import FilterSettings
from .breakout import BREAKOUT_STOP_MODES, STRATEGIES

LIVE_REST = "https://fapi.binance.com"
LIVE_WS = "wss://fstream.binance.com"
DEMO_REST = "https://demo-fapi.binance.com"
DEMO_WS = "wss://demo-fstream.binance.com"
ENV_PATH = Path(__file__).resolve().parent.parent / ".env"


def _load_dotenv(path: Path) -> None:
    """Tiny .env reader so we don't need an extra dependency."""
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


@dataclass(frozen=True)
class Config:
    api_key: str
    api_secret: str
    live: bool
    symbol: str
    quantity: float
    leverage: int
    band_interval: str   # candles the Bollinger Bands are built from
    band_length: int
    band_k: float
    tick_interval: str   # candle whose close drives each strategy step
    filters: FilterSettings = FilterSettings()  # RSI/KDJ entry confirmation
    strategy: str = "bounce"  # bounce (original) or breakout; see breakout.py
    stop_mode: str = "band"   # band, atr, pct, or trail (breakout only)
    stop_mult: float = 1.0
    atr_period: int = 14

    @property
    def rest_url(self) -> str:
        return LIVE_REST if self.live else DEMO_REST

    @property
    def ws_url(self) -> str:
        return LIVE_WS if self.live else DEMO_WS


def _flag(env, name: str) -> bool:
    return env.get(name, "false").lower() in ("1", "true", "yes")


def load_filters(env=None) -> FilterSettings:
    if env is None:
        _load_dotenv(ENV_PATH)
        env = os.environ
    s = FilterSettings(
        use_rsi=_flag(env, "RSI_FILTER"),
        rsi_period=int(env.get("RSI_PERIOD", "14")),
        rsi_long_max=float(env.get("RSI_LONG_MAX", "45")),
        rsi_short_min=float(env.get("RSI_SHORT_MIN", "55")),
        use_kdj=_flag(env, "KDJ_FILTER"),
        kdj_n=int(env.get("KDJ_N", "9")),
        kdj_m1=int(env.get("KDJ_M1", "3")),
        kdj_m2=int(env.get("KDJ_M2", "3")),
    )
    try:
        s.validate()
    except ValueError as e:
        raise SystemExit(f"Bad filter setting in .env: {e}")
    return s


def load_config(require_keys: bool = True) -> Config:
    _load_dotenv(ENV_PATH)
    env = os.environ
    api_key = env.get("BINANCE_API_KEY", "")
    api_secret = env.get("BINANCE_API_SECRET", "")
    if require_keys and not (api_key and api_secret):
        raise SystemExit(
            "Set BINANCE_API_KEY and BINANCE_API_SECRET (see .env.example)."
        )
    live = _flag(env, "BINANCE_LIVE")
    return Config(
        api_key=api_key,
        api_secret=api_secret,
        live=live,
        symbol=env.get("SYMBOL", "TRXUSDT").upper(),
        quantity=float(env.get("QUANTITY", "740")),
        leverage=int(env.get("LEVERAGE", "29")),
        band_interval=env.get("BAND_INTERVAL", "30m"),
        band_length=int(env.get("BAND_LENGTH", "20")),
        band_k=float(env.get("BAND_K", "2")),
        tick_interval=env.get("TICK_INTERVAL", "1m"),
        filters=load_filters(env),
        **load_stop(env),
    )


def load_stop(env) -> dict:
    strategy = env.get("STRATEGY", "bounce").lower()
    if strategy not in STRATEGIES:
        raise SystemExit(f"STRATEGY in .env must be one of {', '.join(STRATEGIES)}")
    mode = env.get("STOP_MODE", "band").lower()
    if mode not in BREAKOUT_STOP_MODES:
        raise SystemExit(f"STOP_MODE in .env must be one of {', '.join(BREAKOUT_STOP_MODES)}")
    if mode == "trail" and strategy != "breakout":
        raise SystemExit("STOP_MODE=trail only works with STRATEGY=breakout")
    try:
        mult = float(env.get("STOP_MULT", "1"))
        period = int(env.get("ATR_PERIOD", "14"))
    except ValueError as e:
        raise SystemExit(f"Bad STOP_MULT / ATR_PERIOD in .env: {e}")
    if mult <= 0 or period < 1:
        raise SystemExit("STOP_MULT must be above 0 and ATR_PERIOD at least 1")
    return {"strategy": strategy, "stop_mode": mode, "stop_mult": mult,
            "atr_period": period}
