"""The pump-and-turn setup, the pretend short, and order book totals. No network here.

The rules are the ones tested in research/reversal (coin up 50%, 4% target, 8% stop), so
live results can be set beside the backtest. They are fixed on purpose: a rule that is
tuned while it is being tested proves nothing.
"""

from dataclasses import dataclass

BAR_MS = 300_000                 # signals are worked out on five-minute candles
MINUTE_MS = 60_000
HOUR, DAY = 12, 288              # in five-minute bars
QUARTER = 3

RISE = 0.5                       # a pump: up this much against 24 hours earlier
PUMP_GAP = 3 * DAY               # a coin's next pump counts after this long
WAIT_RED, WAIT_ENTRY = 2 * DAY, 4 * HOUR
CANDLES = {"1h": HOUR, "2h": 2 * HOUR, "4h": 4 * HOUR}
AT_ONCE = "at once"
MAIN = "1h+15m"

TARGET, STOP = 0.04, 0.08        # as a share of the entry price
HOLD_MS = 86_400_000
LEVERAGE, LIQUIDATION = 5, 0.175
TAKER, MAKER = 0.0005, 0.0002
MIN_SLIP = 0.001                 # least slippage assumed for a stop
LATE_SLIP = 0.002                # used when no order book was recorded at the entry

DEPTH_LEVELS = 1000              # the most price levels Binance returns per side
NEAR = 2                         # sells and buys are compared within this % of the price


class Candles:
    """A coin's finished five-minute candles without gaps; `start` is the first bar number."""

    def __init__(self, rows=()):
        self.start = 0
        self.open, self.high, self.low, self.close = [], [], [], []
        self.add(rows)

    @property
    def end(self) -> int:
        """The bar number after the last one."""
        return self.start + len(self.close)

    def add(self, rows) -> None:
        """Append Binance kline rows. Bars Binance left out repeat the last close."""
        for row in rows:
            bar = int(row[0]) // BAR_MS
            if not self.close:
                self.start = bar
            if bar < self.end:
                continue
            while self.end < bar:
                last = self.close[-1]
                self._append(last, last, last, last)
            self._append(*(float(x) for x in row[1:5]))

    def _append(self, open_, high, low, close):
        self.open.append(open_)
        self.high.append(high)
        self.low.append(low)
        self.close.append(close)

    def trim(self, size: int) -> None:
        extra = len(self.close) - size
        if extra > 0:
            for column in (self.open, self.high, self.low, self.close):
                del column[:extra]
            self.start += extra


def find_pumps(c: Candles, last_pump: int | None = None) -> list[int]:
    """Bars at which the coin is up RISE in a day, at least PUMP_GAP after the previous pump."""
    found = []
    for i in range(DAY, len(c.close)):
        bar = c.start + i
        if last_pump is not None and bar - last_pump < PUMP_GAP:
            continue
        if c.close[i] / c.close[i - DAY] - 1 >= RISE:
            found.append(bar)
            last_pump = bar
    return found


def _turned(c: Candles, end: int, size: int) -> bool:
    """Whether the candle ending at index `end` is red and closed below the previous low."""
    begin = end - size + 1
    return (c.close[end] < c.open[begin]
            and c.close[end] < min(c.low[begin - size:begin]))


def _first_red(c: Candles, pump: int, size: int) -> int | None:
    floor = c.close[pump - DAY]
    peak = max(c.high[pump - DAY:pump + 1])
    for i in range(pump + 1, min(pump + WAIT_RED, len(c.close) - 1) + 1):
        peak = max(peak, c.high[i])
        if (c.start + i + 1) % size:
            continue
        if c.close[i] < (floor + peak) / 2:
            return None          # half the pump is gone: too late to short it
        if _turned(c, i, size):
            return i
    return None


def _quarter_entry(c: Candles, red: int, peak: float) -> int | None:
    for i in range(red + 1, min(red + WAIT_ENTRY, len(c.close) - 1) + 1):
        if c.high[i] > peak:
            return None          # a new high: the pump has not turned after all
        if (c.start + i + 1) % QUARTER == 0 and _turned(c, i, QUARTER):
            return i
    return None


