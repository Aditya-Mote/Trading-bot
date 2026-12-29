"""Bollinger "bounce inside the band" strategy, ported from the 2022-23 bot.

This is a pure state machine: give it the current price and the current
upper/lower Bollinger Bands, and it returns the orders to place. It never talks
to Binance, so the live bot and the backtest run exactly the same logic.

The rules are a faithful port of the original `Trading code.txt`:

* gap  = (upper - lower) / 4   (a quarter of the band width)
* lgap = (upper - lower) / 8   (an eighth of the band width)

Long
  arm      price < lower + gap               (bottom quarter of the band)
  trail    each time price < ref - gap, ref -= gap + lgap
  open     price > ref + gap                 (bounce) -> BUY
  exit arm price > upper - gap               (top quarter)
  trail    each time price > ref + gap, ref += gap + lgap
  close    price < ref - (gap + lgap)        (pullback) -> SELL
  stop     price < ref - 2 * gap             -> SELL

Short (mirror image)
  arm      price > upper - gap
  trail    each time price > ref + gap, ref += gap
  open     price < ref - gap                 -> SELL
  exit arm price < lower + lgap              (bottom eighth)
  trail    each time price < ref - lgap / 2, ref -= lgap
  close    price > ref + lgap                -> BUY
  stop     price > ref + (lgap + gap)        -> BUY

Only one side is active at a time: arming a long blocks shorts until the long
cycle ends, and the other way round.

Two deliberate differences from the original, both bug fixes:
1. A stop-loss also resets the trailing levels (the old code left them set).
2. The old code re-checked the rules on every websocket tick with a price that
   only changed once a minute; here `step` is called once per closed 1m candle.

Optional confirmation (see filters.py): `step` takes `allow_long` and
`allow_short`. If a bounce would open a trade on a side that is not allowed,
the trade is skipped and that side is disarmed, so the cycle starts over.
Both default to True, which is the original behaviour.

Stop-loss options (`stop_mode`, `stop_mult`):
  band  the original stop, measured from the moving reference price, with its
        distance scaled by stop_mult (1.0 = 2 gap long, 1.5 gap short, as before)
  atr   fixed at entry -/+ stop_mult * ATR of the band candles (pass `atr`)
  pct   fixed at entry -/+ stop_mult percent
Stops are checked on the same closed 1m prices as everything else.
"""

from dataclasses import dataclass, field


@dataclass
class Order:
    side: str          # "BUY" or "SELL"
    reason: str        # "open_long", "close_long", "stop_long", ...
    reduce_only: bool  # True when the order closes a position


