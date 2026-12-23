"""Try to break the three-strategy portfolio.

    python research/download.py
    python research/stress.py              # every test, about a minute on 4 cores
    python research/stress.py coins jumps  # only these

Nothing here picks settings. Each test changes something the bot cannot control, or
swaps a rule for its neighbours to see whether the result depended on it.
"""
import concurrent.futures as cf
import contextlib
import io
import os
import sys

import numpy as np
import pandas as pd

from download import read_rows
from ideas import COST, PANEL, START, load_market, run, sharpe, summarise
from bot.portfolio import DRIFT_BAND
from bot.safety import MAX_DAILY_LOSS, SHORT_STOP
from bot.signals import (CARRY_DAYS, CARRY_SHARE, MAJORS, MOMENTUM_DAYS, MOMENTUM_SHARE,
                         Market, carry, long_short, momentum, sleeves)

CAPITAL = 5000
# Binance's smallest order in USDT. These are assumptions on the high side, because
# the exchange's rule list can't be read without access to its API.
MIN_ORDER = {"BTCUSDT": 100}
MIN_ORDER_OTHER = 20
RECENT = "2024"


def load_extra(market):
    """Highs, lows, order steps and midnight funding, lined up with the market."""
    panel = pd.read_pickle(PANEL)
    columns = market.close.columns
    return {"high": panel["high"][columns], "low": panel["low"][columns],
            "midnight": panel["midnight_funding"][columns].fillna(0),
            "step": panel["step"].reindex(columns)}


def simulate(market, weights, extra, capital=None, cost=COST, band=DRIFT_BAND,
             stop=SHORT_STOP, stop_slip=0.01, min_order=None):
    """Follow the bot's own trading rules day by day, holding quantities, not weights.

    Positions drift between trades, small drifts are left alone, and shorts close at
    the stop. With `capital`, order steps and minimum order sizes apply as well.
    Returns a table with one row per day."""
    dates = market.close.index
    first = dates.searchsorted(pd.Timestamp(START))
    price = market.close.to_numpy()
    high = extra["high"].to_numpy()
    low = extra["low"].to_numpy()
    funding = market.funding.to_numpy()
    target = weights.fillna(0).to_numpy()
    rounding = capital is not None
    equity = float(capital or 1e6)
    step = extra["step"].to_numpy()
    if min_order is None:
        min_order = np.array([MIN_ORDER.get(c, MIN_ORDER_OTHER) for c in market.close])

    n = price.shape[1]
    held, entry = np.zeros(n), np.zeros(n)
    blocked = np.zeros(n, bool)
    rows, shares = [], []
    for i in range(first - 1, len(dates)):
        start_equity = equity
        stopped, worst = 0, 0.0
        if i >= first:
            before, now = price[i - 1], price[i]
            gone = np.isnan(now)                 # delisted: settled at the last price
            now = np.where(gone, before, now)
            top = np.where(gone, before, high[i])
            bottom = np.where(gone, before, low[i])
            trigger = entry * (1 + stop) if stop else np.full(n, np.inf)
            hit = (held < 0) & (top >= trigger)
            leave = np.where(hit, np.maximum(trigger, before) * (1 + stop_slip), now)
            leave = np.nan_to_num(leave)
            base = np.nan_to_num(before)
            pnl = held * (leave - base) - held * base * funding[i]
            fees = np.abs(held * leave)[hit].sum() * cost
            # Every short at its high and every long at its low, at the same moment.
            # A short that hit its stop is counted at the price it left at.
            peak = np.where(hit, leave, np.nan_to_num(top))
            worst = np.where(held < 0, held * (peak - base),
                             held * (np.nan_to_num(bottom) - base)).sum() / equity
            equity += pnl.sum() - fees
            stopped = int(hit.sum())
            blocked |= hit
            held[hit | gone] = 0
        if dates[i].dayofweek == 0:
            blocked[:] = False

        now = price[i]
        usable = ~np.isnan(now)
        safe = np.where(usable, now, 1.0)
        want = np.where(usable & ~blocked, target[i] * equity / safe, 0.0)
        wanted_value = np.abs(want * safe)
        if rounding:
            want = np.sign(want) * np.floor(np.abs(want) / step + 1e-9) * step
            want[np.abs(want * safe) < min_order] = 0
        change = want - held
        same_side = held * want > 0
        skip = same_side & (np.abs(change) <= band * np.abs(want))
        if rounding:
            skip |= same_side & (np.abs(change * safe) < min_order)
        change[skip] = 0
        new = held + change
        grows = np.abs(new) > np.abs(held)
        fresh = grows & (held * new <= 0)
        added = grows & ~fresh
        entry[fresh] = now[fresh]
        entry[added] = ((entry * np.abs(held) + now * np.abs(change))[added]
                        / np.abs(new)[added])
        traded = np.abs(change * safe).sum()
        equity -= traded * cost
        held = new
        value = held * safe
        shares.append(value / equity)
        rows.append((equity / start_equity - 1, equity, worst, stopped,
                     traded / equity, np.abs(value).sum() / equity,
                     int((held != 0).sum()), int((wanted_value > 1e-6).sum()),
                     np.abs(value - target[i] * equity * usable).sum() / equity))
    table = pd.DataFrame(rows, dates[first - 1:], columns=[
        "ret", "equity", "worst", "stopped", "turnover", "gross", "coins", "wanted", "miss"])
    table = table[START:]
    table.attrs["held"] = pd.DataFrame(shares, dates[first - 1:], market.close.columns)
    return table


