"""RSI, KDJ and ATR, written out by hand so the bot needs no TA library.

Both are incremental: `update()` feeds a closed candle, `peek()` returns the
value as if one more (still open) candle were added, without changing state.
That lets the live bot and the backtest score the in-progress candle without
recomputing the whole history every tick.

RSI uses Wilder's smoothing (the TradingView / Binance chart default):
the first average gain/loss is a simple mean of `period` changes, then
avg = (avg * (period - 1) + new) / period.

KDJ uses the usual (n, m1, m2) = (9, 3, 3) definition, the one Binance charts show:
RSV = (close - lowest low of n bars) / (highest high - lowest low) * 100
K   = ((m1 - 1) * K_prev + RSV) / m1       starting from K = 50
D   = ((m2 - 1) * D_prev + K) / m2         starting from D = 50
J   = 3K - 2D
"""

from collections import deque


class RSI:
    def __init__(self, period: int = 14):
        if period < 1:
            raise ValueError("period must be >= 1")
        self.period = period
        self.prev_close = None
        self.avg_gain = 0.0
        self.avg_loss = 0.0
        self.count = 0  # number of price changes seen

    def _next(self, close):
        """Return the (avg_gain, avg_loss, count) after adding `close`."""
        if self.prev_close is None:
            return self.avg_gain, self.avg_loss, self.count
        change = close - self.prev_close
        gain, loss = max(change, 0.0), max(-change, 0.0)
        n, p = self.count + 1, self.period
        if n <= p:  # still building the first simple average
            ag = (self.avg_gain * (n - 1) + gain) / n
            al = (self.avg_loss * (n - 1) + loss) / n
        else:
            ag = (self.avg_gain * (p - 1) + gain) / p
            al = (self.avg_loss * (p - 1) + loss) / p
        return ag, al, n

    def _value(self, ag, al, n):
        if n < self.period:
            return None
        if al == 0:
            return 100.0 if ag > 0 else 50.0
        return 100.0 - 100.0 / (1.0 + ag / al)

    def update(self, close: float):
        self.avg_gain, self.avg_loss, self.count = self._next(close)
        self.prev_close = close
        return self.value

    def peek(self, close: float):
        return self._value(*self._next(close))

    @property
    def value(self):
        return self._value(self.avg_gain, self.avg_loss, self.count)


class KDJ:
    def __init__(self, n: int = 9, m1: int = 3, m2: int = 3):
        if min(n, m1, m2) < 1:
            raise ValueError("n, m1 and m2 must be >= 1")
        self.n, self.m1, self.m2 = n, m1, m2
        self.highs = deque(maxlen=n)
        self.lows = deque(maxlen=n)
        self.k = 50.0
        self.d = 50.0
        self.ready = False

    def _next(self, high, low, close, highs, lows):
        hh = max(max(highs, default=high), high)
        ll = min(min(lows, default=low), low)
        rsv = 50.0 if hh == ll else (close - ll) / (hh - ll) * 100.0
        k = ((self.m1 - 1) * self.k + rsv) / self.m1
        d = ((self.m2 - 1) * self.d + k) / self.m2
        return k, d

    def update(self, high: float, low: float, close: float):
        # RSV only exists once there are n bars; before that K and D stay at 50.
        self.highs.append(high)
        self.lows.append(low)
        if len(self.highs) == self.n:
            prev_h, prev_l = list(self.highs)[:-1], list(self.lows)[:-1]
            self.k, self.d = self._next(high, low, close, prev_h, prev_l)
            self.ready = True
        return self.value

    def peek(self, high: float, low: float, close: float):
        """(K, D, J) with one more open bar, or None if there aren't n bars yet."""
        if len(self.highs) + 1 < self.n:
            return None
        prev_h = list(self.highs)[-(self.n - 1):] if self.n > 1 else []
        prev_l = list(self.lows)[-(self.n - 1):] if self.n > 1 else []
        k, d = self._next(high, low, close, prev_h, prev_l)
        return k, d, 3 * k - 2 * d

    @property
    def value(self):
        if not self.ready:
            return None
        return self.k, self.d, 3 * self.k - 2 * self.d


def rsi(closes: list[float], period: int = 14):
    """RSI of the last close, or None if there are not enough closes."""
    r = RSI(period)
    for c in closes:
        r.update(c)
    return r.value


def kdj(highs: list[float], lows: list[float], closes: list[float],
        n: int = 9, m1: int = 3, m2: int = 3):
    """(K, D, J) of the last bar, or None if there are fewer than n bars."""
    x = KDJ(n, m1, m2)
    for h, l, c in zip(highs, lows, closes):
        x.update(h, l, c)
    return x.value


class ATR:
    """Average True Range with Wilder's smoothing, on closed candles.
    TR = max(high - low, |high - prev close|, |low - prev close|)."""

    def __init__(self, period: int = 14):
        if period < 1:
            raise ValueError("period must be >= 1")
        self.period = period
        self.prev_close = None
        self.avg = 0.0
        self.count = 0

    def update(self, high: float, low: float, close: float):
        if self.prev_close is None:
            tr = high - low
        else:
            tr = max(high - low, abs(high - self.prev_close), abs(low - self.prev_close))
        self.count += 1
        n = min(self.count, self.period)
        self.avg = (self.avg * (n - 1) + tr) / n
        self.prev_close = close
        return self.value

    @property
    def value(self):
        return self.avg if self.count >= self.period else None


def atr(highs: list[float], lows: list[float], closes: list[float], period: int = 14):
    """ATR of the last bar, or None if there are fewer than `period` bars."""
    x = ATR(period)
    for h, l, c in zip(highs, lows, closes):
        x.update(h, l, c)
    return x.value
