"""Optional RSI / KDJ confirmation for Bollinger entries.

The band strategy decides *when* a bounce happened. When a filter is switched
on, the bounce only opens a trade if the filter agrees:

RSI  long  only if RSI <= rsi_long_max   (price is still on the cheap side)
     short only if RSI >= rsi_short_min  (price is still on the rich side)
KDJ  long  only if K > D                  (momentum has turned up)
     short only if K < D                  (momentum has turned down)

With both on, both must agree. If an indicator has too little history to give
a value, the entry is blocked: the filter fails closed, never open.

Filters only gate *opening* trades. Exits and stop-losses are never blocked.
Both filters are off by default, which gives exactly the original strategy.
"""

from dataclasses import dataclass

from .indicators import KDJ, RSI


@dataclass(frozen=True)
class FilterSettings:
    use_rsi: bool = False
    rsi_period: int = 14
    rsi_long_max: float = 45.0
    rsi_short_min: float = 55.0
    use_kdj: bool = False
    kdj_n: int = 9
    kdj_m1: int = 3
    kdj_m2: int = 3

    @property
    def enabled(self) -> bool:
        return self.use_rsi or self.use_kdj

    @property
    def history(self) -> int:
        """Closed candles to load so RSI/KDJ smoothing has settled.
        Shared by the live bot and the backtest so both see the same values."""
        need = max(10 * self.rsi_period, 10 * self.kdj_n * max(self.kdj_m1, self.kdj_m2))
        return min(1400, max(200, need))

    def validate(self) -> None:
        if min(self.rsi_period, self.kdj_n, self.kdj_m1, self.kdj_m2) < 1:
            raise ValueError("RSI_PERIOD, KDJ_N, KDJ_M1 and KDJ_M2 must be at least 1")
        if max(self.rsi_period, self.kdj_n) * 2 > self.history:
            raise ValueError("RSI_PERIOD / KDJ_N are too large for the "
                             f"{self.history} candles the bot can load")
        if not (0 <= self.rsi_long_max <= 100 and 0 <= self.rsi_short_min <= 100):
            raise ValueError("RSI_LONG_MAX and RSI_SHORT_MIN must be between 0 and 100")
        if self.rsi_long_max > self.rsi_short_min:
            raise ValueError("RSI_LONG_MAX must not be above RSI_SHORT_MIN, "
                             "or the same RSI would allow both a long and a short")

    def describe(self) -> str:
        parts = []
        if self.use_rsi:
            parts.append(f"RSI({self.rsi_period}) long<={self.rsi_long_max:g} "
                         f"short>={self.rsi_short_min:g}")
        if self.use_kdj:
            parts.append(f"KDJ({self.kdj_n},{self.kdj_m1},{self.kdj_m2}) K/D cross")
        return ", ".join(parts) or "off"


@dataclass
class Verdict:
    allow_long: bool
    allow_short: bool
    rsi: float | None = None
    kdj: tuple | None = None

    def text(self) -> str:
        out = []
        if self.rsi is not None:
            out.append(f"rsi={self.rsi:.1f}")
        if self.kdj is not None:
            out.append("k={:.1f} d={:.1f} j={:.1f}".format(*self.kdj))
        return " ".join(out)


ALLOW_ALL = Verdict(True, True)


class EntryFilter:
    """Feed it closed candles with `update`, then ask `check` with the
    current (still open) candle's high, low and price."""

    def __init__(self, s: FilterSettings):
        self.s = s
        self.rsi = RSI(s.rsi_period)
        self.kdj = KDJ(s.kdj_n, s.kdj_m1, s.kdj_m2)

    @classmethod
    def from_history(cls, s: FilterSettings, candles):
        """candles: closed (high, low, close) rows, oldest first."""
        f = cls(s)
        for h, l, c in candles:
            f.update(h, l, c)
        return f

    def update(self, high: float, low: float, close: float):
        self.rsi.update(close)
        self.kdj.update(high, low, close)

    def check(self, high: float, low: float, price: float) -> Verdict:
        if not self.s.enabled:
            return ALLOW_ALL
        long_ok = short_ok = True
        r = k = None
        if self.s.use_rsi:
            r = self.rsi.peek(price)
            long_ok &= r is not None and r <= self.s.rsi_long_max
            short_ok &= r is not None and r >= self.s.rsi_short_min
        if self.s.use_kdj:
            k = self.kdj.peek(high, low, price)
            long_ok &= k is not None and k[0] > k[1]
            short_ok &= k is not None and k[0] < k[1]
        return Verdict(long_ok, short_ok, r, k)
