"""Trade the three-strategy portfolio once a day on Binance demo.

    python -m bot.portfolio --check   # show today's plan, place no orders
    python -m bot.portfolio --once    # trade today's plan, then exit
    python -m bot.portfolio           # keep running, trade daily after 00:00 UTC
    python -m bot.portfolio --close   # close everything this bot opened

Signals come from Binance's real market, because demo prices and funding are not
realistic. Orders go to the demo account. The plan is worked out again from price
history on every run, so a missed day or a restart needs no repair.
"""

import argparse
import concurrent.futures as cf
import csv
import datetime as dt
import json
import logging
import os
import time
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

import pandas as pd
import requests

from .binance_client import BinanceError, FuturesClient
from .config import LIVE_REST, load_config
from .signals import MAJORS, REBALANCE_WEEKDAY, Market, sleeves

log = logging.getLogger("portfolio")

ROOT = Path(__file__).resolve().parent.parent
STATE_FILE = ROOT / "portfolio_state.json"
HISTORY_FILE = ROOT / "portfolio_history.csv"

DAY_MS = 86_400_000
HISTORY_DAYS = 200         # enough for monthly coin selection plus every lookback
TREND_HISTORY_DAYS = 1400  # the trailing stops need a long run-up
FUNDING_DAYS = 40
MAX_MISSING = 0.05         # share of coins that may lack yesterday's candle
WORKERS = 8
LEVERAGE = 5               # only sets the margin set aside; position size ignores it
DRIFT_BAND = 0.2           # leave a position alone while it is within 20% of target
START_MINUTE = 5           # minutes after 00:00 UTC, so the daily candles are final
RETRY_S = 300


# ---------- market data ----------
@dataclass(frozen=True)
class Rules:
    """Binance's order size limits for one coin."""
    step: Decimal
    min_qty: Decimal
    max_qty: Decimal
    min_notional: float


def parse_rules(info: dict) -> dict[str, Rules]:
    """Order rules for every crypto perpetual open for trading in USDT."""
    rules = {}
    for s in info["symbols"]:
        if (s["status"] != "TRADING" or s["contractType"] != "PERPETUAL"
                or s["quoteAsset"] != "USDT" or s["underlyingType"] != "COIN"):
            continue
        filters = {f["filterType"]: f for f in s["filters"]}
        lot = filters["LOT_SIZE"]
        market = filters.get("MARKET_LOT_SIZE", lot)
        rules[s["symbol"]] = Rules(
            step=max(Decimal(lot["stepSize"]), Decimal(market["stepSize"])),
            min_qty=max(Decimal(lot["minQty"]), Decimal(market["minQty"])),
            max_qty=min(Decimal(lot["maxQty"]), Decimal(market["maxQty"])),
            min_notional=float(filters["MIN_NOTIONAL"]["notional"]))
    return rules


STABLECOINS = {"USDC", "BUSD", "TUSD", "FDUSD", "USDE", "USD1", "DAI", "PYUSD"}
METAL_TOKENS = {"PAXG", "XAUT"}


def is_candidate(symbol: str) -> bool:
    return symbol.removesuffix("USDT") not in STABLECOINS | METAL_TOKENS


def load_market(data: FuturesClient, symbols: list[str], now_ms: int) -> Market:
    """Daily history up to the last finished UTC day."""
    today = now_ms - now_ms % DAY_MS

    def candles(symbol):
        days = TREND_HISTORY_DAYS if symbol in MAJORS else HISTORY_DAYS
        rows = data.klines(symbol, "1d", days + 1)
        return [r for r in rows if r[0] < today]

    close, volume = {}, {}
    with cf.ThreadPoolExecutor(WORKERS) as pool:
        for symbol, rows in zip(symbols, pool.map(candles, symbols)):
            if rows:
                index = pd.to_datetime([r[0] for r in rows], unit="ms")
                close[symbol] = pd.Series([float(r[4]) for r in rows], index)
                volume[symbol] = pd.Series([float(r[7]) for r in rows], index)
    close = pd.DataFrame(close).sort_index().asfreq("D")
    volume = pd.DataFrame(volume)

    yesterday = pd.Timestamp(today - DAY_MS, unit="ms")
    if close.index[-1] != yesterday:
        raise RuntimeError(f"Binance has no candles for {yesterday:%Y-%m-%d} yet")
    missing = close.columns[close.iloc[-1].isna()]
    if len(missing) > MAX_MISSING * len(symbols) or set(missing) & set(MAJORS):
        raise RuntimeError(f"{len(missing)} coins have no candle for {yesterday:%Y-%m-%d} yet")

    # Funding is slow to download, so fetch it only for the coins being ranked.
    draft = Market(close, volume, pd.DataFrame(index=close.index))
    rebalance = close.index[close.index.dayofweek == REBALANCE_WEEKDAY][-1]
    member = draft.top().loc[rebalance]
    ranked = list(member.index[member])
    start = today - FUNDING_DAYS * DAY_MS

    def daily_funding(symbol):
        rows = data.funding_history(symbol, start)
        # Some coins pay hourly, which can overflow one page.
        while len(rows) % 1000 == 0 and rows:
            more = data.funding_history(symbol, rows[-1]["fundingTime"] + 1)
            if not more:
                break
            rows += more
        index = pd.to_datetime([r["fundingTime"] for r in rows], unit="ms")
        rates = pd.Series([float(r["fundingRate"]) for r in rows], index)
        return rates.groupby(rates.index.floor("D")).sum()

    with cf.ThreadPoolExecutor(WORKERS) as pool:
        funding = pd.DataFrame(dict(zip(ranked, pool.map(daily_funding, ranked))))
    return Market(close, volume, funding)


