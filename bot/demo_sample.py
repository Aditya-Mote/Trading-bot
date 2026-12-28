"""A made-up market and demo account, to show and test the report without Binance.

The coins move at random, so the results say nothing about the strategies.
"""

import json
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd

from .binance_client import Position
from .demo_data import PAGE, WEEK_MS, Store
from .portfolio import DAY_MS, HISTORY_FILE, STATE_FILE, STOP_PREFIX, parse_rules, plan_orders
from .safety import SHORT_STOP
from .signals import Market, blend

HOUR_MS = 3_600_000
MINUTE_MS = 60_000


class SampleExchange:
    """Answers the same read requests as Binance, for a market and an account made up here."""

    def __init__(self, days=480, coins=60, end="2026-06-30", seed=7, slippage=0.0003):
        rng = np.random.default_rng(seed)
        self.rng, self.slippage = rng, slippage
        names = ["BTCUSDT", "ETHUSDT"] + [f"COIN{i:02d}USDT" for i in range(1, coins - 1)]
        index = pd.date_range(end=end, periods=days, freq="D")
        market = rng.normal(0.0003, 0.02, (days, 1))
        steps = market + rng.normal(0, 0.03, (days, coins))
        self.close = pd.DataFrame(20 * np.exp(steps.cumsum(0)), index, names)
        self.volume = pd.DataFrame(rng.uniform(1, 2, (days, coins))
                                   * np.arange(coins, 0, -1) * 1e6, index, names)
        usual = rng.normal(1e-4, 4e-4, coins)
        self.funding = pd.DataFrame(usual + rng.normal(0, 1e-4, (days, coins)), index, names)
        self.wallet, self.held, self.entry = 5000.0, {}, {}
        self.fills, self.bookings, self.stops = [], [], []
        self.now = int(index[-1].timestamp() * 1000)

    # ----- what the report may ask -----
    def sync_time(self):
        pass

    def server_time(self):
        return self.now

    def exchange_info(self):
        lot = {"stepSize": "0.001", "minQty": "0.001", "maxQty": "1000000"}
        return {"symbols": [{
            "symbol": s, "status": "TRADING", "contractType": "PERPETUAL", "quoteAsset": "USDT",
            "underlyingType": "COIN", "filters": [
                {"filterType": "LOT_SIZE", **lot}, {"filterType": "MARKET_LOT_SIZE", **lot},
                {"filterType": "PRICE_FILTER", "tickSize": "0.0001"},
                {"filterType": "MIN_NOTIONAL", "notional": "5"}]} for s in self.close]}

    def mark(self, symbol, ms):
        """Prices move in a straight line from one daily close to the next."""
        day = pd.Timestamp(ms - ms % DAY_MS, unit="ms")
        after = self.close.at[day, symbol]
        before = self.close[symbol].get(day - pd.Timedelta(days=1), after)
        return before + (after - before) * (ms % DAY_MS) / DAY_MS

    def mark_prices(self):
        return {s: self.mark(s, self.now) for s in self.close}

    def klines(self, symbol, interval, limit):
        rows = [[int(t.timestamp() * 1000), 0, 0, 0, str(c), 0, 0, str(v)]
                for t, c, v in zip(self.close.index, self.close[symbol], self.volume[symbol])]
        return [r for r in rows if r[0] <= self.now][-limit:]

    def mark_klines(self, symbol, interval, start_ms, limit):
        step = {"1d": DAY_MS, "1m": MINUTE_MS}[interval]
        opens = range(start_ms, min(start_ms + limit * step, self.now + 1), step)
        return [[t, str(self.mark(symbol, t)), 0, 0,
                 str(self.mark(symbol, min(t + step - 1, self.now)))] for t in opens]

    def funding_history(self, symbol, start_ms, limit=PAGE):
        return [{"fundingTime": t, "fundingRate": str(rate)} for t, rate in (
            (int(day.timestamp() * 1000) + 8 * k * HOUR_MS, r / 3)
            for day, r in self.funding[symbol].items() for k in range(3))
            if start_ms <= t <= self.now][:limit]

    def positions(self):
        return {s: Position(q, self.entry[s], self.mark(s, self.now))
                for s, q in self.held.items() if q}

    def account(self):
        open_profit = sum(p.quantity * (p.mark - p.entry) for p in self.positions().values())
        return {"totalMarginBalance": str(self.wallet + open_profit)}

    def stop_orders(self):
        return self.stops

    def income(self, start_ms, end_ms):
        assert end_ms - start_ms <= WEEK_MS
        return [b for b in self.bookings if start_ms <= b["time"] <= end_ms][:PAGE]

    def user_trades(self, symbol, start_ms, end_ms):
        assert end_ms - start_ms <= WEEK_MS
        return [t for t in self.fills
                if t["symbol"] == symbol and start_ms <= t["time"] <= end_ms][:PAGE]

    # ----- what happens to the account -----
    def book(self, kind, amount, symbol="", trade_id=""):
        self.wallet += amount
        self.bookings.append({"symbol": symbol, "incomeType": kind, "income": f"{amount:.8f}",
                              "asset": "USDT", "time": self.now, "tranId": len(self.bookings) + 1,
                              "tradeId": str(trade_id)})

    def fill(self, symbol, quantity):
        self.now += 700
        side = 1 if quantity > 0 else -1
        price = self.mark(symbol, self.now) * (1 + side * self.rng.normal(self.slippage, 2e-4))
        held = self.held.get(symbol, 0.0)
        trade_id = len(self.fills) + 1
        self.fills.append({"symbol": symbol, "id": trade_id, "price": str(price),
                           "qty": str(abs(quantity)), "side": "BUY" if side > 0 else "SELL",
                           "time": self.now})
        if held * quantity < 0:
            closed = min(abs(quantity), abs(held)) * (1 if held > 0 else -1)
            self.book("REALIZED_PNL", closed * (price - self.entry[symbol]), symbol, trade_id)
        else:
            self.entry[symbol] = ((abs(held) * self.entry.get(symbol, 0) + abs(quantity) * price)
                                  / (abs(held) + abs(quantity)))
        self.book("COMMISSION", -abs(quantity) * price * 0.0005, symbol, trade_id)
        self.held[symbol] = round(held + quantity, 9)

    def pay_funding(self, day, hour):
        self.now = int(day.timestamp() * 1000) + hour * HOUR_MS
        for symbol, q in self.held.items():
            if q:
                rate = self.funding.at[day, symbol] / 3
                self.book("FUNDING_FEE", -q * self.mark(symbol, self.now) * rate, symbol)

    def trade_day(self, ms, weights, rules):
        self.now = ms
        for _ in range(2):      # the second pass opens positions that changed side
            for o in plan_orders(weights, float(self.account()["totalMarginBalance"]),
                                 {s: q for s, q in self.held.items() if q},
                                 self.mark_prices(), rules):
                self.fill(o.symbol, float(o.quantity))
        self.stops = [{"symbol": s, "algoId": n, "clientAlgoId": f"{STOP_PREFIX}{n}",
                       "side": "BUY", "triggerPrice": str(p.entry * (1 + SHORT_STOP))}
                      for n, (s, p) in enumerate(self.positions().items()) if p.quantity < 0]


