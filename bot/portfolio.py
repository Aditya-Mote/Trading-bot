"""Trade the three-strategy portfolio once a day on Binance demo.

    python -m bot.portfolio --check   # show today's plan, place no orders
    python -m bot.portfolio --once    # trade today's plan, then exit
    python -m bot.portfolio           # keep running, trade daily after 00:00 UTC
    python -m bot.portfolio --close   # emergency stop: close everything, stay stopped
    python -m bot.portfolio --resume  # allow trading again after a stop

Signals come from Binance's real market, because demo prices and funding are not
realistic. Orders go to the demo account. The plan is worked out again from price
history on every run, so a missed day or a restart needs no repair. Between daily
runs the bot checks its positions every minute (see bot/safety.py for the limits).
"""

import argparse
import concurrent.futures as cf
import csv
import datetime as dt
import logging
import os
import sys
import time
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

import pandas as pd
import requests

from .binance_client import (FUNDING_PAGE, RECV_WINDOW_MS, BinanceError, FuturesClient,
                             Position, is_temporary, outcome_unknown)
from .config import LIVE_REST, load_config
from .safety import (MAX_DAILY_LOSS, MAX_DROP, SHORT_STOP, InstanceLock, State,
                     next_rebalance)
from .signals import MAJORS, REBALANCE_WEEKDAY, Market, combine, sleeves

log = logging.getLogger("portfolio")

ROOT = Path(__file__).resolve().parent.parent
STATE_FILE = ROOT / "portfolio_state.json"
HISTORY_FILE = ROOT / "portfolio_history.csv"
HALT_FILE = ROOT / "portfolio_halt.txt"   # while this exists the bot won't trade
LOCK_FILE = ROOT / "portfolio.lock"
MOVED_FILE = ROOT / "portfolio_moved.txt"  # left behind by bot.move_to_server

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
WATCH_S = 60               # how often positions are checked between daily runs
STOP_CHECK_S = 3600        # how often the stops held by Binance are checked
STOP_PREFIX = "pfstop-"
CLOSE_ATTEMPTS = 10        # rounds of closing that --close makes before giving up
CLOSE_RETRY_S = 20


# ---------- market data ----------
@dataclass(frozen=True)
class Rules:
    """Binance's order size limits for one coin."""
    step: Decimal
    min_qty: Decimal
    max_qty: Decimal
    min_notional: float
    tick: Decimal = Decimal("0.0001")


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
            min_notional=float(filters["MIN_NOTIONAL"]["notional"]),
            tick=Decimal(filters["PRICE_FILTER"]["tickSize"]))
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
    rebalance = close.index[close.index.day_of_week == REBALANCE_WEEKDAY][-1]
    member = draft.top().loc[rebalance]
    ranked = list(member.index[member])
    start = today - FUNDING_DAYS * DAY_MS

    def daily_funding(symbol):
        rows = page = data.funding_history(symbol, start)
        while len(page) == FUNDING_PAGE:    # coins that pay every 4 hours or more often
            page = data.funding_history(symbol, rows[-1]["fundingTime"] + 1)
            rows = rows + page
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
            # No rules means it is being delisted. Closing often still works then.
            if held and not weights.get(symbol):
                orders.append(Order(symbol, -held, reduce_only=True))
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
        change = max(-rule.max_qty, min(rule.max_qty, change))
        orders.append(Order(symbol, change, reduce_only=held * change < 0))
    return sorted(orders, key=lambda o: not o.reduce_only)