# ---------- planning ----------
@dataclass(frozen=True)
class Order:
    symbol: str
    quantity: Decimal      # signed: >0 buys, <0 sells
    reduce_only: bool

    @property
    def side(self) -> str:
        return "BUY" if self.quantity > 0 else "SELL"


def round_quantity(quantity: float, rule: Rules) -> Decimal:
    """Round towards zero to a size Binance accepts, or 0 if it is too small."""
    size = Decimal(str(abs(quantity)))
    size = min((size / rule.step).to_integral_value(ROUND_DOWN) * rule.step, rule.max_qty)
    if size < rule.min_qty:
        return Decimal(0)
    return size if quantity > 0 else -size


def plan_orders(weights: dict[str, float], capital: float, positions: dict[str, float],
                prices: dict[str, float], rules: dict[str, Rules]) -> list[Order]:
    """Orders that move the current positions to the target weights.

    Closing orders come first, which frees margin for the opening ones."""
    orders = []
    for symbol in sorted(set(weights) | set(positions)):
        held = Decimal(str(positions.get(symbol, 0)))
        rule, price = rules.get(symbol), prices.get(symbol)
        if rule is None or not price:
            if held:
                log.warning("%s is no longer tradable here; close it by hand", symbol)
            continue
        target = round_quantity(weights.get(symbol, 0) * capital / price, rule)
        if abs(float(target)) * price < rule.min_notional:
            target = Decimal(0)
        change = target - held
        if change == 0:
            continue
        same_side = held * target > 0
        if same_side:
            if abs(change) <= Decimal(str(DRIFT_BAND)) * abs(target):
                continue
            change = round_quantity(float(change), rule)
            if change == 0 or abs(float(change)) * price < rule.min_notional:
                continue
        elif held and target:
            # Close first; the next pass opens the other side.
            change = -held
        orders.append(Order(symbol, change, reduce_only=held * change < 0))
    return sorted(orders, key=lambda o: not o.reduce_only)