def run_sample(folder: Path, run_days=30, missed=(12,), late=(19,), **settings) -> SampleExchange:
    """Trade the made-up market for a month and leave the files the bot would leave."""
    exchange = SampleExchange(**settings)
    weights = blend(Market(exchange.close, exchange.volume, exchange.funding))
    rules = parse_rules(exchange.exchange_info())
    lines = ["time_utc,equity,positions,long,short"]
    days = exchange.close.index[-run_days - 1:]
    for n, day in enumerate(days):
        exchange.pay_funding(day, 0)
        if n not in missed:
            hour = 9.5 if n == 0 or n in late else 5 / 60
            target = weights.loc[day - pd.Timedelta(days=1)]
            if hour > 8:
                exchange.pay_funding(day, 8)
            exchange.trade_day(int(day.timestamp() * 1000) + int(hour * HOUR_MS),
                               target[target.abs() > 1e-9].to_dict(), rules)
            values = [p.quantity * p.mark for p in exchange.positions().values()]
            lines.append(f"{pd.Timestamp(exchange.now, unit='ms'):%Y-%m-%d %H:%M},"
                         f"{float(exchange.account()['totalMarginBalance']):.2f},{len(values)},"
                         f"{sum(v for v in values if v > 0):.2f},"
                         f"{-sum(v for v in values if v < 0):.2f}")
        if day == days[-1]:
            exchange.now = max(exchange.now, int(day.timestamp() * 1000) + HOUR_MS)
            break
        for hour in (8, 16):
            if hour * HOUR_MS > exchange.now % DAY_MS:
                exchange.pay_funding(day, hour)
    (folder / HISTORY_FILE.name).write_text("\n".join(lines) + "\n", encoding="utf-8")
    (folder / STATE_FILE.name).write_text(json.dumps({"symbols": sorted(exchange.held)}),
                                          encoding="utf-8")
    (folder / "portfolio.log").write_text(
        f"{days[-1]:%Y-%m-%d} 09:10:02,113 WARNING Position check failed, trying again in 60 s: "
        "made-up example of a lost connection\n", encoding="utf-8")
    return exchange


def sample_report():
    from .demo_report import build_report

    with tempfile.TemporaryDirectory() as name:
        exchange = run_sample(Path(name))
        return build_report(exchange, exchange, Path(name), Store(), sample=True)
