"""Signals for the three-strategy portfolio, shared by the bot and the backtest.

Everything works on daily tables with one row per UTC day and one column per coin.
Weights are fractions of capital: +0.02 means hold 2% of capital long.
"""

import numpy as np
import pandas as pd

MAJORS = ["BTCUSDT", "ETHUSDT"]
TREND_DAYS = [5, 10, 20, 30, 60, 90, 150, 250, 360]
CARRY_DAYS = [3, 7, 14, 30]
MOMENTUM_DAYS = [7, 14, 28, 56]
UNIVERSE_SIZE = 50
TARGET_VOL = 0.25
REBALANCE_WEEKDAY = 0    # Monday's close, so orders go in just after 00:00 UTC Tuesday
# Fixed shares chosen to give the three parts roughly similar risk.
TREND_SHARE, CARRY_SHARE, MOMENTUM_SHARE = 0.7, 0.35, 0.25
# The most of the account one altcoin may take, long or short. Many coins can share the
# same funding rate, and the tie can leave one or two coins holding a whole side.
MAX_ALTCOIN = 0.05
# Below this yearly volatility a price is frozen, not calm. Dividing by it would hand
# the coin a whole side. It isn't 0 because rolling sums leave a tiny rounding error.
MIN_VOL = 0.01


class Market:
    """Daily close, quote volume and funding (summed per day) for a set of coins."""

    def __init__(self, close, volume, funding):
        self.close = close
        self.funding = funding.reindex_like(close).fillna(0)
        self.returns = close.pct_change(fill_method=None)
        self.vol = self.returns.rolling(30).std() * 365 ** 0.5
        old_enough = close.notna().rolling(60).sum() >= 60
        turnover = volume.reindex_like(close).rolling(30).mean()
        liquid = turnover.where(close.notna() & old_enough)
        self.rank = liquid.rank(axis=1, ascending=False)

    def top(self, n=UNIVERSE_SIZE):
        """The n most traded coins, chosen on the first day of each month."""
        member = self.rank <= n
        monthly = member.groupby(member.index.to_period("M")).transform("first")
        return monthly & self.close.notna()


def donchian(close, days):
    """+1 after an n-day high, -1 after an n-day low, trailing a stop at the channel middle."""
    high = close.rolling(days).max().to_numpy()
    low = close.rolling(days).min().to_numpy()
    price, middle = close.to_numpy(), (high + low) / 2
    n = price.shape[1]
    is_long, is_short = np.zeros(n, bool), np.zeros(n, bool)
    long_stop, short_stop = np.full(n, -np.inf), np.full(n, np.inf)
    position = np.zeros(price.shape)
    for i in range(len(price)):
        long_stop = np.where(is_long, np.fmax(long_stop, middle[i]), middle[i])
        short_stop = np.where(is_short, np.fmin(short_stop, middle[i]), middle[i])
        is_long = (is_long & (price[i] > long_stop)) | (price[i] >= high[i])
        is_short = (is_short & (price[i] < short_stop)) | (price[i] <= low[i])
        position[i] = is_long.astype(float) - is_short
    return pd.DataFrame(position, close.index, close.columns)


def trend(market):
    """BTC and ETH, long or short, averaged over nine channel lengths."""
    signal = sum(donchian(market.close[MAJORS], d) for d in TREND_DAYS) / len(TREND_DAYS)
    return signal * (TARGET_VOL / market.vol[MAJORS]).clip(upper=2) / len(MAJORS)


def long_short(market, score, universe, weekday=REBALANCE_WEEKDAY, share=0.2):
    """Once a week, buy the top 20% by score and short the bottom 20%, equal money a side."""
    vol = market.vol.where(market.vol > MIN_VOL)
    percentile = score.where(universe & vol.notna()).rank(axis=1, pct=True)
    longs = (percentile > 1 - share) / vol
    shorts = (percentile <= share) / vol
    weights = (longs.div(longs.sum(axis=1), axis=0)
               - shorts.div(shorts.sum(axis=1), axis=0)) / 2
    # A coin with no volatility reading gets no position. Left empty, the fill below
    # would keep its last position from weeks or months ago.
    weights = weights.fillna(0)
    weekly = pd.Series(weights.index.day_of_week == weekday, weights.index)
    return weights.where(weekly, np.nan).ffill().where(market.close.notna(), 0)


def carry(market, n=UNIVERSE_SIZE, **kwargs):
    """Long the coins with the lowest funding, short those with the highest."""
    universe = market.top(n)
    return sum(long_short(market, -market.funding.rolling(d).mean(), universe, **kwargs)
               for d in CARRY_DAYS) / len(CARRY_DAYS)


def momentum(market, n=UNIVERSE_SIZE, **kwargs):
    """Long the strongest coins, short the weakest."""
    universe = market.top(n)
    return sum(long_short(market, market.close / market.close.shift(d), universe, **kwargs)
               for d in MOMENTUM_DAYS) / len(MOMENTUM_DAYS)


def sleeves(market):
    """Each strategy's weights, already scaled to its share of the portfolio."""
    columns = market.close.columns
    return {
        "trend": (TREND_SHARE * trend(market)).reindex(columns=columns).fillna(0),
        "carry": CARRY_SHARE * carry(market),
        "momentum": MOMENTUM_SHARE * momentum(market),
    }


def combine(parts):
    """Add the strategies' weight tables, then cap each altcoin."""
    total = sum(parts.values())
    altcoins = total.columns.difference(MAJORS)
    total[altcoins] = total[altcoins].clip(-MAX_ALTCOIN, MAX_ALTCOIN)
    return total


def blend(market):
    return combine(sleeves(market))