def show(title, rows, digits=2):
    print(f"\n{title}\n")
    print(pd.DataFrame(rows).T.round(digits).to_string())


# ---------- tests ----------
def costs(market, extra):
    parts = sleeves(market)
    books = {**parts, "blend": sum(parts.values())}
    rows = {}
    for cost in (0.0008, 0.0015, 0.002, 0.003, 0.004):
        for delay in (0, 1, 2):
            rows[f"{cost:.2%} a side, {delay} day late"] = {
                f"{name} {period}": sharpe(run(market, w, cost, delay)[since:until])
                for name, w in books.items()
                for period, since, until in (("20-23", None, "2023"), ("24+", RECENT, None))}
    show("COSTS AND LATE ENTRIES: Sharpe", rows)
    turnover = {k: w.diff().abs().sum(axis=1)[RECENT:].mean() * 365 for k, w in books.items()}
    print("\nTraded a year since 2024, times capital:",
          {k: round(v, 1) for k, v in turnover.items()})


def realistic(market, extra):
    """What the plain backtest leaves out, added one at a time."""
    parts = sleeves(market)
    weights = sum(parts.values())
    # The bot trades at 00:05, just after the 00:00 funding payment. The backtest
    # hands that payment to the position opened five minutes later.
    shifted = Market.__new__(Market)
    shifted.__dict__.update(market.__dict__)
    shifted.funding = market.funding - extra["midnight"] + extra["midnight"].shift(-1).fillna(0)
    results = {
        "Backtest as published": run(market, weights),
        "Midnight funding to the right day": run(shifted, weights),
        "+ positions drift, 20% band": simulate(shifted, weights, extra, stop=None).ret,
        "+ 50% stop on shorts": simulate(shifted, weights, extra).ret,
        "+ stops fill 10% worse": simulate(shifted, weights, extra, stop_slip=0.1).ret,
        "5,000 USDT, real order sizes": simulate(shifted, weights, extra, CAPITAL).ret,
        "  same, 0.2% cost a side": simulate(shifted, weights, extra, CAPITAL, cost=0.002).ret,
    }
    show("CLOSER TO THE BOT", {k: summarise(v) for k, v in results.items()})
    show("Return by year, %", {k: v.groupby(v.index.year).sum() * 100
                               for k, v in results.items()}, 0)
    show("Each strategy alone, 24+, bot rules, no order sizes",
         {k: summarise(simulate(shifted, w, extra).ret) for k, w in parts.items()})


