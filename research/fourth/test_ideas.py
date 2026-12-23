"""Test twelve ideas for a fourth strategy against the bars set in PLAN.md and PLAN_2.md.

    python research/download.py
    python research/fourth/download_positions.py --until 2025-01-01
    python research/fourth/test_ideas.py

Data from 2025 on is cut off when loading. No idea passed, so it was never tested.
"""
import pathlib
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
from download import DATA  # noqa: E402
from ideas import COST, PANEL, load_market, run, sharpe  # noqa: E402
from stress import alpha  # noqa: E402
from bot.signals import (MAJORS, REBALANCE_WEEKDAY, TARGET_VOL, TREND_DAYS,  # noqa: E402
                         Market, donchian, long_short, sleeves)

SPLIT = "2025-01-01"
HARSH = {"cost": 0.002, "delay": 1}
STARTS = {4: "2022-01", 5: "2022-01", 6: "2022-01"}
SUNDAY = 6


class Data:
    """Prices without the days after a coin stopped trading, cut at `until`."""

    def __init__(self, until):
        raw = load_market()
        volume = pd.read_pickle(PANEL)["volume"][raw.close.columns]
        traded = (volume > 0) & raw.close.notna()
        resumed = traded & ~traded.shift(1, fill_value=False) & (traded.cumsum() > 1)
        resumed.loc["2022-03-01"] = False   # 26-28 February is missing for 48 coins
        contract = resumed.cumsum()

        def split(frame):
            """One column per contract, since Binance reuses symbols after a delisting."""
            parts = {}
            for c in frame:
                for k in contract[c][traded[c]].unique():
                    parts[f"{c}#{k}" if k else c] = frame[c].where(
                        traded[c] & (contract[c] == k))
            table = pd.DataFrame(parts)
            return table[table.index < until]

        self.volume = split(volume)
        self.market = Market(split(raw.close), self.volume, split(raw.funding))
        self.symbols = [c.split("#")[0] for c in self.market.close]
        listed = traded.idxmax()
        days = self.market.close.index.to_numpy()[:, None]
        age = (days - listed[self.symbols].to_numpy()[None, :]) / np.timedelta64(1, "D")
        self.age = pd.DataFrame(age, self.market.close.index, self.market.close.columns)
        self.positions = None

    def position(self, name):
        """A Monday reading for every coin, kept for up to a week."""
        if self.positions is None:
            self.positions = pd.read_pickle(DATA / "positions.pkl")
        table = self.positions.pivot(index="day", columns="symbol", values=name)
        table = table.reindex(columns=self.symbols).set_axis(self.market.close.columns, axis=1)
        return table.reindex(self.market.close.index).ffill(limit=6)


def weekly(weights, market):
    monday = weights.index.dayofweek == REBALANCE_WEEKDAY
    weights = weights.fillna(0)
    return weights.where(pd.Series(monday, weights.index), np.nan).ffill().where(
        market.close.notna(), 0)


def new_listings(d, youngest=30, oldest=180, hedge="majors"):
    m = d.market
    turnover = d.volume.rolling(30).mean().where(m.close.notna())
    liquid = turnover.rank(axis=1, ascending=False) <= 150
    young = liquid & (d.age >= youngest) & (d.age <= oldest)
    young[MAJORS] = False
    short = young.div(young.sum(axis=1), axis=0).mul(0.5).clip(upper=0.1).fillna(0)
    if hedge == "majors":
        other = pd.DataFrame(0.0, short.index, short.columns)
        other[MAJORS] = 1 / len(MAJORS)
    else:
        old = m.top() & (d.age > 365)
        other = old.div(old.sum(axis=1), axis=0).fillna(0)
    return weekly(other.mul(short.sum(axis=1), axis=0) - short, m)


def lottery(d, best=5, window=30):
    m = d.market
    values = m.returns.to_numpy()
    score = np.full(values.shape, np.nan)
    for i in np.flatnonzero(m.returns.index.dayofweek == REBALANCE_WEEKDAY):
        if i >= window:
            score[i] = np.sort(values[i - window + 1:i + 1], axis=0)[-best:].mean(axis=0)
    return long_short(m, -pd.DataFrame(score, m.close.index, m.close.columns), m.top())


def calm(d):
    return long_short(d.market, -d.market.vol, d.market.top())


def altcoin_bleed(d, n=50, longs=MAJORS):
    alts = d.market.top(n).copy()
    alts[MAJORS] = False
    weights = -0.5 * alts.div(alts.sum(axis=1), axis=0)
    weights[longs] = 0.5 / len(longs)
    return weekly(weights.where(alts.any(axis=1), 0), d.market)


