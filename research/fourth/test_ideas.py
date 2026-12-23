"""Test eight ideas for a fourth strategy against the bars set in PLAN.md.

    python research/download.py
    python research/fourth/download_positions.py
    python research/fourth/test_ideas.py design            # 2020-2024
    python research/fourth/test_ideas.py heldback 1 3      # 2025 on, only for ideas that passed
"""
import pathlib
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
from download import DATA  # noqa: E402
from ideas import COST, PANEL, load_market, run, sharpe  # noqa: E402
from stress import alpha  # noqa: E402
from bot.signals import (MAJORS, REBALANCE_WEEKDAY, TARGET_VOL, Market,  # noqa: E402
                         long_short, sleeves)

SPLIT = "2025-01-01"
HARSH = {"cost": 0.002, "delay": 1}
STARTS = {4: "2022-01", 5: "2022-01", 6: "2022-01"}
SUNDAY = 6


class Data:
    """Prices without the days after a coin stopped trading, cut at `until`."""

    def __init__(self, until=None):
        raw = load_market()
        volume = pd.read_pickle(PANEL)["volume"][raw.close.columns]
        traded = (volume > 0) & raw.close.notna()
        resumed = traded & ~traded.shift(1, fill_value=False) & (traded.cumsum() > 1)
        resumed.loc["2022-03-01"] = False   # the archive lacks 26-28 February 2022
        contract = resumed.cumsum()

        def split(frame):
            """One column per contract, since Binance reuses symbols after a delisting."""
            parts = {}
            for c in frame:
                for k in contract[c][traded[c]].unique():
                    parts[f"{c}#{k}" if k else c] = frame[c].where(
                        traded[c] & (contract[c] == k))
            table = pd.DataFrame(parts)
            return table[table.index < until] if until else table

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


def heldback(numbers):
    d = Data()
    known = known_returns(d)
    bot = known[["trend", "carry", "momentum"]].sum(axis=1)
    for number in numbers:
        name, rule, _ = IDEAS[number]
        weights = rule(d)
        everything = run(d.market, weights)[STARTS.get(number):]
        plain, harsh = everything[SPLIT:], run(d.market, weights, **HARSH)[SPLIT:]
        gain, t = added(plain, known)
        gain_all, t_all = added(everything, known)
        base = bot[SPLIT:]
        mixed = base + 0.25 * plain
        by_year = yearly(plain)
        checks = {
            "Sharpe at least 0.5": (sharpe(plain), sharpe(plain) >= 0.5),
            "Harsh %/yr above 0": (harsh.mean() * 36500, harsh.mean() > 0),
            "Added t at least 1": (t, t >= 1),
            "Every year positive": (by_year.min(), (by_year > 0).all()),
            "Whole-period added t at least 2.7": (t_all, t_all >= 2.7),
            "Mix Sharpe higher, drop no deeper": (
                sharpe(mixed) - sharpe(base),
                sharpe(mixed) > sharpe(base) and drop(mixed) >= drop(base))}
        print(f"\n{number} {name}: {plain.mean() * 36500:.1f}%/yr, drop {drop(plain):.1f}%, "
              f"added {gain:.1f}%/yr (whole period {gain_all:.1f}%)")
        for label, (value, passed) in checks.items():
            print(f"  {label:36s} {value:7.2f}  {'pass' if passed else 'FAIL'}")
        print("  by year:", by_year.round(1).to_dict())
        print(f"  bot alone: Sharpe {sharpe(base):.2f}, drop {drop(base):.1f}%; "
              f"with it: {sharpe(mixed):.2f}, {drop(mixed):.1f}%")


if __name__ == "__main__":
    if sys.argv[1:2] == ["heldback"]:
        heldback([int(x) for x in sys.argv[2:]])
    else:
        design()