@dataclass
class BandBounceStrategy:
    # Names follow the original code so the two are easy to compare.
    buy: int = 0        # 0 idle, 1 long open, 2 blocked by a short cycle
    sell: int = 0       # 0 idle, 1 short open, 2 blocked by a long cycle
    triggerl: int = 0   # long side armed
    triggers: int = 0   # short side armed
    buy_price: float = 0.0   # long reference price
    sell_price: float = 0.0  # short reference price
    pre_level: int = -1
    cur_level: int = 0
    skipped_long: int = 0    # bounces rejected by the entry filter
    skipped_short: int = 0
    stop_mode: str = "band"  # "band", "atr" or "pct"
    stop_mult: float = 1.0
    entry_price: float = 0.0
    stop_price: float = 0.0  # fixed stop for atr / pct modes
    log: list = field(default_factory=list)

    def __post_init__(self):
        if self.stop_mode not in STOP_MODES:
            raise ValueError(f"stop_mode must be one of {STOP_MODES}")
        if self.stop_mult <= 0:
            raise ValueError("stop_mult must be above 0")

    @property
    def position(self) -> str:
        if self.buy == 1:
            return "LONG"
        if self.sell == 1:
            return "SHORT"
        return "FLAT"

    def _reset_levels(self):
        self.pre_level = -1
        self.cur_level = 0

    def _fixed_stop(self, cp: float, direction: int, atr: float | None) -> float:
        """Stop price for atr / pct modes; direction +1 long, -1 short."""
        if self.stop_mode == "atr":
            if atr is None:
                raise ValueError("stop_mode 'atr' needs the atr argument")
            dist = self.stop_mult * atr
        else:
            dist = cp * self.stop_mult / 100
        return cp - direction * dist

    def force_flat(self):
        """Forget the open position (e.g. it was liquidated)."""
        self.buy = self.sell = self.triggerl = self.triggers = 0
        self._reset_levels()

    def step(self, cp: float, ub: float, lb: float,
             allow_long: bool = True, allow_short: bool = True,
             atr: float | None = None) -> list[Order]:
        """Feed one price. Returns the orders to send, in order.
        allow_long / allow_short gate new entries only, never exits.
        atr is only needed with stop_mode="atr"."""
        orders: list[Order] = []
        band_stop = self.stop_mode == "band"
        gap = (ub - lb) / 4
        lgap = (ub - lb) / 8
        stepped = (lambda: self.cur_level - 1 == self.pre_level)

        # ---- Long: waiting to open ----
        if self.buy == 0:
            if cp < lb + gap and self.triggerl == 0:
                self.triggerl = 1
                self.sell = 2
                self.buy_price = cp
                self._reset_levels()
            if cp < self.buy_price - gap and self.triggerl == 1:
                self.pre_level = self.cur_level
                self.cur_level += 1
                self.buy_price -= gap + lgap
            if cp > self.buy_price + gap and stepped() and self.triggerl == 1:
                if allow_long:
                    orders.append(Order("BUY", "open_long", False))
                    self.buy = 1
                    self.entry_price = cp
                    if not band_stop:
                        self.stop_price = self._fixed_stop(cp, 1, atr)
                else:  # filter said no: drop this setup, free the short side
                    self.skipped_long += 1
                    self.sell = 0
                self.buy_price = cp
                self.triggerl = 0
                self._reset_levels()

        # ---- Long: open, waiting to close ----
        if self.buy == 1:
            if cp > ub - gap and self.triggerl == 0:
                self.triggerl = 1
                self.buy_price = cp
                self._reset_levels()
            if cp > self.buy_price + gap and self.triggerl == 1:
                self.pre_level = self.cur_level
                self.cur_level += 1
                self.buy_price += gap + lgap
            if cp < self.buy_price - (gap + lgap) and stepped() and self.triggerl == 1:
                orders.append(Order("SELL", "close_long", True))
                self.buy_price = cp
                self.sell = self.buy = self.triggerl = 0
                self._reset_levels()
            if self.buy == 1 and (
                    cp < self.buy_price - 2 * gap * self.stop_mult if band_stop
                    else cp <= self.stop_price):
                orders.append(Order("SELL", "stop_long", True))
                self.sell = self.buy = self.triggerl = 0
                self._reset_levels()

        # ---- Short: waiting to open ----
        if self.sell == 0:
            if cp > ub - gap and self.triggers == 0:
                self.triggers = 1
                self.buy = 2
                self.sell_price = cp
                self._reset_levels()
            if cp > self.sell_price + gap and self.triggers == 1:
                self.pre_level = self.cur_level
                self.cur_level += 1
                self.sell_price += gap
            if cp < self.sell_price - gap and stepped() and self.triggers == 1:
                if allow_short:
                    orders.append(Order("SELL", "open_short", False))
                    self.sell = 1
                    self.entry_price = cp
                    if not band_stop:
                        self.stop_price = self._fixed_stop(cp, -1, atr)
                else:
                    self.skipped_short += 1
                    self.buy = 0
                self.sell_price = cp
                self.triggers = 0
                self._reset_levels()

        # ---- Short: open, waiting to close ----
        if self.sell == 1:
            if cp < lb + lgap and self.triggers == 0:
                self.triggers = 1
                self.sell_price = cp
                self._reset_levels()
            if cp < self.sell_price - lgap / 2 and self.triggers == 1:
                self.pre_level = self.cur_level
                self.cur_level += 1
                self.sell_price -= lgap
            if cp > self.sell_price + lgap and stepped() and self.triggers == 1:
                orders.append(Order("BUY", "close_short", True))
                self.sell_price = cp
                self.buy = self.sell = self.triggers = 0
                self._reset_levels()
            if self.sell == 1 and (
                    cp > self.sell_price + (lgap + gap) * self.stop_mult if band_stop
                    else cp >= self.stop_price):
                orders.append(Order("BUY", "stop_short", True))
                self.sell = self.buy = self.triggers = 0
                self._reset_levels()

        return orders


STOP_MODES = ("band", "atr", "pct")


def bollinger(closes: list[float], k: float = 2.0) -> tuple[float, float, float]:
    """Return (lower, middle, upper). Uses the sample standard deviation,
    the same as pandas' .std() in the original code."""
    n = len(closes)
    if n < 2:
        raise ValueError("need at least 2 closes")
    mean = sum(closes) / n
    var = sum((c - mean) ** 2 for c in closes) / (n - 1)
    sd = var ** 0.5
    return mean - k * sd, mean, mean + k * sd