def ranked(d, score, share=0.2, weeks=1):
    if weeks > 1:
        score = sum(score.shift(7 * k) for k in range(weeks)) / weeks
    return long_short(d.market, score, d.market.top(), share=share)


def crowd(d, **kwargs):
    return ranked(d, -np.log(d.position("crowd").where(lambda x: x > 0)), **kwargs)


def big_accounts(d, **kwargs):
    top, small = (d.position(k).where(lambda x: x > 0) for k in ("top", "crowd"))
    return ranked(d, np.log(top / small), **kwargs)


def leverage(d, weeks=4, share=0.2):
    oi = d.position("oi").where(lambda x: x > 0)
    return ranked(d, -np.log(oi / oi.shift(7 * weeks)), share=share)


def weekend(d, n=10, hold=1):
    m = d.market
    move = m.close / m.close.shift(2) - 1
    bets = -np.sign(move.where(m.rank <= n)).fillna(0) / n
    sunday = pd.Series(bets.index.dayofweek == SUNDAY, bets.index)
    return bets.where(sunday, np.nan).ffill(limit=hold - 1).fillna(0) if hold > 1 else (
        bets.where(sunday, 0))


def mood(d, days=7, window=365):
    m = d.market
    level = m.funding.where(m.top()).mean(axis=1).rolling(days).mean()
    signal = 1 - 2 * level.rolling(window, min_periods=150).rank(pct=True)
    size = (TARGET_VOL / m.vol[MAJORS]).clip(upper=2) / len(MAJORS)
    return weekly(size.mul(signal, axis=0).reindex(columns=m.close.columns), m)


SLOW = [days for days in TREND_DAYS if days >= 50]


def trend_signal(prices, lookbacks=TREND_DAYS):
    return sum(donchian(prices, days) for days in lookbacks) / len(lookbacks)


def top_altcoins(d, n):
    member = d.market.top(n).copy()
    member[MAJORS] = False
    return member


def altcoin_trend(d, n=20, lookbacks=TREND_DAYS):
    m = d.market
    size = (TARGET_VOL / m.vol).clip(upper=2) / n
    return (trend_signal(m.close, lookbacks) * size).where(top_altcoins(d, n), 0).fillna(0)


def season(d, n=50, against=MAJORS):
    m = d.market
    alts = top_altcoins(d, n)
    basket = alts.div(alts.sum(axis=1), axis=0).fillna(0)
    lead = (basket.shift(1) * m.returns).sum(axis=1) - m.returns[against].mean(axis=1).fillna(0)
    signal = trend_signal((1 + lead).cumprod().to_frame("ratio"))["ratio"]
    weights = basket * 0.5
    weights[against] = -0.5 / len(against)
    return weights.mul(signal.where(alts.any(axis=1), 0), axis=0)


def trend_against_btc(d, n=20, lookbacks=TREND_DAYS):
    m = d.market
    ratio = m.close.div(m.close["BTCUSDT"], axis=0)
    vol = ratio.pct_change(fill_method=None).rolling(30).std() * 365 ** 0.5
    size = (TARGET_VOL / vol).clip(upper=2) / n
    weights = (trend_signal(ratio, lookbacks) * size).where(top_altcoins(d, n), 0).fillna(0)
    weights["BTCUSDT"] = -weights.sum(axis=1)
    return weights


def panicked_shorts(d, entry=-0.003, leave=-0.001, n=150):
    m = d.market
    turnover = d.volume.rolling(30).mean().where(m.close.notna() & (d.age >= 30))
    allowed = turnover.rank(axis=1, ascending=False) <= n
    allowed[MAJORS] = False
    enter = (allowed & (m.funding <= entry)).to_numpy()
    stay = (m.close.notna() & (m.funding.rolling(3).mean() <= leave)).to_numpy()
    held = np.zeros(enter.shape, bool)
    for i in range(1, len(held)):
        held[i] = enter[i] | (held[i - 1] & stay[i])
    held = pd.DataFrame(held, m.close.index, m.close.columns).astype(float)
    weights = held.mul((0.5 / held.sum(axis=1)).clip(upper=0.05), axis=0).fillna(0)
    weights["BTCUSDT"] = -weights.sum(axis=1)
    return weights


