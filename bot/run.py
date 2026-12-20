"""Run the bot: python -m bot.run          (trades, demo by default)
               python -m bot.run --check  (checks keys and prints bands, no orders)
"""

import argparse
import json
import logging
import sys
import threading
import time

import websocket

from .binance_client import BinanceError, FuturesClient
from .config import load_config
from .filters import ALLOW_ALL, EntryFilter
from .indicators import atr
from .breakout import make_strategy, needs_atr
from .strategy import bollinger

log = logging.getLogger("bot")

# Binance moved futures market streams to /market (legacy /ws retired 2026-04-23).
# The docs don't say whether demo moved too, so fall back to /ws if /market is silent.
WS_PATHS = ["/market/ws", "/ws"]
NO_DATA_TIMEOUT_S = 60


def stream_urls(ws_base: str, stream: str) -> list[str]:
    return [f"{ws_base}{path}/{stream}" for path in WS_PATHS]


def expected_amount(position: str, qty: float) -> float:
    return {"LONG": qty, "SHORT": -qty, "FLAT": 0.0}[position]


class Bot:
    def __init__(self, cfg, client: FuturesClient):
        self.cfg = cfg
        self.client = client
        self.strategy = make_strategy(cfg.strategy, cfg.stop_mode, cfg.stop_mult)
        self.last_atr = None

    def market(self, last_price: float | None = None, tick_open_ms: int | None = None):
        """Bands and entry-filter verdict from the band-interval candles.

        The current band candle is the one that holds the tick (opened at or
        before tick_open_ms), the same one the backtest uses. Right after a
        30m boundary Binance already lists the next candle; it is dropped so the
        just-finished candle is still treated as current. last_price replaces
        the current candle's close."""
        f = self.cfg.filters
        use_atr = needs_atr(self.cfg.stop_mode)
        limit = max(self.cfg.band_length, f.history + 1 if f.enabled else 0,
                    10 * self.cfg.atr_period + 1 if use_atr else 0) + 1
        limit = min(limit, 1500)
        rows = self.client.candles(self.cfg.symbol, self.cfg.band_interval, limit)
        if tick_open_ms is not None:
            rows = [r for r in rows if r[0] <= tick_open_ms]
        _, h, l, c = rows[-1]
        if last_price is not None:
            h, l, c = max(h, last_price), min(l, last_price), last_price
        closes = [r[3] for r in rows[-self.cfg.band_length:-1]] + [c]
        lb, mid, ub = bollinger(closes, self.cfg.band_k)
        verdict = ALLOW_ALL
        if f.enabled:
            closed = [r[1:] for r in rows[:-1]]
            verdict = EntryFilter.from_history(f, closed).check(h, l, c)
        if use_atr:  # ATR of closed candles, as in the backtest
            closed = rows[:-1]
            self.last_atr = atr([r[1] for r in closed], [r[2] for r in closed],
                                [r[3] for r in closed], self.cfg.atr_period)
        return lb, mid, ub, verdict

    def bands(self, last_price: float | None = None):
        return self.market(last_price)[:3]

    def on_tick(self, cp: float, tick_open_ms: int | None = None):
        lb, mid, ub, v = self.market(cp, tick_open_ms)
        st = self.strategy
        skips = st.skipped_long + st.skipped_short
        al, ash = v.allow_long, v.allow_short
        if needs_atr(st.stop_mode) and self.last_atr is None:
            al = ash = False  # can't place an ATR stop without an ATR
        orders = st.step(cp, ub, lb, al, ash, self.last_atr)
        if st.skipped_long + st.skipped_short > skips:
            log.info("Bounce skipped: entry filter did not confirm (%s)", v.text())
        log.info("price=%.6f lower=%.6f mid=%.6f upper=%.6f pos=%s %s",
                 cp, lb, mid, ub, self.strategy.position, v.text())
        for order in orders:
            log.info("ORDER %s %s %g (%s)", order.side, self.cfg.symbol,
                     self.cfg.quantity, order.reason)
            result = self.client.market_order(self.cfg.symbol, order.side,
                                              self.cfg.quantity, order.reduce_only)
            log.info("filled: orderId=%s status=%s", result.get("orderId"),
                     result.get("status"))
        if orders:
            time.sleep(1)
            actual = self.client.position_amount(self.cfg.symbol)
            want = expected_amount(self.strategy.position, self.cfg.quantity)
            if abs(actual - want) > 1e-9:
                raise RuntimeError(
                    f"Position on Binance is {actual}, bot expected {want}. "
                    "Stopping so you can check it by hand.")

    def on_message(self, ws, message):
        self.got_data = True
        k = json.loads(message).get("k", {})
        if not k.get("x"):  # only act when the candle has closed
            return
        try:
            self.on_tick(float(k["c"]), int(k["t"]))
        except (BinanceError, RuntimeError) as e:
            log.error("%s", e)
            log.error("Stopping the bot.")
            self.stopped_with_error = True
            ws.close()
        except Exception:
            log.exception("Unexpected error on tick; skipping it")

    def on_open(self, ws):
        self.got_data = False

        def watchdog():
            if not self.got_data and ws.keep_running:
                log.warning("No data from %s after %ds", ws.url, NO_DATA_TIMEOUT_S)
                ws.close()

        threading.Timer(NO_DATA_TIMEOUT_S, watchdog).start()

    def run(self):
        self.stopped_with_error = False
        stream = f"{self.cfg.symbol.lower()}@kline_{self.cfg.tick_interval}"
        urls = stream_urls(self.cfg.ws_url, stream)
        i = 0
        while not self.stopped_with_error:
            url = urls[i]
            log.info("Connecting to %s", url)
            self.got_data = False
            ws = websocket.WebSocketApp(
                url,
                on_open=self.on_open,
                on_message=self.on_message,
                on_error=lambda ws, e: log.warning("websocket error: %s", e),
                on_close=lambda ws, c, m: log.warning("websocket closed (%s %s)", c, m),
            )
            ws.run_forever(ping_interval=60, ping_timeout=20)
            if self.stopped_with_error:
                break
            if not self.got_data:
                i = (i + 1) % len(urls)  # this path gave nothing, try the other
            log.info("Reconnecting in 5 s")
            time.sleep(5)
        sys.exit(1)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--check", action="store_true",
                   help="check keys, balance and bands, place no orders")
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(),
                                  logging.FileHandler("bot.log")])
    cfg = load_config()
    log.info("Mode: %s  symbol=%s qty=%g leverage=%dx",
             "LIVE" if cfg.live else "DEMO", cfg.symbol, cfg.quantity, cfg.leverage)
    log.info("Entry filters: %s", cfg.filters.describe())
    log.info("Strategy: %s  stop: %s x%g%s", cfg.strategy, cfg.stop_mode,
             cfg.stop_mult,
             f" (ATR {cfg.atr_period})" if needs_atr(cfg.stop_mode) else "")
    client = FuturesClient(cfg.rest_url, cfg.api_key, cfg.api_secret)
    client.sync_time()

    usdt = [b for b in client.balance() if b["asset"] == "USDT"]
    log.info("USDT balance: %s", usdt[0]["balance"] if usdt else "none")
    position = client.position_amount(cfg.symbol)
    log.info("Open %s position: %g", cfg.symbol, position)

    max_lev = client.max_leverage(cfg.symbol)
    log.info("Max leverage for %s: %dx", cfg.symbol, max_lev)
    if cfg.leverage > max_lev:
        sys.exit(f"LEVERAGE={cfg.leverage} is above Binance's maximum of "
                 f"{max_lev}x for {cfg.symbol}. Lower it in .env.")

    bot = Bot(cfg, client)
    lb, mid, ub, v = bot.market()
    log.info("Bands on %s: lower=%.6f mid=%.6f upper=%.6f %s",
             cfg.band_interval, lb, mid, ub, v.text())
    if args.check:
        log.info("Check finished. Keys work; no orders placed.")
        return

    if position != 0:
        sys.exit("There is already an open position on this symbol. Close it "
                 "first: the bot can't tell which stage of the strategy it was in.")
    client.set_leverage(cfg.symbol, cfg.leverage)
    log.info("Leverage set to %dx", cfg.leverage)
    bot.run()


if __name__ == "__main__":
    main()
