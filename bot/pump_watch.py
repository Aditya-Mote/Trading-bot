"""Watch Binance futures for pumped coins and record pretend shorts. Never places an order.

    python -m bot.pump_watch            # watch; leave the window open
    python -m bot.pump_watch --check    # test the connection, list today's pumped coins, stop
    python -m bot.pump_watch --score    # show the scoreboard
    python -m bot.pump_watch --export   # write pump_trades.csv and pump_books.csv for Excel

It reads public market data only and needs no API key. While it runs you can type:

    y 12         you would short coin number 12 now        n 12   you would not
    short PEPE   you would short a coin it has not flagged
    list         coins being watched and open pretend trades
    score        the scoreboard                            quit   stop watching

A yes and a no both start a pretend short at that moment, so later the scoreboard can
show whether the coins you picked did better than the ones you turned down. If the
computer was off, up to about four days are filled in from Binance's price history, but
order books are not.
"""

import argparse
import concurrent.futures as cf
import datetime as dt
import logging
import queue
import sys
import threading
import time
from pathlib import Path

import requests

from . import pump_rules as rules
from .binance_client import BinanceError, FuturesClient
from .config import LIVE_REST
from .portfolio import is_candidate, parse_rules
from .pump_rules import BAR_MS, MINUTE_MS, Candles, Exit
from .pump_score import NAMES, scoreboard
from .pump_store import NO, OWN, YES, YOURS, Store
from .safety import InstanceLock

ROOT = Path(__file__).resolve().parent.parent
DB_FILE = ROOT / "pump_watch.db"
LOCK_FILE = ROOT / "pump_watch.lock"

BET = 100                          # USDT put into each pretend trade
KEEP_BARS = 1500                   # five-minute candles per coin, about five days
FOLLOW_BARS = rules.WAIT_RED + rules.WAIT_ENTRY + rules.HOUR   # how long a pump is watched
SCREEN_AFTER_MS = 12 * 3_600_000   # after a longer break, look through every coin's history
SCREEN_HOURS = 99
FRESH_MS = 150_000                 # a signal older than this is filled in from history
SETTLE_S = 5                       # wait after a candle closes, so that it is final
WEIGHT_PER_MINUTE = 1200           # half of Binance's limit, shared with the trading bot
MAX_BOOKS = 20                     # order books recorded per round
RETRY_S = 30


def kline_weight(limit: int) -> int:
    return 1 if limit < 100 else 2 if limit < 500 else 5 if limit <= 1000 else 10


def clock(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000).strftime("%d %b %H:%M")


def price_text(price: float) -> str:
    return f"{price:.5g}" if price < 10_000 else f"{price:.0f}"


def chart(symbol: str) -> str:
    return f"https://www.binance.com/en/futures/{symbol}"