# ---------- trading ----------
def utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class PortfolioBot:
    def __init__(self, trade: FuturesClient, data: FuturesClient,
                 capital: float | None = None, folder: Path = ROOT, pause_s: float = 0.25):
        self.trade = trade
        self.data = data
        self.capital = capital
        self.state_file = folder / STATE_FILE.name
        self.history_file = folder / HISTORY_FILE.name
        self.halt_file = folder / HALT_FILE.name
        self.pause_s = pause_s
        self.state = State.load(self.state_file)
        self.over_limit = 0     # checks in a row that were past a loss limit
        self.stops_due = 0.0    # when to look at the stops held by Binance again

    # ----- what the bot holds -----
    def save(self) -> None:
        self.state.save(self.state_file)

    def own_positions(self) -> dict[str, Position]:
        """Open positions, leaving out any in a coin this bot never traded."""
        owned = set(self.state.symbols)
        return {s: p for s, p in self.trade.positions().items() if s in owned}

    def foreign_symbols(self) -> set[str]:
        return set(self.trade.positions()) - set(self.state.symbols)

    def refuse_foreign_positions(self) -> None:
        foreign = self.foreign_symbols()
        if foreign:
            raise SystemExit(
                "The account has positions this bot did not open: "
                f"{', '.join(sorted(foreign))}. Close them on Binance first, and "
                "don't run bot.run on the same account.")

    def equity(self) -> float:
        return float(self.trade.account()["totalMarginBalance"])

    def traded_capital(self, equity: float) -> float:
        return min(self.capital or float("inf"), equity)

    # ----- the daily plan -----
    def targets(self) -> dict[str, float]:
        """Today's weight per coin."""
        rules = parse_rules(self.trade.exchange_info())
        real = parse_rules(self.data.exchange_info())
        symbols = [s for s in real if s in rules and is_candidate(s)]
        log.info("Reading daily history for %d coins", len(symbols))
        market = load_market(self.data, symbols, self.data.server_time())
        parts = sleeves(market)
        for name, table in parts.items():
            part = table.iloc[-1]
            log.info("%-8s long %4.0f%%  short %4.0f%% of capital", name,
                     100 * part.clip(lower=0).sum(), -100 * part.clip(upper=0).sum())
        total = combine(parts).iloc[-1]
        weights = total[total.abs() > 1e-9].to_dict()

        # A coin that hit its stop sits out until the next weekly rebalance.
        last_day = f"{market.close.index[-1]:%Y-%m-%d}"
        blocked = {s for s, until in self.state.blocked.items() if last_day < until}
        for symbol in sorted(blocked & set(weights)):
            log.info("%s was stopped out and sits out until %s", symbol,
                     self.state.blocked[symbol])
        foreign = self.foreign_symbols() & set(weights)
        for symbol in sorted(foreign):
            log.warning("%s has a position this bot did not open; leaving it alone", symbol)
        return {s: w for s, w in weights.items() if s not in blocked | foreign}

    def plan(self, weights: dict[str, float], capital: float) -> list[Order]:
        held = {s: p.quantity for s, p in self.own_positions().items()}
        return plan_orders(weights, capital, held, self.trade.mark_prices(),
                           parse_rules(self.trade.exchange_info()))

    # ----- orders -----
    def execute(self, orders: list[Order]) -> bool:
        """Send the orders. Returns whether one failed for a reason that may pass."""
        temporary = unknown = False
        for order in orders:
            if not order.reduce_only:
                if self.halted():
                    log.warning("Stop requested: not opening anything else")
                    break
                # Saved before the order, so a crash can't leave a position the
                # bot does not recognise as its own.
                if order.symbol not in self.state.symbols:
                    self.state.symbols.append(order.symbol)
                    self.save()
                self.set_leverage(order.symbol)
            elif order.symbol in self.state.shorts:
                # If the bot is interrupted now, the next check must not take this
                # short for one that hit its stop. after_trading() lists it again.
                self.state.shorts.remove(order.symbol)
                self.save()
            try:
                self.trade.market_order(order.symbol, order.side, abs(order.quantity),
                                        order.reduce_only)
                log.info("%s %s %s%s", order.side, f"{abs(order.quantity):f}", order.symbol,
                         " (reduce)" if order.reduce_only else "")
            except (BinanceError, requests.RequestException) as e:
                log.warning("Order for %s failed: %s", order.symbol, e)
                temporary |= is_temporary(e)
                unknown |= outcome_unknown(e)
            time.sleep(self.pause_s)
        if unknown:
            # Such an order can still go through until it is too old for Binance to
            # accept. Wait that long, so the next look at the positions includes it.
            time.sleep(RECV_WINDOW_MS / 1000 + 1)
        return temporary

    def set_leverage(self, symbol: str) -> None:
        try:
            self.trade.set_leverage(symbol, LEVERAGE)
        except (BinanceError, requests.RequestException) as e:
            log.warning("Could not set leverage for %s: %s", symbol, e)

    def move_to(self, weights: dict[str, float], capital: float) -> bool:
        """Trade towards the weights, re-reading real positions between passes.

        The second pass opens flipped positions and retries failures. An order whose
        reply was lost is not sent twice, because each pass starts from what is held.
        Returns False if it is worth trying again in a few minutes."""
        for _ in range(3):
            orders = self.plan(weights, capital)
            if not orders:
                return True
            temporary = self.execute(orders)
            time.sleep(4 * self.pause_s)
        left = [o.symbol for o in self.plan(weights, capital)]
        if left:
            log.warning("Not at target after 3 passes: %s", ", ".join(left))
        return not (left and temporary)

    def close_all(self) -> bool:
        """Returns whether every position and stop is gone."""
        self.move_to({}, 0.0)
        return self.after_trading() and not self.own_positions()

    def close_for_good(self) -> None:
        """Keep closing until nothing is left, even if Binance is hard to reach."""
        for attempt in range(CLOSE_ATTEMPTS):
            if attempt:
                log.info("Not everything is closed yet, trying again in %d s", CLOSE_RETRY_S)
                time.sleep(CLOSE_RETRY_S)
            try:
                self.trade.sync_time()
                if self.close_all():
                    return
            except (BinanceError, requests.RequestException) as e:
                log.warning("Closing was interrupted: %s", e)
        try:
            left = ", ".join(sorted(self.own_positions())) or "some stop orders"
        except (BinanceError, requests.RequestException):
            left = "unknown, because Binance can't be reached"
        raise SystemExit(f"NOT everything is closed. Still open: {left}. The bot will not open "
                         "anything new. Run --close again, or close them on Binance.")

    def after_trading(self) -> bool:
        """Note which shorts are meant to be open and line the stops up with them."""
        positions = self.own_positions()
        self.state.shorts = sorted(s for s, p in positions.items() if p.quantity < 0)
        self.save()
        return self.place_stops(positions)

    # ----- stops on shorts -----
    def place_stops(self, positions: dict[str, Position]) -> bool:
        """Keep one stop on Binance per short. It works even if this computer is off.

        Returns whether the stops are now as they should be."""
        self.stops_due = time.monotonic() + STOP_CHECK_S
        failed, temporary = [], False
        rules = parse_rules(self.trade.exchange_info())
        wanted = {}
        for symbol, p in positions.items():
            if p.quantity < 0 and symbol in rules:
                tick = rules[symbol].tick
                price = Decimal(str(p.entry * (1 + SHORT_STOP)))
                wanted[symbol] = (price / tick).to_integral_value(ROUND_DOWN) * tick
        try:
            current = [o for o in self.trade.stop_orders()
                       if o["clientAlgoId"].startswith(STOP_PREFIX)]
        except (BinanceError, requests.RequestException) as e:
            log.warning("Could not read the stops on Binance: %s", e)
            if is_temporary(e):
                self.stops_due = time.monotonic() + RETRY_S
            return False
        for o in current:
            symbol = o["symbol"]
            if symbol in wanted and Decimal(o["triggerPrice"]) == wanted[symbol]:
                del wanted[symbol]      # already in place
                continue
            try:
                self.trade.cancel_stop(o["algoId"])
            except (BinanceError, requests.RequestException) as e:
                log.warning("Could not cancel the old stop on %s: %s", symbol, e)
                temporary |= is_temporary(e)
        for n, (symbol, price) in enumerate(sorted(wanted.items())):
            try:
                self.trade.place_close_stop(symbol, "BUY", f"{price:f}",
                                            f"{STOP_PREFIX}{time.time_ns() // 1_000_000}-{n}")
            except (BinanceError, requests.RequestException) as e:
                failed.append(symbol)
                log.warning("Could not place the stop on %s: %s", symbol, e)
                temporary |= is_temporary(e)
            time.sleep(self.pause_s)
        if wanted:
            log.info("Placed %d stops on Binance", len(wanted) - len(failed))
        if failed:
            log.warning("%d shorts have no stop on Binance. They are only protected while "
                        "this bot is running.", len(failed))
        if temporary:
            self.stops_due = time.monotonic() + RETRY_S
        return not failed and not temporary

    def block(self, symbol: str) -> None:
        self.state.blocked[symbol] = next_rebalance(utc_now().date(), REBALANCE_WEEKDAY)
        if symbol in self.state.shorts:
            self.state.shorts.remove(symbol)
        self.save()

    def check_shorts(self, positions: dict[str, Position]) -> None:
        for symbol in list(self.state.shorts):
            if symbol not in positions or positions[symbol].quantity >= 0:
                log.warning("The short on %s was closed by its stop", symbol)
                self.block(symbol)
        for symbol, p in positions.items():
            if p.quantity < 0 and p.mark >= p.entry * (1 + SHORT_STOP):
                log.warning("%s rose %.0f%% above its short entry; closing it", symbol,
                            100 * (p.mark / p.entry - 1))
                try:
                    self.trade.market_order(symbol, "BUY", Decimal(str(abs(p.quantity))),
                                            reduce_only=True)
                except (BinanceError, requests.RequestException) as e:
                    # The position is still open, so the next check tries again.
                    log.warning("Could not close the short on %s: %s", symbol, e)
                    continue
                self.block(symbol)

    # ----- loss limits and the emergency stop -----
    def halted(self) -> bool:
        return self.halt_file.is_file()

    def halt(self, reason: str) -> None:
        self.halt_file.write_text(f"{utc_now():%Y-%m-%d %H:%M} UTC: {reason}\n",
                                  encoding="utf-8")

    def resume(self) -> None:
        self.halt_file.unlink(missing_ok=True)
        self.state.day = self.state.paused_day = ""
        self.state.peak_equity = 0.0
        self.save()

    def paused(self) -> bool:
        return self.state.paused_day == utc_now().date().isoformat()

    def check_losses(self, equity: float) -> None:
        """Pause for the day, or halt, when losses pass a limit.

        It takes two checks in a row, so one odd price can't close everything."""
        state, today = self.state, utc_now().date().isoformat()
        if state.day != today:
            state.day, state.day_equity = today, equity
            state.peak_equity = max(state.peak_equity, equity)
            self.save()
        day_loss = (state.day_equity - equity) / self.traded_capital(state.day_equity)
        drop = (state.peak_equity - equity) / self.traded_capital(state.peak_equity)
        if day_loss < MAX_DAILY_LOSS and drop < MAX_DROP:
            self.over_limit = 0
            return
        self.over_limit += 1
        if self.over_limit < 2:
            return
        if drop >= MAX_DROP:
            log.error("Down %.1f%% from the best balance. Closing everything.", 100 * drop)
            self.halt(f"down {drop:.1%} from the best balance")
        elif not self.paused():
            log.error("Down %.1f%% today. Closing everything until tomorrow's run.",
                      100 * day_loss)
            state.paused_day = today
            self.save()

    # ----- running -----
    def watch(self) -> None:
        """One check of the open positions."""
        self.check_losses(self.equity())
        positions = self.own_positions()
        if self.halted() or self.paused():
            if positions:
                self.close_all()
            return
        self.check_shorts(positions)
        if time.monotonic() >= self.stops_due:
            self.trade.sync_time()
            self.place_stops(self.own_positions())

    def run_day(self) -> None:
        if self.paused():
            log.info("The daily loss limit was hit today; trading resumes tomorrow")
            return
        self.check_shorts(self.own_positions())   # a stop may have fired while off
        weights = self.targets()
        blocked = dict(self.state.blocked)
        self.check_shorts(self.own_positions())   # or while the plan was being made
        weights = {s: w for s, w in weights.items()
                   if self.state.blocked.get(s) == blocked.get(s)}
        equity = self.equity()
        self.check_losses(equity)
        if self.halted() or self.paused():
            return      # just hit a loss limit; the next watch() closes everything
        try:
            finished = self.move_to(weights, self.traded_capital(equity))
        finally:
            self.after_trading()
        if not finished:
            raise RuntimeError("some orders did not get through")
        self.record()

    def record(self) -> None:
        equity = self.equity()
        values = [p.quantity * p.mark for p in self.own_positions().values()]
        longs = sum(v for v in values if v > 0)
        shorts = -sum(v for v in values if v < 0)
        log.info("Equity %.2f USDT, %d positions, long %.2f, short %.2f",
                 equity, len(values), longs, shorts)
        new = not self.history_file.is_file()
        try:
            with self.history_file.open("a", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                if new:
                    writer.writerow(["time_utc", "equity", "positions", "long", "short"])
                writer.writerow([f"{utc_now():%Y-%m-%d %H:%M}", f"{equity:.2f}",
                                 len(values), f"{longs:.2f}", f"{shorts:.2f}"])
        except OSError as e:    # Excel locks a file that it has open
            log.warning("Could not add today's line to %s: %s", self.history_file.name, e)

    def show_plan(self) -> None:
        weights = self.targets()
        equity = self.equity()
        capital = self.traded_capital(equity)
        prices = self.trade.mark_prices()
        orders = self.plan(weights, capital)
        log.info("Equity %.2f USDT, trading with %.2f", equity, capital)
        for o in orders:
            log.info("would %-4s %-16s %10.2f USDT", o.side, o.symbol,
                     abs(float(o.quantity)) * prices[o.symbol])
        log.info("%d orders planned, none placed", len(orders))
        stops = [o for o in self.trade.stop_orders()
                 if o["clientAlgoId"].startswith(STOP_PREFIX)]
        log.info("%d stops held by Binance", len(stops))

    def step(self, next_run: dt.datetime) -> dt.datetime:
        """One pass of the main loop. Returns when the next daily run is due.

        No error here may end the bot, because open positions still need watching."""
        try:
            self.watch()
            if self.halted() and not self.own_positions():
                self.after_trading()    # clear leftover stops
                raise SystemExit("Stopped, with every position closed. To trade again, run "
                                 "python -m bot.portfolio --resume and start the bot.")
        except Exception as e:
            log.warning("Position check failed, trying again in %d s: %s", WATCH_S, e)
        if self.halted() or utc_now() < next_run:
            return next_run
        try:
            self.trade.sync_time()
            self.run_day()
        except Exception as e:
            log.warning("Today's run failed, retrying in %d s: %s", RETRY_S, e,
                        exc_info=not isinstance(e, (BinanceError, requests.RequestException)))
            return utc_now() + dt.timedelta(seconds=RETRY_S)
        now = utc_now()
        next_run = now + dt.timedelta(seconds=seconds_to_next_run(now))
        log.info("Next run at %s UTC. Checking positions every %d s until then.",
                 f"{next_run:%Y-%m-%d %H:%M}", WATCH_S)
        return next_run

    def run_forever(self) -> None:
        next_run = utc_now()
        while True:
            next_run = self.step(next_run)
            time.sleep(WATCH_S)


def seconds_to_next_run(now: dt.datetime) -> float:
    run = now.replace(hour=0, minute=START_MINUTE, second=0, microsecond=0)
    if run <= now:
        run += dt.timedelta(days=1)
    return (run - now).total_seconds()


def connect(bot: PortfolioBot, keep_trying: bool) -> None:
    """Check that the account is ready for the bot, waiting for the internet if asked."""
    while True:
        try:
            bot.trade.sync_time()
            if bot.trade.hedge_mode():
                raise SystemExit("Switch the demo account to one-way position mode first "
                                 "(futures page, Preferences, Position Mode).")
            bot.refuse_foreign_positions()
            if bot.equity() <= 0:
                raise SystemExit("The demo account has no USDT. Add some on the Binance demo "
                                 "page, then start the bot again.")
            return
        except (BinanceError, requests.RequestException) as e:
            if not (keep_trying and is_temporary(e)):
                raise SystemExit(f"Could not connect to the demo account: {e}")
            log.warning("Can't reach Binance, trying again in %d s: %s", WATCH_S, e)
        time.sleep(WATCH_S)


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="show the plan, place no orders")
    mode.add_argument("--once", action="store_true", help="trade today's plan and exit")
    mode.add_argument("--close", action="store_true",
                      help="close every position and stay stopped until --resume")
    mode.add_argument("--resume", action="store_true", help="allow trading again after a stop")
    args = p.parse_args()
    if MOVED_FILE.is_file():
        # Even --close must not run here: this copy no longer knows what is open.
        raise SystemExit(MOVED_FILE.read_text(encoding="utf-8").strip())

    # Some coin names use Chinese characters, which a Windows console may not print.
    sys.stderr.reconfigure(errors="backslashreplace")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(),
                                  logging.FileHandler(ROOT / "portfolio.log", encoding="utf-8")])
    cfg = load_config()
    if cfg.live:
        raise SystemExit("The portfolio bot is demo only for now. Set BINANCE_LIVE=false in .env.")
    capital = float(os.environ.get("PORTFOLIO_CAPITAL") or 0) or None

    trade = FuturesClient(cfg.rest_url, cfg.api_key, cfg.api_secret)
    bot = PortfolioBot(trade, FuturesClient(LIVE_REST), capital, folder=ROOT)
    if args.close:
        bot.halt("closed by hand")   # first, so a bot in another window stops opening
        bot.state = State.load(bot.state_file)  # that bot may have just saved a new coin
        bot.close_for_good()
        log.info("Everything is closed and trading is stopped. Run --resume to allow it again.")
        try:
            bot.record()
        except (BinanceError, requests.RequestException) as e:
            log.warning("Could not read the final balance: %s", e)
        return

    lock = None if args.check else InstanceLock(LOCK_FILE)  # held until the bot exits
    if args.resume:
        bot.resume()
        log.info("Trading is allowed again. Start the bot with: python -m bot.portfolio")
        return
    if bot.halted():
        reason = bot.halt_file.read_text(encoding="utf-8").strip()
        log.warning("Trading is stopped (%s). Use --resume to allow it again.", reason)
    connect(bot, keep_trying=not (args.check or args.once))
    if args.check:
        bot.show_plan()
    elif args.once:
        if not bot.halted():
            bot.run_day()
    else:
        try:
            bot.run_forever()
        except KeyboardInterrupt:
            log.info("Bot stopped. Positions stay open; use --close to close them.")


if __name__ == "__main__":
    main()
