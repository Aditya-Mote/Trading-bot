"""Run the bot: python -m bot.run          (trades, demo by default)
               python -m bot.run --check  (checks keys and prints bands, no orders)
"""

import argparse
import json
import logging
import sys
import time

import websocket

from .binance_client import BinanceError, FuturesClient
from .config import load_config
from .strategy import BandBounceStrategy, bollinger

log = logging.getLogger("bot")


def expected_amount(position: str, qty: float) -> float:
    return {"LONG": qty, "SHORT": -qty, "FLAT": 0.0}[position]


class Bot:
    def __init__(self, cfg, client: FuturesClient):
        self.cfg = cfg
        self.client = client
        self.strategy = BandBounceStrategy()

    def bands(self, last_price: float | None = None):
        closes = self.client.closes(self.cfg.symbol, self.cfg.band_interval,
                                    self.cfg.band_length)
        if last_price is not None:
            closes[-1] = last_price  # the newest band candle is still open
        return bollinger(closes, self.cfg.band_k)

    def on_tick(self, cp: float):
        lb, mid, ub = self.bands(cp)
        orders = self.strategy.step(cp, ub, lb)
        log.info("price=%.6f lower=%.6f mid=%.6f upper=%.6f pos=%s",
                 cp, lb, mid, ub, self.strategy.position)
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
        k = json.loads(message).get("k", {})
        if not k.get("x"):  # only act when the candle has closed
            return
        try:
            self.on_tick(float(k["c"]))
        except (BinanceError, RuntimeError) as e:
            log.error("%s", e)
            log.error("Stopping the bot.")
            ws.keep_running = False
            self.stopped_with_error = True
        except Exception:
            log.exception("Unexpected error on tick; skipping it")

    def run(self):
        self.stopped_with_error = False
        stream = f"{self.cfg.symbol.lower()}@kline_{self.cfg.tick_interval}"
        url = f"{self.cfg.ws_url}/ws/{stream}"
        while not self.stopped_with_error:
            log.info("Connecting to %s", url)
            ws = websocket.WebSocketApp(
                url,
                on_message=self.on_message,
                on_error=lambda ws, e: log.warning("websocket error: %s", e),
                on_close=lambda ws, c, m: log.warning("websocket closed (%s %s)", c, m),
            )
            ws.run_forever(ping_interval=60, ping_timeout=20)
            if not self.stopped_with_error:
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
    client = FuturesClient(cfg.rest_url, cfg.api_key, cfg.api_secret)
    client.sync_time()

    usdt = [b for b in client.balance() if b["asset"] == "USDT"]
    log.info("USDT balance: %s", usdt[0]["balance"] if usdt else "none")
    position = client.position_amount(cfg.symbol)
    log.info("Open %s position: %g", cfg.symbol, position)

    bot = Bot(cfg, client)
    lb, mid, ub = bot.bands()
    log.info("Bands on %s: lower=%.6f mid=%.6f upper=%.6f",
             cfg.band_interval, lb, mid, ub)
    if args.check:
        log.info("Check finished. Keys work; no orders placed.")
        return

    if position != 0:
        sys.exit("There is already an open position on this symbol. Close it "
                 "first: the bot can't tell which stage of the strategy it was in.")
    client.set_leverage(cfg.symbol, cfg.leverage)
    bot.run()


if __name__ == "__main__":
    main()