# number: (name, main rule, neighbours)
IDEAS = {
    1: ("Fade new listings", new_listings, [
        lambda d: new_listings(d, 30, 90), lambda d: new_listings(d, 30, 365),
        lambda d: new_listings(d, 90, 365), lambda d: new_listings(d, hedge="old")]),
    2: ("Lottery fade", lottery, [
        lambda d: lottery(d, 1), lambda d: lottery(d, 3), lambda d: lottery(d, 5, 60), calm]),
    3: ("Altcoin bleed", altcoin_bleed, [
        lambda d: altcoin_bleed(d, 30), lambda d: altcoin_bleed(d, 100),
        lambda d: altcoin_bleed(d, longs=["BTCUSDT"])]),
    4: ("Fade the crowd", crowd, [
        lambda d: crowd(d, share=0.1), lambda d: crowd(d, share=0.3),
        lambda d: crowd(d, weeks=4)]),
    5: ("Follow big accounts", big_accounts, [
        lambda d: big_accounts(d, share=0.1), lambda d: big_accounts(d, share=0.3),
        lambda d: big_accounts(d, weeks=4)]),
    6: ("Crowded leverage", leverage, [
        lambda d: leverage(d, share=0.1), lambda d: leverage(d, share=0.3),
        lambda d: leverage(d, weeks=8)]),
    7: ("Weekend fade", weekend, [
        lambda d: weekend(d, 5), lambda d: weekend(d, 20), lambda d: weekend(d, hold=2)]),
    8: ("Market mood", mood, [
        lambda d: mood(d, 3), lambda d: mood(d, 14), lambda d: mood(d, window=180)]),
    9: ("Two-sided altcoin trend", altcoin_trend, [
        lambda d: altcoin_trend(d, 10), lambda d: altcoin_trend(d, 30),
        lambda d: altcoin_trend(d, lookbacks=SLOW)]),
    10: ("Altcoin season switch", season, [
        lambda d: season(d, 20), lambda d: season(d, 100),
        lambda d: season(d, against=["BTCUSDT"])]),
    11: ("Trend against BTC", trend_against_btc, [
        lambda d: trend_against_btc(d, 10), lambda d: trend_against_btc(d, 30),
        lambda d: trend_against_btc(d, lookbacks=SLOW)]),
    12: ("Paid by panicked shorts", panicked_shorts, [
        lambda d: panicked_shorts(d, entry=-0.0015), lambda d: panicked_shorts(d, entry=-0.006),
        lambda d: panicked_shorts(d, n=50)]),
}


def known_returns(d):
    """What a new idea has to beat: the bot's three strategies and BTC itself."""
    table = {k: run(d.market, w) for k, w in sleeves(d.market).items()}
    table["btc"] = d.market.returns["BTCUSDT"]
    return pd.DataFrame(table).dropna()


def added(returns, known):
    both = known.reindex(returns.index)
    return alpha(returns.to_numpy(), both.to_numpy())


def drop(returns):
    equity = (1 + returns).cumprod()
    return (equity / equity.cummax() - 1).min() * 100


def yearly(returns):
    return returns.groupby(returns.index.year).sum() * 100


def design():
    d = Data(SPLIT)
    known = known_returns(d)
    rows, years = {}, {}
    for number, (name, rule, others) in IDEAS.items():
        start = STARTS.get(number)
        weights = rule(d)
        plain, harsh = run(d.market, weights)[start:], run(d.market, weights, **HARSH)[start:]
        near = [sharpe(run(d.market, other(d))[start:]) for other in others]
        gain, t = added(plain, known)
        by_year = yearly(plain)
        full = by_year.drop(2020, errors="ignore")
        checks = [sharpe(plain) >= 0.7, t >= 2, harsh.mean() > 0,
                  (full > 0).mean() >= 0.75, np.median(near) >= 0.5]
        label = f"{number} {name}"
        rows[label] = {"sharpe": sharpe(plain), "%/yr": plain.mean() * 36500,
                       "drop %": drop(plain), "added %/yr": gain, "added t": t,
                       "harsh %/yr": harsh.mean() * 36500, "near mid": np.median(near),
                       "near min": min(near), "near max": max(near),
                       "gross": weights[start or "2020-09":].abs().sum(axis=1).mean(),
                       "checks": "".join("Y" if c else "n" for c in checks)}
        years[label] = by_year
    print(pd.DataFrame(rows).T.to_string(float_format=lambda x: f"{x:.2f}"))
    print("\nReturn by year, %\n")
    print(pd.DataFrame(years).T.round(0).to_string())
    print("\nExisting parts, for scale:", {k: round(sharpe(known[k]["2020-09":]), 2) for k in known})


if __name__ == "__main__":
    design()