def coins(market, extra):
    """Rebuild the ranking strategies with random coins missing, and without the best ones."""
    base = {"carry": carry(market) * CARRY_SHARE, "momentum": momentum(market) * MOMENTUM_SHARE}
    trend_weights = sleeves(market)["trend"]
    everything = list(market.close.columns)
    others = [c for c in everything if c not in MAJORS]
    rng = np.random.default_rng(0)

    def rebuild(drop):
        keep = [c for c in everything if c not in set(drop)]
        small = Market(market.close[keep], extra_volume[keep], market.funding[keep])
        c, m = carry(small) * CARRY_SHARE, momentum(small) * MOMENTUM_SHARE
        books = {"carry": c, "momentum": m, "blend": c + m + trend_weights[keep]}
        return {k: run(small, w) for k, w in books.items()}

    extra_volume = pd.read_pickle(PANEL)["volume"]
    draws = [rebuild(rng.choice(others, len(others) // 4, replace=False)) for _ in range(40)]
    rows = {}
    for book in ("carry", "momentum", "blend"):
        for label, since, until in (("20-23", None, "2023"), ("24+", RECENT, None)):
            s = pd.Series([sharpe(d[book][since:until]) for d in draws])
            rows[f"{book} {label}"] = {"worst": s.min(), "5%": s.quantile(.05),
                                       "middle": s.median(), "95%": s.quantile(.95)}
    show("MISSING COINS: Sharpe with a random quarter of all coins removed, 40 tries", rows)

    rows = {}
    for book, w in base.items():
        held = w.shift(1).fillna(0)
        pnl = (held * (market.returns.fillna(0) - market.funding))[RECENT:].sum() * 100
        best = pnl.sort_values(ascending=False)
        rows[book] = {"total %": pnl.sum(), "coins traded": int((held[RECENT:] != 0).any().sum()),
                      "best 5 coins": best[:5].sum(), "best 10": best[:10].sum(),
                      "worst 10": best[-10:].sum()}
        print(f"\n{book}, best and worst since 2024:",
              best.head(4).round(1).to_dict(), best.tail(4).round(1).to_dict())
    show("PROFIT BY COIN since 2024, before costs, % of capital", rows, 1)


def split_carry(market, extra):
    """Where carry's money comes from: collected funding, or price moves."""
    rows = {}
    for name, w in (("carry", carry(market) * CARRY_SHARE),
                    ("momentum", momentum(market) * MOMENTUM_SHARE)):
        held = w.shift(1).fillna(0)
        for leg, h in (("long", held.clip(lower=0)), ("short", held.clip(upper=0))):
            price = (h * market.returns.fillna(0)).sum(axis=1)[START:]
            paid = -(h * market.funding).sum(axis=1)[START:]
            rows[f"{name} {leg}s, price"] = price.groupby(price.index.year).sum() * 100
            rows[f"{name} {leg}s, funding"] = paid.groupby(paid.index.year).sum() * 100
    show("WHERE THE MONEY COMES FROM, % of capital a year, before costs", rows, 1)


def bad_times(market, extra):
    weights = sum(sleeves(market).values())
    sim = simulate(market, weights, extra, CAPITAL)
    r = sim.ret
    months = (1 + r).groupby(r.index.to_period("M")).prod() - 1
    print("\nBAD TIMES, 5,000 USDT account\n")
    print("Worst months %:", (months.sort_values().head(6) * 100).round(1).to_dict())
    print(f"Losing months: {(months < 0).mean():.0%} overall, {(months[RECENT:] < 0).mean():.0%} since 2024")
    equity = (1 + r).cumprod()
    under = equity < equity.cummax()
    streak = under.groupby((~under).cumsum()).sum()
    print("Longest time below an earlier high, days:", int(streak.max()))
    btc = market.returns["BTCUSDT"][START:]
    by_month = (1 + btc).groupby(btc.index.to_period("M")).prod() - 1
    for label, pick in (("BTC's 10 worst months", by_month.nsmallest(10).index),
                        ("BTC's 10 best months", by_month.nlargest(10).index)):
        print(f"Average month during {label}: {months[pick].mean():+.1%}")

    # Shuffle 30-day blocks of the last three years into thousands of possible years.
    rng = np.random.default_rng(0)
    rows = {}
    for label, haircut in (("As tested", 0.0), ("Half the return", 0.5)):
        x = r[RECENT:].to_numpy()
        x = x - x.mean() * haircut
        starts = rng.integers(0, len(x) - 30, (5000, 12))
        paths = x[(starts[..., None] + np.arange(30)).reshape(5000, -1)]
        eq = np.cumprod(1 + paths, axis=1)
        drop = (eq / np.maximum.accumulate(np.maximum(eq, 1), axis=1) - 1).min(axis=1)
        final = eq[:, -1] - 1
        rows[label] = {"middle year %": np.median(final) * 100,
                       "bad year (1 in 20) %": np.quantile(final, .05) * 100,
                       "chance of losing year %": (final < 0).mean() * 100,
                       "chance of 15% drop %": (drop < -.15).mean() * 100,
                       "chance of 30% drop %": (drop < -.30).mean() * 100}
    show("THE NEXT 12 MONTHS, 5,000 shuffled years built from 2024-26", rows, 1)


def jumps(market, extra):
    weights = sum(sleeves(market).values())
    shorts = weights.clip(upper=0).drop(columns=MAJORS)[RECENT:]
    largest = -shorts.min(axis=1)
    print("\nJUMPS IN SHORTED COINS\n")
    print(f"Largest altcoin short on a typical day {largest.median():.1%} of capital, "
          f"at most {largest.max():.1%}. All altcoin shorts together "
          f"{-shorts.sum(axis=1).median():.0%}.")
    rows = {}
    for jump in (0.5, 1, 2, 5):
        rows[f"{jump:+.0%} overnight"] = {
            "typical largest short": -largest.median() * jump * 100,
            "biggest ever short": -largest.max() * jump * 100,
            "three largest at once": shorts.apply(lambda s: s.nsmallest(3).sum(), axis=1).median()
            * jump * 100}
    show("Loss in % of capital if a price gaps straight through the stop", rows, 1)
    held = weights.shift(1).fillna(0)
    rise = (extra["high"] / market.close.shift(1) - 1).where(held < 0).drop(columns=MAJORS)
    for size in (0.3, 0.5, 1.0):
        hits = (rise[RECENT:] >= size).sum().sum()
        print(f"Shorts that rose {size:.0%} or more within a day since 2024: {hits}")
    for stop, slip in ((None, 0), (SHORT_STOP, .01), (SHORT_STOP, .1), (SHORT_STOP, .3)):
        sim = simulate(market, weights, extra, CAPITAL, stop=stop, stop_slip=slip)
        print(f"Stop {stop}, slip {slip:.0%}: Sharpe 24+ {sharpe(sim.ret[RECENT:]):.2f}, "
              f"worst day {sim.ret.min():.1%}, stops hit {sim.stopped.sum()} "
              f"({sim.stopped[RECENT:].sum()} since 2024)")
    sim = simulate(market, weights, extra, CAPITAL)
    bad = sim.worst[sim.worst <= -MAX_DAILY_LOSS]
    print(f"\nDays when the {MAX_DAILY_LOSS:.0%} daily limit could have been reached if every coin "
          f"hit its worst price at the same moment: {len(bad)}")
    print(pd.DataFrame({"worst case %": bad * 100, "actual close %": sim.ret[bad.index] * 100})
          .round(1).to_string())


def sizes(market, extra):
    weights = sum(sleeves(market).values())
    late = weights[RECENT:].reindex(weights.index).fillna(0)
    planned = late.abs().sum(axis=1)[RECENT:][:365].mean()
    rows = {}
    for smallest in (5, MIN_ORDER_OTHER):
        floor = np.array([MIN_ORDER.get(c, smallest) for c in market.close])
        for capital in (1000, 2000, 5000, 10000, 50000):
            s = simulate(market, late, extra, capital, min_order=floor)[RECENT:]
            year = s[:365]
            rows[f"{capital:,} USDT, smallest order {smallest}"] = {
                "coins wanted": year.wanted.mean(), "coins held": year.coins.mean(),
                "off target %": year.miss.mean() / planned * 100,
                "sharpe 24+": sharpe(s.ret), "%/yr 24+": s.ret.mean() * 36500}
    show("ORDER SIZES: trading starts in 2024. First year's positions, and results since", rows)
    last = market.close.iloc[-1]
    today = weights.iloc[-1]
    today = today[today != 0] * CAPITAL
    lot = (extra["step"] * last)[today.index]
    print(f"\nPlan on {market.close.index[-1]:%Y-%m-%d} with {CAPITAL:,} USDT: {len(today)} positions, "
          f"{(today.abs() < 5).sum()} under 5 USDT, {(today.abs() < 20).sum()} under 20 USDT, "
          f"{(lot > 0.2 * today.abs()).sum()} where one step is over 20% of the position")
    print("Sizes in USDT:", today.abs().describe()[["min", "25%", "50%", "75%", "max"]].round(0).to_dict())


def neighbours(market, extra):
    """Same idea, slightly different rule. A real effect should not care much."""
    rows, detail = {}, {}
    for name, score, days in (
            ("carry", lambda d: -market.funding.rolling(d).mean(), CARRY_DAYS),
            ("momentum", lambda d: market.close / market.close.shift(d), MOMENTUM_DAYS)):
        found = {"20-23": [], "24+": []}

        def book(n=50, weekday=0, share=0.2, days=days):
            universe = market.top(n)
            w = sum(long_short(market, score(d), universe, weekday, share)
                    for d in days) / len(days)
            r = run(market, w)
            pair = sharpe(r[:"2023"]), sharpe(r[RECENT:])
            found["20-23"].append(pair[0])
            found["24+"].append(pair[1])
            return pair
        for weekday, day in enumerate(("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")):
            detail[f"{name}, {day} close"] = book(weekday=weekday)
        for n in (20, 30, 80, 120):
            detail[f"{name}, top {n}"] = book(n=n)
        for share in (0.1, 0.3):
            detail[f"{name}, best/worst {share:.0%}"] = book(share=share)
        for d in days:
            detail[f"{name}, {d}-day only"] = book(days=[d])
        for label, values in found.items():
            v = pd.Series(values)
            rows[f"{name} {label}"] = {"published": v[0], "worst": v.min(), "middle": v.median(),
                                       "best": v.max(), "variants": len(v)}
    show("NEIGHBOURING RULES: Sharpe", rows)
    show("Detail", {k: dict(zip(("20-23", "24+"), v)) for k, v in detail.items()})


def alpha(y, x, lags=10):
    """Yearly return of y that x does not explain, with its Newey-West t-value."""
    X = np.column_stack([np.ones(len(x)), x])
    beta = np.linalg.lstsq(X, y, rcond=None)[0]
    e = (y - X @ beta)[:, None] * X
    middle = e.T @ e
    for k in range(1, lags + 1):
        g = e[k:].T @ e[:-k]
        middle += (1 - k / (lags + 1)) * (g + g.T)
    inverse = np.linalg.inv(X.T @ X)
    se = np.sqrt((inverse @ middle @ inverse)[0, 0])
    return beta[0] * 36500, beta[0] / se


def mix(market, extra):
    """Does each strategy earn its place? Every mix is compared at the same risk."""
    parts = sleeves(market)
    names = list(parts)
    for label, kwargs in (("0.08% a side", {}), ("0.2% a side, a day late",
                                               {"cost": 0.002, "delay": 1})):
        r = pd.DataFrame({k: run(market, w, **kwargs) for k, w in parts.items()})
        rows = {}
        for name in names:
            others = [n for n in names if n != name]
            for period, x in (("all", r), ("24+", r[RECENT:])):
                a, t = alpha(x[name].to_numpy(), x[others].to_numpy())
                rows[f"{name} {period}"] = {"alone Sharpe": sharpe(x[name]),
                                            "adds %/yr": a, "t-value": t}
        show(f"WHAT EACH ONE ADDS TO THE OTHER TWO, {label}", rows)

        mixes = {"all three": parts, "without momentum": {k: parts[k] for k in ("trend", "carry")},
                 "without trend": {k: parts[k] for k in ("carry", "momentum")},
                 "without carry": {k: parts[k] for k in ("trend", "momentum")}}
        returns = {k: run(market, sum(v.values()), **kwargs) for k, v in mixes.items()}
        base_vol = returns["all three"].std()
        rows = {}
        for k, x in returns.items():
            rows[k] = {**summarise(x * base_vol / x.std()),
                       "worst drop as is %": summarise(x)["worst drop %"]}
        show(f"MIXES scaled to the same risk, {label}", rows)

        frame = pd.DataFrame(returns)
        real = {k: simulate(market, sum(v.values()), extra, CAPITAL,
                            cost=kwargs.get("cost", COST)) for k, v in mixes.items()}
        show(f"MIXES as the bot would trade them with {CAPITAL:,} USDT, no added delay, {label[:5]}",
             {k: {**summarise(x.ret), "coins held": x.coins[RECENT:].mean(),
                  "coins wanted": x.wanted[RECENT:].mean()} for k, x in real.items()})
        share = r.cov().sum() / r.cov().to_numpy().sum()
        print("\nShare of the portfolio's risk:", share.round(2).to_dict())
        rng = np.random.default_rng(0)
        for period, x in (("2020-26", frame), ("2024-26", frame[RECENT:])):
            v = x.to_numpy()
            starts = rng.integers(0, len(v) - 30, (3000, len(v) // 30))
            index = (starts[..., None] + np.arange(30)).reshape(3000, -1)
            draws = np.stack([v[i].mean(0) / v[i].std(0) for i in index]) * 365 ** .5
            for col, k in enumerate(frame.columns[1:], 1):
                d = draws[:, 0] - draws[:, col]
                print(f"{period} Sharpe of all three minus {k}: {d.mean():+.2f} "
                      f"(90% range {np.quantile(d, .05):+.2f} to {np.quantile(d, .95):+.2f}, "
                      f"better in {(d > 0).mean():.0%})")


def guards(market, extra):
    """Two faults in the ranking code, and what guarding against them changes."""
    universe = market.top()
    frozen = ((market.vol == 0) & universe)[START:]
    print("FAULTS IN THE RANKING\n")
    print("Coins with no price movement for 30 days while ranked:",
          {c: str(frozen.index[frozen[c]][0].date()) for c in frozen.columns[frozen.any()]})
    ranking = carry(market)
    net = ranking.sum(axis=1)[START:]
    print("Days when carry was over 20 points more long than short, or the reverse:",
          int((net.abs() > .2).sum()))
    for days in CARRY_DAYS:
        score = (-market.funding.rolling(days).mean()).where(universe & market.vol.notna())
        percentile = score.rank(axis=1, pct=True)[START:]
        count = (percentile <= 0.2).sum(axis=1)[percentile.index.dayofweek == 0]
        print(f"Weeks out of {len(count)} with 5 or fewer shorts, {days}-day funding: "
              f"{(count <= 5).sum()} (none at all: {(count == 0).sum()})")

    fixed = Market.__new__(Market)
    fixed.__dict__.update(market.__dict__)
    fixed.vol = market.vol.where(market.vol > 0)
    rows = {}
    for label, m in (("as is", market), ("frozen coins left out", fixed)):
        w = sum(sleeves(m).values())
        for cap in (None, 0.05):
            capped = w.copy()
            if cap:
                others = w.columns.difference(MAJORS)
                capped[others] = w[others].clip(-cap, cap)
            alts = capped.drop(columns=MAJORS)[START:]
            rows[label + (f", {cap:.0%} cap per altcoin" if cap else "")] = {
                **summarise(simulate(m, capped, extra, CAPITAL).ret),
                "largest altcoin %": alts.abs().max().max() * 100,
                "days capped": int((w.drop(columns=MAJORS)[START:].abs() > (cap or 1)).any(axis=1).sum())}
    show("Effect on the blend, 5,000 USDT account", rows)


def dead_days(market, extra):
    """Binance's files repeat the last price after a coin stops trading, and can reuse
    its symbol for a new contract later. Blank the dead days, split at each stop, rerun."""
    volume = pd.read_pickle(PANEL)["volume"][market.close.columns]
    traded = (volume > 0) & market.close.notna()
    resumed = traded & ~traded.shift(1, fill_value=False) & (traded.cumsum() > 1)
    resumed.loc["2022-03-01"] = False    # the archive lacks 26-28 February 2022 for every coin
    contract = resumed.cumsum()
    held = sum(sleeves(market).values()).shift(1).fillna(0)
    jump = market.returns.abs().where(resumed & (held != 0)).max().max()
    print("Largest price jump booked by a held coin when its symbol restarted:",
          "none" if np.isnan(jump) else f"{jump:.0%}")
    print("Coin-days held after a coin had stopped trading:",
          int(((held != 0) & ~traded)[START:].sum().sum()))

    def split(frame):
        parts, last = {}, contract.max()
        for c in frame:
            for k in contract[c][traded[c]].unique():
                name = c if k == last[c] else f"{c}#{k}"
                parts[name] = frame[c].where(traded[c] & (contract[c] == k))
        return pd.DataFrame(parts)

    clean = Market(split(market.close), split(volume), split(market.funding))
    names = [c.split("#")[0] for c in clean.close]
    clean_extra = {"high": split(extra["high"]), "low": split(extra["low"]),
                   "step": extra["step"].reindex(names).set_axis(clean.close.columns)}
    rows = {}
    for label, m, e in (("as published", market, extra), ("dead days removed", clean, clean_extra)):
        parts = sleeves(m)
        for mix_name, w in (("all three", sum(parts.values())),
                            ("without momentum", parts["trend"] + parts["carry"])):
            rows[f"{mix_name}, {label}"] = summarise(simulate(m, w, e, CAPITAL).ret)
    show("Bot rules, 5,000 USDT", rows)
    r = pd.DataFrame({k: run(clean, w) for k, w in sleeves(clean).items()})
    a, t = alpha(r["momentum"].to_numpy(), r[["trend", "carry"]].to_numpy())
    print(f"\nMomentum adds {a:.1f}% a year with dead days removed, t-value {t:.2f}")


def limits(market, extra):
    """Replay the most violent days in 5-minute steps against the daily loss limit."""
    weights = sum(sleeves(market).values())
    sim = simulate(market, weights, extra, CAPITAL)
    held = sim.attrs["held"]
    days = sim.index[sim.worst <= -MAX_DAILY_LOSS]
    jobs = {}
    with cf.ThreadPoolExecutor(32) as pool:
        for day in days:
            before = held.loc[day - pd.Timedelta(days=1)]
            for coin in before.index[before != 0]:
                jobs[day, coin] = pool.submit(five_minutes, coin, day)
    rows = {}
    for day in days:
        before = held.loc[day - pd.Timedelta(days=1)]
        start = market.close.loc[day - pd.Timedelta(days=1)]
        moves = pd.DataFrame({c: jobs[day, c].result() / start[c] - 1
                              for c in before.index[before != 0]}).ffill().fillna(0)
        path = (moves * before[moves.columns]).sum(axis=1)
        # The limit needs two checks in a row.
        both = np.maximum(path, path.shift(1))
        rows[f"{day:%Y-%m-%d}"] = {"lowest %": path.min() * 100, "at the close %": path.iloc[-1] * 100,
                                   "limit hit": bool((both <= -MAX_DAILY_LOSS).any())}
    show(f"DAILY LOSS LIMIT ({MAX_DAILY_LOSS:.0%}), most violent days in 5-minute steps, "
         "no stops assumed", rows, 1)


def five_minutes(coin, day):
    name = f"{coin}-5m-{day:%Y-%m-%d}"
    cached = PANEL.parent / "intraday" / f"{name}.pkl"
    if not cached.is_file():
        rows = read_rows(f"data/futures/um/daily/klines/{coin}/5m/{name}.zip")
        cached.parent.mkdir(exist_ok=True)
        pd.Series([float(r[4]) for r in rows],
                  pd.to_datetime([int(r[0]) for r in rows], unit="ms")).to_pickle(cached)
    return pd.read_pickle(cached)


TESTS = {f.__name__: f for f in (costs, realistic, coins, split_carry, bad_times, jumps,
                                 sizes, neighbours, mix, guards,
                                 dead_days, limits)}


def run_test(name):
    market = load_market()
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        TESTS[name](market, load_extra(market))
    return out.getvalue()


def main():
    names = sys.argv[1:] or list(TESTS)
    with cf.ProcessPoolExecutor(min(len(names), os.cpu_count())) as pool:
        for text in pool.map(run_test, names):
            print(text, flush=True)


if __name__ == "__main__":
    main()
