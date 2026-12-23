"""Compare strategy ideas on daily data, after fees, slippage and funding.

    python research/download.py
    python research/ideas.py

Signals use data up to a day's close and the position earns the following day's
return. Results are split into 2020-2023 and 2024 onward.
"""
import pathlib

import numpy as np
import pandas as pd

PANEL = pathlib.Path(__file__).parent / "data" / "panel.pkl"
NOT_COINS = ["USDCUSDT", "BUSDUSDT", "TUSDUSDT", "FDUSDUSDT", "USDEUSDT",
             "BTCDOMUSDT", "DEFIUSDT", "FOOTBALLUSDT", "BLUEBIRDUSDT", "ALLUSDT"]
COST = 0.0008            # per side: 0.05% taker fee + 0.03% slippage
START = "2020-09"
TREND_DAYS = [5, 10, 20, 30, 60, 90, 150, 250, 360]
CARRY_DAYS = [3, 7, 14, 30]
MOMENTUM_DAYS = [7, 14, 28, 56]
TARGET_VOL = 0.25


class Market:
    def __init__(self, panel):
        drop = set(NOT_COINS) | set(panel["non_crypto"])
        self.close = panel["close"].drop(columns=drop, errors="ignore")
        self.funding = panel["funding"][self.close.columns].fillna(0)
        self.returns = self.close.pct_change(fill_method=None)
        self.vol = self.returns.rolling(30).std() * 365 ** 0.5
        old_enough = self.close.notna().rolling(60).sum() >= 60
        turnover = panel["volume"][self.close.columns].rolling(30).mean()
        liquid = turnover.where(self.close.notna() & old_enough)
        self.rank = liquid.rank(axis=1, ascending=False)

    def top(self, n):
        """The n most traded coins, chosen on the first day of each month."""
        member = self.rank <= n
        monthly = member.groupby(member.index.to_period("M")).transform("first")
        return monthly & self.close.notna()

    def run(self, weights, cost=COST, delay=0):
        """Daily strategy returns after costs. Weights are fractions of capital."""
        weights = weights.shift(delay).reindex_like(self.close).fillna(0)
        weights = weights.where(self.close.notna(), 0)
        held = weights.shift(1).fillna(0)
        traded = (weights - held).abs().sum(axis=1).shift(1).fillna(0)
        price = (held * self.returns.fillna(0)).sum(axis=1)
        funding = (held * self.funding).sum(axis=1)   # longs pay positive funding
        return (price - funding - traded * cost)[START:]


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
    majors = ["BTCUSDT", "ETHUSDT"]
    signal = sum(donchian(market.close[majors], d) for d in TREND_DAYS) / len(TREND_DAYS)
    return signal * (TARGET_VOL / market.vol[majors]).clip(upper=2) / len(majors)


def long_short(market, score, universe, weekday=0, share=0.2):
    """Once a week, buy the top 20% by score and short the bottom 20%, equal money a side."""
    percentile = score.where(universe & market.vol.notna()).rank(axis=1, pct=True)
    longs = (percentile > 1 - share) / market.vol
    shorts = (percentile <= share) / market.vol
    weights = (longs.div(longs.sum(axis=1), axis=0)
               - shorts.div(shorts.sum(axis=1), axis=0)) / 2
    weekly = pd.Series(weights.index.dayofweek == weekday, weights.index)
    return weights.where(weekly, np.nan).ffill().where(market.close.notna(), 0)


def carry(market, n=50, **kwargs):
    """Long the coins with the lowest funding, short those with the highest."""
    universe = market.top(n)
    return sum(long_short(market, -market.funding.rolling(d).mean(), universe, **kwargs)
               for d in CARRY_DAYS) / len(CARRY_DAYS)


def momentum(market, n=50, **kwargs):
    """Long the strongest coins, short the weakest."""
    universe = market.top(n)
    return sum(long_short(market, market.close / market.close.shift(d), universe, **kwargs)
               for d in MOMENTUM_DAYS) / len(MOMENTUM_DAYS)


def sharpe(returns):
    return returns.mean() / returns.std() * 365 ** 0.5


def summarise(returns):
    recent = returns["2024":]
    equity = (1 + returns).cumprod()
    return {"sharpe 20-23": sharpe(returns[:"2023"]), "sharpe 24+": sharpe(recent),
            "%/yr 24+": recent.mean() * 36500,
            "worst drop %": (equity / equity.cummax() - 1).min() * 100}


def main():
    market = Market(pd.read_pickle(PANEL))
    hold = market.close[["BTCUSDT"]].notna().astype(float)
    t, c, m = trend(market), carry(market), momentum(market)
    # Fixed weights chosen to give the three parts roughly similar risk.
    blend = (0.7 * t.reindex(columns=c.columns).fillna(0) + 0.35 * c + 0.25 * m)
    results = {
        "Hold BTC": market.run(hold),
        "Trend BTC+ETH": market.run(t),
        "Funding carry": market.run(c),
        "Funding carry, stressed": market.run(c, cost=0.002, delay=1),
        "Momentum ranking": market.run(m),
        "Momentum, stressed": market.run(m, cost=0.002, delay=1),
        "Blend of three": market.run(blend),
        "Blend, stressed": market.run(blend, cost=0.002, delay=1),
    }
    table = pd.DataFrame({k: summarise(v) for k, v in results.items()}).T
    print("Stressed = 0.2% cost per side and entering a day late\n")
    print(table.round(2).to_string())
    yearly = pd.DataFrame({k: v.groupby(v.index.year).sum() * 100
                           for k, v in results.items()}).T
    print("\nReturn by year, % of capital, not compounded\n")
    print(yearly.round(0).astype(int).to_string())


if __name__ == "__main__":
    main()