def find_signals(c: Candles, pump_bar: int) -> dict[str, int]:
    """Each rule's signal so far for one pump, as {rule: bar whose close gives the signal}."""
    pump = pump_bar - c.start
    if pump < DAY:
        return {}
    signals = {AT_ONCE: pump_bar}
    for name, size in CANDLES.items():
        red = _first_red(c, pump, size)
        if red is None:
            continue
        signals[name] = c.start + red
        entry = _quarter_entry(c, red, max(c.high[pump - DAY:red + 1]))
        if entry is not None:
            signals[f"{name}+15m"] = c.start + entry
    return signals


def bar_end_ms(bar: int) -> int:
    return (bar + 1) * BAR_MS


# ---------- the pretend short ----------
@dataclass
class Exit:
    price: float
    ms: int          # start of the minute in which it ended
    how: str         # target, stop, liquidated or time


def find_exit(entry: float, entered_ms: int, slip: float, bars) -> Exit | None:
    """How a pretend short ended within these one-minute bars, or None if it is still open.

    Bars are (start ms, open, high, low, close). A minute that touches both the stop and
    the target counts as a stop. The target is a resting order, so the price has to go
    0.1% beyond it. A stop pays double slippage."""
    stop, ruin, goal = entry * (1 + STOP), entry * (1 + LIQUIDATION), entry * (1 - TARGET)
    for ms, open_, high, low, close in bars:
        if high >= stop and open_ < ruin:
            return Exit(max(stop, open_) * (1 + 2 * max(slip, MIN_SLIP)), ms, "stop")
        if high >= ruin:
            return Exit(ruin, ms, "liquidated")
        if low <= goal * 0.999:
            return Exit(goal, ms, "target")
        if ms + MINUTE_MS >= entered_ms + HOLD_MS:
            return Exit(close * (1 + max(slip, MIN_SLIP)), ms, "time")
    return None


def profit(entry: float, end: Exit, funding: float) -> float:
    """Result after costs as a share of the money put in (that is, of price times LEVERAGE).

    funding is what the short was paid, as a share of the entry price."""
    if end.how == "liquidated":
        return -1 - LEVERAGE * TAKER
    ratio = end.price / entry
    fee = TAKER + (MAKER if end.how == "target" else TAKER) * ratio
    return max(LEVERAGE * (1 - ratio + funding - fee), -1 - LEVERAGE * TAKER)


def planned_break_even(slip: float = LATE_SLIP) -> float:
    """The share of trades that must win when each ends at the target or the stop."""
    win = profit(1, Exit(1 - TARGET, 0, "target"), 0)
    loss = -profit(1, Exit((1 + STOP) * (1 + 2 * slip), 0, "stop"), 0)
    return loss / (loss + win)


# ---------- order book ----------
def sell_into(bids, amount: float) -> float:
    """Average price of selling `amount` USDT at market into these buy orders."""
    left, quantity = amount, 0.0
    for price, size in bids:
        part = min(left, price * size)
        quantity += part / price
        left -= part
        if left <= 0:
            return amount / quantity
    raise ValueError("the order book is too thin")


def summarize_book(depth: dict) -> dict:
    """Totals in USDT within 1 to 5% of the price, and the biggest order on each side.

    A total is None where Binance's list of price levels ends before that distance."""
    bids, asks = ([(float(p), float(q)) for p, q in depth[side]] for side in ("bids", "asks"))
    if not bids or not asks:
        raise ValueError("the order book is empty")
    price = (bids[0][0] + asks[0][0]) / 2
    book = {"price": price}
    for name, levels in (("buys", bids), ("sells", asks)):
        away = [(abs(p / price - 1) * 100, p * q, p) for p, q in levels]
        cut_off = len(levels) >= DEPTH_LEVELS
        book[name] = [sum(value for d, value, _ in away if d <= percent + 1e-9)
                      if not cut_off or away[-1][0] >= percent else None
                      for percent in range(1, 6)]
        near = [(value, p) for d, value, p in away if d <= 5]
        book[f"biggest_{name}"] = max(near) if near else None
    buys, sells = book["buys"][NEAR - 1], book["sells"][NEAR - 1]
    book["sells_to_buys"] = sells / buys if buys and sells is not None else None
    return book