# ---------- trading ----------
class PortfolioBot:
    def __init__(self, trade: FuturesClient, data: FuturesClient,
                 capital: float | None = None, state_file: Path = STATE_FILE,
                 history_file: Path = HISTORY_FILE, pause_s: float = 0.25):
        self.trade = trade
        self.data = data
        self.capital = capital
        self.state_file = state_file
        self.history_file = history_file
        self.pause_s = pause_s

    # Coins this bot has traded. Written before each order, so a crash can't
    # leave a position the bot does not recognise as its own.
    def load_owned(self) -> set[str]:
        if not self.state_file.is_file():
            return set()
        return set(json.loads(self.state_file.read_text())["symbols"])

    def save_owned(self, owned: set[str]) -> None:
        temporary = self.state_file.with_suffix(".tmp")
        temporary.write_text(json.dumps({"symbols": sorted(owned)}))
        os.replace(temporary, self.state_file)

    def own_positions(self) -> dict[str, float]:
        positions = self.trade.positions()
        foreign = set(positions) - self.load_owned()
        if foreign:
            raise SystemExit(
                "The account has positions this bot did not open: "
                f"{', '.join(sorted(foreign))}. Close them on Binance first, and "
                "don't run bot.run on the same account.")
        return positions

    def targets(self) -> dict[str, float]:
        """Today's weight per coin."""
        rules = parse_rules(self.trade.exchange_info())
        real = parse_rules(self.data.exchange_info())
        symbols = [s for s in real if s in rules and is_candidate(s)]
        log.info("Reading daily history for %d coins", len(symbols))
        market = load_market(self.data, symbols, self.data.server_time())
        parts = {name: table.iloc[-1] for name, table in sleeves(market).items()}
        for name, part in parts.items():
            log.info("%-8s long %4.0f%%  short %4.0f%% of capital", name,
                     100 * part.clip(lower=0).sum(), -100 * part.clip(upper=0).sum())
        total = sum(parts.values())
        return total[total.abs() > 1e-9].to_dict()

    def equity(self) -> float:
        return float(self.trade.account()["totalMarginBalance"])

    def plan(self, weights, capital):
        return plan_orders(weights, capital, self.own_positions(),
                           self.trade.mark_prices(), parse_rules(self.trade.exchange_info()))

    def execute(self, orders: list[Order]) -> int:
        """Place the orders and return how many failed."""
        owned = self.load_owned()
        failed = 0
        for order in orders:
            if order.symbol not in owned:
                owned.add(order.symbol)
                self.save_owned(owned)
            if not order.reduce_only:
                self.set_leverage(order.symbol)
            try:
                self.trade.market_order(order.symbol, order.side, abs(order.quantity),
                                        order.reduce_only)
                log.info("%s %s %s%s", order.side, f"{abs(order.quantity):f}", order.symbol,
                         " (reduce)" if order.reduce_only else "")
            except (BinanceError, requests.RequestException) as e:
                failed += 1
                log.warning("Order for %s failed: %s", order.symbol, e)
            time.sleep(self.pause_s)
        return failed

    def set_leverage(self, symbol: str) -> None:
        try:
            self.trade.set_leverage(symbol, LEVERAGE)
        except (BinanceError, requests.RequestException) as e:
            log.warning("Could not set leverage for %s: %s", symbol, e)

    def move_to(self, weights: dict[str, float], capital: float) -> None:
        """Trade towards the weights, re-reading real positions between passes.

        The second pass opens flipped positions and retries failures. An order whose
        reply was lost is not sent twice, because each pass starts from what is held."""
        for _ in range(3):
            orders = self.plan(weights, capital)
            if not orders:
                return
            self.execute(orders)
            time.sleep(4 * self.pause_s)
        left = [o.symbol for o in self.plan(weights, capital)]
        if left:
            log.warning("Not at target after 3 passes: %s", ", ".join(left))

    def run_day(self) -> None:
        self.own_positions()   # refuse early, before the slow download
        weights = self.targets()
        capital = min(self.capital or float("inf"), self.equity())
        self.move_to(weights, capital)
        self.record()

    def record(self) -> None:
        equity, prices = self.equity(), self.trade.mark_prices()
        values = [q * prices[s] for s, q in self.own_positions().items()]
        longs = sum(v for v in values if v > 0)
        shorts = -sum(v for v in values if v < 0)
        log.info("Equity %.2f USDT, %d positions, long %.2f, short %.2f",
                 equity, len(values), longs, shorts)
        new = not self.history_file.is_file()
        with self.history_file.open("a", newline="") as f:
            writer = csv.writer(f)
            if new:
                writer.writerow(["time_utc", "equity", "positions", "long", "short"])
            writer.writerow([f"{dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M}",
                             f"{equity:.2f}", len(values), f"{longs:.2f}", f"{shorts:.2f}"])

    def show_plan(self) -> None:
        weights = self.targets()
        capital = min(self.capital or float("inf"), self.equity())
        prices = self.trade.mark_prices()
        orders = self.plan(weights, capital)
        log.info("Equity %.2f USDT, trading with %.2f", self.equity(), capital)
        for o in orders:
            log.info("would %-4s %-16s %10.2f USDT", o.side, o.symbol,
                     abs(float(o.quantity)) * prices[o.symbol])
        log.info("%d orders planned, none placed", len(orders))

    def run_forever(self) -> None:
        while True:
            try:
                self.trade.sync_time()
                self.run_day()
            except (BinanceError, requests.RequestException, RuntimeError) as e:
                log.warning("Today's run failed, retrying in %d s: %s", RETRY_S, e)
                time.sleep(RETRY_S)
                continue
            wait = seconds_to_next_run(dt.datetime.now(dt.timezone.utc))
            log.info("Next run in %.1f hours", wait / 3600)
            time.sleep(wait)


def seconds_to_next_run(now: dt.datetime) -> float:
    run = now.replace(hour=0, minute=START_MINUTE, second=0, microsecond=0)
    if run <= now:
        run += dt.timedelta(days=1)
    return (run - now).total_seconds()


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="show the plan, place no orders")
    mode.add_argument("--once", action="store_true", help="trade today's plan and exit")
    mode.add_argument("--close", action="store_true", help="close every position and exit")
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(),
                                  logging.FileHandler(ROOT / "portfolio.log")])
    cfg = load_config()
    if cfg.live:
        raise SystemExit("The portfolio bot is demo only for now. Set BINANCE_LIVE=false in .env.")
    capital = float(os.environ.get("PORTFOLIO_CAPITAL") or 0) or None

    trade = FuturesClient(cfg.rest_url, cfg.api_key, cfg.api_secret)
    bot = PortfolioBot(trade, FuturesClient(LIVE_REST), capital)
    trade.sync_time()
    if trade.hedge_mode():
        raise SystemExit("Switch the demo account to one-way position mode first "
                         "(futures page, Preferences, Position Mode).")
    if args.check:
        bot.show_plan()
    elif args.close:
        bot.move_to({}, 0.0)
        bot.record()
    elif args.once:
        bot.run_day()
    else:
        bot.run_forever()


if __name__ == "__main__":
    main()
