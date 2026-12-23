"""Bollinger breakout: the opposite bet to the bounce strategy.

The bounce strategy assumes price snaps back inside the band. A year of
backtests showed it loses even before fees, so this one trades *with* moves
that leave the band:

  open long   price closes above the upper band
  open short  price closes below the lower band
  close       price closes back across the middle band (the 20-period SMA)
  stop        depends on stop_mode:
                band   none besides the middle-band exit
                atr    fixed at entry -/+ stop_mult x ATR
                pct    fixed at entry -/+ stop_mult percent
                trail  trailing: best close since entry -/+ stop_mult x ATR
                       (ATR taken at entry)

After a trade ends, that side only re-arms once price has been back inside the
band, so one long move doesn't trigger trade after trade.

Same interface as BandBounceStrategy, so the bot and the backtest can use
either. allow_long / allow_short gate entries only. Note the RSI/KDJ
thresholds were chosen for bounces (buy when RSI is low); for breakouts they
mostly block the trades you want, so leave the filters off.
"""

from dataclasses import dataclass

from .strategy import Order

BREAKOUT_STOP_MODES = ("band", "atr", "pct", "trail")


@dataclass
class BreakoutStrategy:
    stop_mode: str = "trail"
    stop_mult: float = 2.0
    side: int = 0              # +1 long, -1 short, 0 flat
    entry_price: float = 0.0
    stop_price: float | None = None
    best: float = 0.0          # best close since entry (for trail)
    trail_dist: float = 0.0
    long_armed: bool = True    # False until price is back inside the band
    short_armed: bool = True
    skipped_long: int = 0
    skipped_short: int = 0

    def __post_init__(self):
        if self.stop_mode not in BREAKOUT_STOP_MODES:
            raise ValueError(f"stop_mode must be one of {BREAKOUT_STOP_MODES}")
        if self.stop_mult <= 0:
            raise ValueError("stop_mult must be above 0")

    @property
    def position(self) -> str:
        return {1: "LONG", -1: "SHORT", 0: "FLAT"}[self.side]

    def force_flat(self):
        self.side = 0
        self.stop_price = None

    def _open(self, cp, direction, atr):
        self.side, self.entry_price, self.best = direction, cp, cp
        self.stop_price = None
        if self.stop_mode in ("atr", "trail"):
            if atr is None:
                raise ValueError(f"stop_mode '{self.stop_mode}' needs the atr argument")
            dist = self.stop_mult * atr
        elif self.stop_mode == "pct":
            dist = cp * self.stop_mult / 100
        else:
            return
        self.trail_dist = dist
        self.stop_price = cp - direction * dist

    def step(self, cp: float, ub: float, lb: float,
             allow_long: bool = True, allow_short: bool = True,
             atr: float | None = None) -> list[Order]:
        orders: list[Order] = []
        mid = (ub + lb) / 2
        if lb <= cp <= ub:
            self.long_armed = self.short_armed = True

        if self.side == 1:
            if self.stop_mode == "trail" and cp > self.best:
                self.best = cp
                self.stop_price = cp - self.trail_dist
            if self.stop_price is not None and cp <= self.stop_price:
                orders.append(Order("SELL", "stop_long", True))
            elif cp < mid:
                orders.append(Order("SELL", "close_long", True))
            if orders:
                self.force_flat()
                self.long_armed = False
        elif self.side == -1:
            if self.stop_mode == "trail" and cp < self.best:
                self.best = cp
                self.stop_price = cp + self.trail_dist
            if self.stop_price is not None and cp >= self.stop_price:
                orders.append(Order("BUY", "stop_short", True))
            elif cp > mid:
                orders.append(Order("BUY", "close_short", True))
            if orders:
                self.force_flat()
                self.short_armed = False

        if self.side == 0 and not orders:
            if cp > ub and self.long_armed:
                self.long_armed = False
                if allow_long:
                    orders.append(Order("BUY", "open_long", False))
                    self._open(cp, 1, atr)
                else:
                    self.skipped_long += 1
            elif cp < lb and self.short_armed:
                self.short_armed = False
                if allow_short:
                    orders.append(Order("SELL", "open_short", False))
                    self._open(cp, -1, atr)
                else:
                    self.skipped_short += 1
        return orders


STRATEGIES = ("bounce", "breakout")


def make_strategy(name: str = "bounce", stop_mode: str = "band", stop_mult: float = 1.0):
    """The strategy the bot or backtest should run."""
    from .strategy import BandBounceStrategy
    if name == "bounce":
        return BandBounceStrategy(stop_mode=stop_mode, stop_mult=stop_mult)
    if name == "breakout":
        return BreakoutStrategy(stop_mode=stop_mode, stop_mult=stop_mult)
    raise ValueError(f"strategy must be one of {STRATEGIES}")


def needs_atr(stop_mode: str) -> bool:
    return stop_mode in ("atr", "trail")