class Watcher:
    def __init__(self, data: FuturesClient, store: Store, say=print,
                 clock_s=time.time, sleep=time.sleep):
        self.data, self.store, self.say = data, store, say
        self.clock_s, self.sleep = clock_s, sleep
        self.symbols: set[str] = set()
        self.candles: dict[str, Candles] = {}
        self.minute, self.used = 0, 0

    # ---------- Binance ----------
    def now(self) -> int:
        return int(self.clock_s() * 1000) + self.data.time_offset_ms

    def connect(self) -> None:
        self.data.sync_time()
        self.symbols = {s for s in parse_rules(self.data.exchange_info()) if is_candidate(s)}

    def spend(self, weight: int) -> None:
        """Keep well inside Binance's request limit."""
        minute = int(self.clock_s() // 60)
        if minute != self.minute:
            self.minute, self.used = minute, 0
        elif self.used + weight > WEIGHT_PER_MINUTE:
            self.sleep(60 - self.clock_s() % 60 + 1)
            self.minute, self.used = int(self.clock_s() // 60), 0
        self.used += weight

    def klines(self, symbol: str, interval: str, size_ms: int, start_ms: int) -> list:
        """Finished candles from start_ms on, or [] for a coin Binance has removed."""
        rows = []
        while (missing := (self.now() - start_ms) // size_ms) > 0:
            limit = min(missing + 1, 1500)
            self.spend(kline_weight(limit))
            try:
                page = self.data.klines(symbol, interval, limit, start_ms=start_ms)
            except BinanceError as e:
                if e.status != 400:
                    raise
                return rows
            page = [r for r in page if r[0] + size_ms <= self.now()]
            if not page:
                break
            rows += page
            start_ms = page[-1][0] + size_ms
        return rows

    def book(self, symbol: str, keep_levels: bool) -> tuple[dict, int, dict]:
        """Record the order book. Returns (summary, its id in the store, raw levels)."""
        self.spend(20)
        depth = self.data.depth(symbol, rules.DEPTH_LEVELS)
        summary = rules.summarize_book(depth)
        saved = self.store.add_book(symbol, self.now(), summary, depth if keep_levels else None)
        return summary, saved, depth

    # ---------- finding pumps ----------
    def scan(self) -> None:
        """Look for new pumps and signals. Run after every five-minute candle."""
        started = self.now()
        last_scan = self.store.get("last_scan")
        if self.store.get("first_start") is None:
            self.store.set("first_start", started)
        watched = self.store.all("SELECT * FROM pumps WHERE done = 0")
        symbols = {p["symbol"] for p in watched} | self.moving()
        if last_scan is None or started - last_scan > SCREEN_AFTER_MS:
            symbols |= self.screen()
        self.candles = {s: c for s, c in self.candles.items() if s in symbols}
        for symbol in sorted(symbols):
            self.refresh(symbol)
            self.add_pumps(symbol)
        books = {}
        for pump in self.store.all("SELECT * FROM pumps WHERE done = 0 ORDER BY bar DESC"):
            try:
                self.follow_pump(pump, books)
            except (ValueError, BinanceError) as e:
                if getattr(e, "status", 400) != 400:
                    raise
                # An empty order book or a removed coin must not stop the others.
                self.say(f"#{pump['id']} {pump['symbol']} skipped this time: {e}")
        self.store.set("last_scan", started)

    def moving(self) -> set[str]:
        """Coins whose 24-hour range is wide enough to hold a pump."""
        self.spend(40)
        return {t["symbol"] for t in self.data.tickers()
                if t["symbol"] in self.symbols and float(t["lowPrice"]) > 0
                and float(t["highPrice"]) / float(t["lowPrice"]) >= 1 + rules.RISE}

    def screen(self) -> set[str]:
        """The same test over the last four days, for the time the computer was off."""
        self.say(f"Looking through the last four days of {len(self.symbols)} coins...")

        def pumped(symbol):
            try:
                rows = self.data.klines(symbol, "1h", SCREEN_HOURS)
            except BinanceError as e:
                if e.status != 400:
                    raise
                return False         # removed from Binance in the last hour
            low = [float(r[3]) for r in rows]
            return any(float(r[2]) / min(low[max(0, i - 25):i + 1]) >= 1 + rules.RISE
                       for i, r in enumerate(rows) if min(low[max(0, i - 25):i + 1]) > 0)

        self.spend(len(self.symbols))
        symbols = sorted(self.symbols)
        with cf.ThreadPoolExecutor(8) as pool:
            return {s for s, hit in zip(symbols, pool.map(pumped, symbols)) if hit}

    def refresh(self, symbol: str) -> None:
        now = self.now()
        oldest = now - now % BAR_MS - KEEP_BARS * BAR_MS
        candles = self.candles.get(symbol)
        if candles is None or candles.end * BAR_MS < oldest:
            candles = self.candles[symbol] = Candles()
        start = candles.end * BAR_MS if candles.close else oldest
        candles.add(self.klines(symbol, "5m", BAR_MS, start))
        candles.trim(KEEP_BARS)

    def add_pumps(self, symbol: str) -> None:
        candles = self.candles[symbol]
        last = self.store.one("SELECT MAX(bar) bar FROM pumps WHERE symbol = ?", symbol)["bar"]
        first_start = self.store.get("first_start")
        for bar in rules.find_pumps(candles, last):
            age = self.now() // BAR_MS - bar
            if age > FOLLOW_BARS and rules.bar_end_ms(bar) < first_start:
                continue             # over before the watcher was first started
            i = bar - candles.start
            number = self.store.insert("pumps", symbol=symbol, bar=bar, price=candles.close[i],
                                       day_ago=candles.close[i - rules.DAY])
            rise = candles.close[i] / candles.close[i - rules.DAY] - 1
            state = self.state(self.store.one("SELECT * FROM pumps WHERE id = ?", number))
            self.say(f"\n{clock(rules.bar_end_ms(bar))}  PUMP #{number} {symbol} is up {rise:.0%} "
                     f"in 24 hours at {price_text(candles.close[i])}: {state}.\n"
                     f"  {chart(symbol)}")

    def state(self, pump) -> str:
        """Where a pump stands, read from its candles rather than from the recorded trades."""
        candles = self.candles.get(pump["symbol"])
        if not candles or not candles.close:
            return "no candles from Binance"
        signals = rules.find_signals(candles, pump["bar"])
        red = {r: rules.bar_end_ms(signals[r]) for r in rules.CANDLES if r in signals}
        if red:
            early = min(red.values()) < self.store.get("first_start")
            return (", ".join(f"{r} turned red {clock(ms)}" for r, ms in red.items())
                    + (" (from before the first start is not counted)" if early else ""))
        first = max(pump["bar"] - candles.start, 0)
        if candles.close[-1] < (pump["day_ago"] + max(candles.high[first:])) / 2:
            return "fell back by half without a clear red candle"
        return "waiting for a red candle"

    def follow_pump(self, pump, books: dict) -> None:
        candles = self.candles[pump["symbol"]]
        have = {t["rule"] for t in
                self.store.all("SELECT rule FROM trades WHERE pump_id = ?", pump["id"])}
        signals = rules.find_signals(candles, pump["bar"]) if candles.close else {}
        new = {rule: bar for rule, bar in signals.items()
               if rule not in have and rules.bar_end_ms(bar) >= self.store.get("first_start")}
        fresh = {}
        for rule, bar in new.items():
            if self.now() - rules.bar_end_ms(bar) <= FRESH_MS:
                if pump["symbol"] not in books:
                    books[pump["symbol"]] = self.book(pump["symbol"], keep_levels=True)
                fresh[rule] = self.enter_live(pump, rule, books[pump["symbol"]])
            elif bar + 1 < candles.end:
                self.enter_late(pump, rule, bar, candles)
        if fresh:
            self.announce(pump, fresh, books[pump["symbol"]][0])
        elif (pump["symbol"] not in books and len(books) < MAX_BOOKS
              and pump["symbol"] in self.symbols):
            books[pump["symbol"]] = self.book(pump["symbol"], keep_levels=False)
        if self.now() // BAR_MS - pump["bar"] > FOLLOW_BARS:
            self.store.update("pumps", pump["id"], done=1)

    # ---------- pretend trades ----------
    def rise_so_far(self, pump) -> float:
        """The pump's highest price so far against the day before it."""
        candles = self.candles.get(pump["symbol"])
        first = pump["bar"] - candles.start if candles else 0
        high = max(candles.high[max(first, 0):]) if candles else pump["price"]
        return high / pump["day_ago"] - 1

    def enter_live(self, pump, rule: str, book, symbol: str | None = None) -> float:
        """Sell into the order book as it stands. Returns the pretend entry price."""
        summary, book_id, depth = book
        bids = [(float(p), float(q)) for p, q in depth["bids"]]
        entry = rules.sell_into(bids, BET * rules.LEVERAGE)
        now = self.now()
        self.store.insert(
            "trades", pump_id=pump and pump["id"], symbol=symbol or pump["symbol"], rule=rule,
            entered_ms=now, entry=entry, slip=1 - entry / summary["price"], live=1,
            rise=self.rise_so_far(pump) if pump else None, book_id=book_id,
            sells_to_buys=summary["sells_to_buys"],
            next_ms=now - now % MINUTE_MS + MINUTE_MS, last=entry)
        return entry

    def enter_late(self, pump, rule: str, bar: int, candles: Candles) -> None:
        """A signal that came while the watcher was not looking, entered as in the backtest."""
        i = bar + 1 - candles.start
        start = (bar + 1) * BAR_MS
        entry = candles.open[i] * (1 - rules.LATE_SLIP)
        high = max(candles.high[max(pump["bar"] - candles.start, 0):i])
        self.store.insert("trades", pump_id=pump["id"], symbol=pump["symbol"], rule=rule,
                          entered_ms=start, entry=entry, slip=rules.LATE_SLIP, live=0,
                          rise=high / pump["day_ago"] - 1, next_ms=start, last=entry)
        self.say(f"  #{pump['id']} {pump['symbol']}: '{NAMES[rule]}' came at {clock(start)}, "
                 "while not watching. Filled in from history.")

    def settle(self) -> None:
        """Move every open pretend trade forward. Run every minute."""
        waiting = self.store.all("SELECT * FROM trades WHERE profit IS NULL ORDER BY entered_ms DESC")
        by_symbol: dict[str, list] = {}
        for trade in waiting:
            by_symbol.setdefault(trade["symbol"], []).append(trade)
        for symbol, trades in by_symbol.items():
            rows = self.klines(symbol, "1m", MINUTE_MS, min(t["next_ms"] for t in trades))
            bars = [(int(r[0]), *(float(x) for x in r[1:5])) for r in rows]
            for trade in trades:
                self.settle_one(trade, [b for b in bars if b[0] >= trade["next_ms"]])

    def settle_one(self, trade, bars) -> None:
        end = rules.find_exit(trade["entry"], trade["entered_ms"], trade["slip"], bars)
        last = bars[-1][4] if bars else trade["last"]
        if end is None and self.now() > trade["entered_ms"] + rules.HOLD_MS + 3_600_000:
            # No candles for an hour after the time limit: Binance removed the coin.
            end = Exit(last, trade["next_ms"], "time")
        if end is None:
            if bars:
                self.store.update("trades", trade["id"], next_ms=bars[-1][0] + MINUTE_MS, last=last)
            return
        funding = self.funding(trade, end.ms)
        result = rules.profit(trade["entry"], end, funding)
        self.store.update("trades", trade["id"], exit_ms=end.ms, exit=end.price, how=end.how,
                          funding=funding, profit=result, last=last)
        if trade["rule"] in (*YOURS, rules.MAIN):
            what = {"target": "reached the target", "stop": "hit the stop",
                    "liquidated": "was liquidated", "time": "ran out of time"}[end.how]
            who = trade["rule"] if trade["rule"] in YOURS else "main rule"
            number = f"#{trade['pump_id']} " if trade["pump_id"] else ""
            self.say(f"\n{clock(end.ms)}  {number}{trade['symbol']} ({who}) {what}: "
                     f"{BET * result:+.1f} pretend USDT on {BET}.")

    def funding(self, trade, until_ms: int) -> float:
        """What the short was paid (+) or paid (-), as a share of the entry price."""
        total, start = 0.0, trade["entered_ms"]
        for row in self.data.funding_history(trade["symbol"], start, 100):
            paid_ms = row["fundingTime"] // MINUTE_MS * MINUTE_MS   # stamped a few ms late
            if start < paid_ms <= until_ms:
                price = float(row.get("markPrice") or 0) or trade["entry"]
                total += float(row["fundingRate"]) * price / trade["entry"]
        return total

    # ---------- talking to the user ----------
    def announce(self, pump, fresh: dict[str, float], book: dict) -> None:
        number, symbol, price = pump["id"], pump["symbol"], book["price"]
        entered = ", ".join(NAMES[r] for r in fresh)
        lines = [f"\n{clock(self.now())}  SETUP #{number} {symbol} at {price_text(price)}"
                 f"  ({entered})", f"  {describe_book(book)}", f"  {chart(symbol)}"]
        if list(fresh) == [rules.AT_ONCE]:
            lines[0] = f"  Order book of #{number} {symbol} at {price_text(price)}"
            del lines[2]
        else:
            answered = self.store.one("SELECT id FROM trades WHERE pump_id = ? AND rule IN (?, ?)",
                                      number, YES, NO)
            entry = next(iter(fresh.values()))
            lines.append(f"  Recorded as a pretend short: target {price_text(entry * (1 - rules.TARGET))}, "
                         f"stop {price_text(entry * (1 + rules.STOP))}.")
            if not answered:
                lines.append(f"  Not advice: this needs {rules.planned_break_even():.0%} wins and lost "
                             "money in the backtest.\n"
                             f"  Would you short it now?  Type  y {number}  or  n {number}\a")
        self.say("\n".join(lines))

    def command(self, text: str) -> bool:
        """Carry out one typed line. Returns False to stop watching."""
        word, _, rest = text.strip().partition(" ")
        word, rest = word.lower(), rest.strip().lstrip("#").upper()
        if word in ("quit", "exit", "q"):
            return False
        if word in ("y", "yes", "n", "no") and rest:
            self.answer(rest, YES if word[0] == "y" else NO)
        elif word == "short" and rest:
            self.own_pick(rest)
        elif word == "list":
            self.say(self.watch_list())
        elif word == "score":
            self.say("\n" + scoreboard(self.store))
        elif word:
            self.say("Type  y 12,  n 12,  short PEPE,  list,  score  or  quit.")
        return True

    def answer(self, which: str, rule: str) -> None:
        pump = self.store.one("SELECT * FROM pumps WHERE done = 0 AND (id = ? OR symbol IN (?, ?)) "
                              "ORDER BY bar DESC", which, which, which + "USDT")
        if not pump:
            self.say(f"{which} is not being watched. Type  list  to see the numbers.")
            return
        before = self.store.one("SELECT rule FROM trades WHERE pump_id = ? AND rule IN (?, ?)",
                                pump["id"], YES, NO)
        if before:
            self.say(f"#{pump['id']} already has your answer ({before['rule']}). "
                     "The first one counts.")
            return
        entry = self.enter_live(pump, rule, self.book(pump["symbol"], keep_levels=True))
        self.confirm(f"#{pump['id']} {pump['symbol']}: {rule}", entry)

    def own_pick(self, coin: str) -> None:
        names = [coin, coin + "USDT", "1000" + coin + "USDT"]
        symbol = next((n for n in names if n in self.symbols), None)
        if not symbol:
            self.say(f"There is no {coin} on Binance futures.")
            return
        if self.store.one("SELECT id FROM trades WHERE symbol = ? AND rule = ? AND profit IS NULL",
                          symbol, OWN):
            self.say(f"Your pretend short on {symbol} is still open.")
            return
        entry = self.enter_live(None, OWN, self.book(symbol, keep_levels=True), symbol)
        self.confirm(f"{symbol}: {OWN}", entry)

    def confirm(self, what: str, entry: float) -> None:
        self.say(f"Saved. {what}. Pretend short from {price_text(entry)}, target "
                 f"{price_text(entry * (1 - rules.TARGET))}, stop "
                 f"{price_text(entry * (1 + rules.STOP))}. No order was placed.")

    def watch_list(self) -> str:
        pumps = self.store.all("SELECT * FROM pumps WHERE done = 0 ORDER BY bar DESC")
        out = [f"\nPumped coins being watched: {len(pumps)}"]
        for p in pumps:
            trades = {t["rule"] for t in
                      self.store.all("SELECT rule FROM trades WHERE pump_id = ?", p["id"])}
            yours = next((r for r in (YES, NO) if r in trades), "no answer from you yet")
            candles = self.candles.get(p["symbol"])
            now = f", now {price_text(candles.close[-1])}" if candles and candles.close else ""
            out.append(f"  #{p['id']} {p['symbol']}: pumped {clock(rules.bar_end_ms(p['bar']))} "
                       f"at {price_text(p['price'])}{now}; {self.state(p)}; {yours}")
        trades = self.store.all("SELECT * FROM trades WHERE profit IS NULL AND rule IN (?, ?, ?, ?)",
                                *YOURS, rules.MAIN)
        out.append(f"Open pretend trades, yours and the main rule's: {len(trades)}")
        for t in trades:
            out.append(f"  {t['symbol']} ({t['rule']}): from {price_text(t['entry'])}, now "
                       f"{price_text(t['last'])}, {rules.LEVERAGE * (1 - t['last'] / t['entry']):+.0%}")
        return "\n".join(out)


def describe_book(book: dict) -> str:
    buys, sells = book["buys"][rules.NEAR - 1], book["sells"][rules.NEAR - 1]
    text = []
    if buys is not None and sells is not None:
        text.append(f"Orders within {rules.NEAR}%: sells {sells:,.0f} USDT, buys {buys:,.0f}.")
    for side in ("sells", "buys"):
        if book[f"biggest_{side}"]:
            value, price = book[f"biggest_{side}"]
            text.append(f"Biggest {side[:-1]} order {value:,.0f} at {price_text(price)}.")
    return " ".join(text)


# ---------- running ----------
class PublicClient(FuturesClient):
    """Market data only: no keys, so it could not place an order if it tried."""

    def __init__(self):
        super().__init__(LIVE_REST)

    def tickers(self) -> list[dict]:
        return self._request("GET", "/fapi/v1/ticker/24hr")

    def depth(self, symbol: str, limit: int) -> dict:
        return self._request("GET", "/fapi/v1/depth", {"symbol": symbol, "limit": limit})


def read_keyboard(lines: queue.Queue) -> None:
    for line in sys.stdin:
        lines.put(line)


def attempt(watcher: Watcher, action, *args):
    """Run one step. Returns (result, 0), or (None, seconds to wait) after a problem."""
    try:
        return action(*args), 0
    except (requests.RequestException, BinanceError, ValueError) as e:
        offline = isinstance(e, requests.RequestException)
        wait = max(RETRY_S, getattr(e, "retry_after", 0))
        watcher.say(f"{clock(watcher.now())}  Problem: "
                    f"{'no connection to Binance' if offline else str(e)[:200]}. "
                    f"Trying again in {wait} s.")
        return None, wait


def watch(watcher: Watcher) -> None:
    lines: queue.Queue = queue.Queue()
    threading.Thread(target=read_keyboard, args=(lines,), daemon=True).start()
    connected_at, next_scan, next_settle, first = None, 0.0, 0.0, True

    def after(size_s: int) -> float:
        """A few seconds after the next candle of this size closes."""
        now = watcher.now() / 1000
        return (now - SETTLE_S) // size_s * size_s + size_s + SETTLE_S

    while True:
        now = watcher.now() / 1000
        if connected_at is None or now - connected_at > 3600:   # new coins, clock drift
            _, wait = attempt(watcher, watcher.connect)
            if wait and connected_at is None:
                time.sleep(wait)
                continue
            connected_at = watcher.now() / 1000 - (3600 - wait if wait else 0)
        if now >= next_scan:
            _, wait = attempt(watcher, watcher.scan)
            if not wait and first:
                first = False
                watcher.say(watcher.watch_list())
                watcher.say("\nWatching. Type  list,  score  or  quit  at any time.")
            next_scan = watcher.now() / 1000 + wait if wait else after(300)
        if now >= next_settle:
            _, wait = attempt(watcher, watcher.settle)
            next_settle = watcher.now() / 1000 + wait if wait else after(60)
        try:
            line = lines.get(timeout=1)    # short, so that Ctrl+C works on Windows
        except queue.Empty:
            continue
        going, _ = attempt(watcher, watcher.command, line)
        if going is False:
            return


def check(watcher: Watcher) -> None:
    watcher.connect()
    print(f"Connected. {len(watcher.symbols)} coins on Binance futures.")
    tickers = [t for t in watcher.data.tickers() if t["symbol"] in watcher.symbols]
    tickers.sort(key=lambda t: -float(t["priceChangePercent"]))
    print("Biggest risers in the last 24 hours:")
    for t in tickers[:5]:
        print(f"  {t['symbol']:<16}{float(t['priceChangePercent']):>+8.1f}%   {chart(t['symbol'])}")
    top = tickers[0]["symbol"]
    book = rules.summarize_book(watcher.data.depth(top, rules.DEPTH_LEVELS))
    print(f"Order book of {top}: {describe_book(book)}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="test the connection and stop")
    group.add_argument("--score", action="store_true", help="show the scoreboard and stop")
    group.add_argument("--export", action="store_true", help="write CSV files and stop")
    args = parser.parse_args()
    # Some coin names use Chinese characters, which a Windows console may not print.
    sys.stdout.reconfigure(errors="replace")
    logging.basicConfig(level=logging.WARNING)
    if args.check:
        check(Watcher(PublicClient(), Store(":memory:")))
        return
    if args.score or args.export:
        store = Store(DB_FILE)
        print(scoreboard(store) if args.score
              else "Wrote " + " and ".join(p.name for p in store.export(ROOT)))
        return
    try:
        lock = InstanceLock(LOCK_FILE)
    except SystemExit:
        raise SystemExit("The pump watcher is already running in another window.") from None
    print("Pump watcher: pretend trades only, no orders, no API key. Starting...")
    try:
        watch(Watcher(PublicClient(), Store(DB_FILE)))
    except KeyboardInterrupt:
        pass
    finally:
        lock.file.close()
    print("Stopped. Start it again to carry on; missed time is filled in from history.")


if __name__ == "__main__":
    main()
