"""Loading, event detection and trade simulation shared by the pump research."""
import multiprocessing as mp
import pathlib

import numba as nb
import numpy as np
import pandas as pd

DATA = pathlib.Path(__file__).parent / "data"
BAR_MS = 300_000
HOUR, DAY = 12, 288          # in five-minute bars
METALS_AND_STABLES = {"PAXGUSDT", "XAUTUSDT", "USDCUSDT", "BUSDUSDT", "FDUSDUSDT",
                      "TUSDUSDT", "USDEUSDT", "USD1USDT", "DAIUSDT"}
INDEXES = {"BTCDOMUSDT", "DEFIUSDT", "ALLUSDT", "FOOTBALLUSDT", "BLUEBIRDUSDT"}


def bar(date):
    """Bar number of a UTC date."""
    return int(pd.Timestamp(date).value // 10**6 // BAR_MS)


def when(bars):
    return pd.to_datetime(np.asarray(bars, dtype=np.int64) * BAR_MS, unit="ms")


class Coin:
    """One coin's candles on a gapless five-minute grid.

    Bars missing from the source have zero volume and repeat the last close. `end` cuts
    the history, so code exploring early data cannot see the held-back period."""

    def __init__(self, symbol, end=None):
        raw = np.load(DATA / f"{symbol}.npz")
        time, bars = raw["time"], raw["bars"]
        keep = time < end if end else slice(None)
        time, bars = time[keep], bars[keep]
        self.symbol, self.size = symbol, 0
        if not len(time):
            return
        self.start, self.size = int(time[0]), int(time[-1] - time[0] + 1)
        grid = np.zeros((self.size, bars.shape[1]), np.float32)
        real = np.zeros(self.size, bool)
        real[time - self.start] = True
        grid[time - self.start] = bars
        last = np.maximum.accumulate(np.where(real, np.arange(self.size), 0))
        close = grid[last, 3]
        for column in range(4):
            grid[~real, column] = close[~real]
        self.open, self.high, self.low, self.close = (grid[:, i].astype(np.float64)
                                                      for i in range(4))
        self.volume, self.trades, self.taker_buy = (grid[:, i].astype(np.float64)
                                                    for i in (4, 5, 6))
        self.funding = np.zeros(self.size)
        when_paid = raw["funding_time"] - self.start
        inside = (when_paid >= 0) & (when_paid < self.size)
        np.add.at(self.funding, when_paid[inside], raw["funding"][inside])

    @property
    def is_crypto(self):
        """Stock and commodity perps trade far less at weekends."""
        if self.symbol in METALS_AND_STABLES | INDEXES:
            return False
        if self.start < bar("2025-01-01") or self.size < 21 * DAY:
            return True
        daily = pd.Series(self.volume).groupby((self.start + np.arange(self.size)) // DAY).sum()
        weekend = pd.to_datetime(daily.index * DAY * BAR_MS, unit="ms").dayofweek >= 5
        return daily[weekend].median() >= 0.45 * daily[~weekend].median()


def symbols():
    return sorted(p.stem for p in DATA.glob("*.npz") if ".tmp" not in p.name)


def for_each_coin(function, processes=4):
    """Run function(symbol) for every coin and join the tables it returns."""
    with mp.Pool(processes) as pool:
        parts = [p for p in pool.imap_unordered(function, symbols(), chunksize=4)
                 if p is not None and len(p)]
    return pd.concat(parts, ignore_index=True)


def past_sum(x, n):
    """Sum of the last n values, including the current one; NaN until n exist."""
    total = np.concatenate([[0.0], np.cumsum(x)])
    out = np.full(len(x), np.nan)
    out[n - 1:] = total[n:] - total[:-n]
    return out


def lag(x, n):
    out = np.full(len(x), np.nan)
    if n < len(x):
        out[n:] = x[:-n]
    return out


@nb.njit(cache=True)
def past_max(x, n):
    """Highest of the last n values, including the current one."""
    out = np.full(len(x), np.nan)
    queue = np.empty(len(x), np.int64)
    head = tail = 0
    for i in range(len(x)):
        while tail > head and x[queue[tail - 1]] <= x[i]:
            tail -= 1
        queue[tail] = i
        tail += 1
        if queue[head] <= i - n:
            head += 1
        if i >= n - 1:
            out[i] = x[queue[head]]
    return out


def past_min(x, n):
    return -past_max(-x, n)


@nb.njit(cache=True)
def spaced(signal, gap):
    """Positions where signal is true, at least gap bars after the previous one kept."""
    out, last = [], -gap
    for i in range(len(signal)):
        if signal[i] and i - last >= gap:
            out.append(i)
            last = i
    return np.array(out, dtype=np.int64)


# ---------- trading ----------
FEE = 0.0005                 # taker fee per side
LONG, SHORT = 1, -1


def slippage(coin, share=0.15, floor=0.001, cap=0.03):
    """Assumed slip per side: a share of the recent five-minute candle size.

    A calm coin costs the 0.1% floor. A coin whose candles span 4% costs 0.6%."""
    spread = (coin.high - coin.low) / coin.close
    recent = past_sum(spread, 6) / 6
    return np.clip(np.nan_to_num(share * recent, nan=cap), floor, cap)


@nb.njit(cache=True)
def trade(open_, high, low, close, funding, slip, signal, side, stop, trail, target, hold,
          stop_price=0.0):
    """Enter at the open after bar `signal`; return (net, exit bar, worst, funding).

    stop, trail and target are fractions of price, 0 to switch one off. stop_price sets
    the first stop at a price instead. A stop is checked before the target, fills no
    better than the bar's open, and pays double slippage."""
    n = len(close)
    entry_bar = signal + 1
    entry = open_[entry_bar] * (1 + side * slip[signal])
    level = stop_price if stop_price > 0 else (entry * (1 - side * stop) if stop > 0 else 0.0)
    best, worst, paid = entry, 0.0, 0.0
    last = min(entry_bar + hold, n - 1)
    for i in range(entry_bar, last + 1):
        if i > entry_bar:        # funding is charged at the start of the bar
            paid -= side * funding[i] * open_[i] / entry
        adverse = low[i] if side == 1 else high[i]
        if level > 0 and side * (adverse - level) <= 0:
            fill = level if side * (open_[i] - level) > 0 else open_[i]
            fill *= 1 - side * 2 * slip[i]
            worst = min(worst, side * (fill / entry - 1))
            return side * (fill / entry - 1) + paid - 0.0005 * (1 + fill / entry), i, worst, paid
        worst = min(worst, side * (adverse / entry - 1))
        good = high[i] if side == 1 else low[i]
        if target > 0 and side * (good - entry * (1 + side * target)) >= 0:
            fill = entry * (1 + side * target) * (1 - side * slip[i])
            return side * (fill / entry - 1) + paid - 0.0005 * (1 + fill / entry), i, worst, paid
        if side * (good - best) > 0:
            best = good
        if trail > 0:
            moved = best * (1 - side * trail)
            if level == 0 or side * (moved - level) > 0:
                level = moved
    fill = close[last] * (1 - side * slip[last])
    return side * (fill / entry - 1) + paid - 0.0005 * (1 + fill / entry), last, worst, paid
