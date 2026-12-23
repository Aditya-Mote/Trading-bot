"""Backtest: short a sudden spike in a coin that had been quiet.

    python research/pumps/fade_spikes.py --until 2026-01-01    # what the rule was chosen on
    python research/pumps/fade_spikes.py --since 2026-01-01    # held-back data

The numbers in RULE are the whole strategy. bot/spikes.py trades the same rule.
"""
import argparse
import functools
import sys
import pathlib
import warnings

import numpy as np
import pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
from bot.spike_rule import RULE  # noqa: E402
from common import (DAY, SHORT, Coin, bar, for_each_coin, lag, past_max,  # noqa: E402
                    past_min, past_sum, slippage, spaced, trade, when)

COSTS = {"measured": 0.05, "harsh": 0.15}   # slippage as a share of candle size


def signals(coin):
    """Bars at whose close the rule says to short."""
    close = coin.close
    top, bottom = lag(past_max(coin.high, 7 * DAY), DAY), lag(past_min(coin.low, 7 * DAY), DAY)
    jumped = np.zeros(coin.size, bool)
    for bars, rise in RULE.jumps:
        jumped |= close / lag(close, bars) - 1 > rise
    quiet = top / bottom - 1 < RULE.quiet_range
    new_high = coin.high >= lag(past_max(coin.high, 7 * DAY), 1)
    old = np.arange(coin.size) > RULE.min_age_days * DAY
    # The cooldown counts every spike, so a repeat spike in a busy coin is not "first".
    first = spaced(jumped & new_high, RULE.cooldown_days * DAY)
    return first[(quiet & old)[first]]


def trades_for(symbol, since, until):
    coin = Coin(symbol, until)
    if coin.size < 15 * DAY or not coin.is_crypto:
        return None
    usual = lag(past_sum(coin.volume, 7 * DAY), DAY) / 7
    costs = {name: slippage(coin, share) for name, share in COSTS.items()}
    rows = []
    for i in signals(coin):
        if coin.start + i < since or i + 2 >= coin.size:
            continue
        row = dict(symbol=symbol, bar=coin.start + i, usual_volume=usual[i])
        for name, slip in costs.items():
            net, exit_bar, worst, funding = trade(
                coin.open, coin.high, coin.low, coin.close, coin.funding, slip, i, SHORT,
                RULE.stop, 0.0, 0.0, RULE.hold_bars)
            row[name] = net
        rows.append(row | dict(exit=coin.start + exit_bar, worst=worst, funding=funding,
                               cut_short=exit_bar == coin.size - 1))
    return pd.DataFrame(rows)


def portfolio(trades, column):
    """Daily returns: a fixed share of capital per trade, at most max_open at once."""
    taken, open_until = [], []
    for row in trades.sort_values("bar").itertuples():
        open_until = [e for e in open_until if e > row.bar]
        if len(open_until) < RULE.max_open:
            open_until.append(row.exit)
            taken.append((row.exit // DAY, RULE.share * getattr(row, column)))
    taken = pd.DataFrame(taken, columns=["day", "gain"])
    days = range(trades.bar.min() // DAY, trades.exit.max() // DAY + 1)
    return taken.groupby("day").gain.sum().reindex(days, fill_value=0.0), len(taken)


def t_value(trades, column):
    """Trades on the same day are not independent, so whole days are the unit."""
    mean = trades[column].mean()
    day = (trades[column] - mean).groupby(trades.bar // DAY).sum()
    return mean / (np.sqrt((day**2).sum()) / len(trades))


def report(trades):
    trades = trades.assign(year=when(trades.bar).year)
    for column in COSTS:
        table = trades.groupby("year")[column].agg(
            trades="count", average="mean", median="median", won=lambda x: (x > 0).mean(),
            worst="min")
        table.loc["all"] = [len(trades), trades[column].mean(), trades[column].median(),
                            (trades[column] > 0).mean(), trades[column].min()]
        print(f"\n{column} costs, t = {t_value(trades, column):.1f}")
        table.iloc[:, 1:] *= 100
        print(table.round(1).to_string())
        daily, taken = portfolio(trades, column)
        equity = daily.cumsum()
        drop = (equity - equity.cummax()).min()
        print(f"portfolio, {RULE.share:.0%} per trade, {taken} taken: "
              f"{daily.mean() * 36500:.1f}% a year, Sharpe {daily.mean() / daily.std() * 365**.5:.2f}, "
              f"worst drop {drop:.1%}, worst day {daily.min():.1%}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since", default="2020-01-01")
    parser.add_argument("--until", default="2100-01-01")
    parser.add_argument("--save")
    args = parser.parse_args()
    warnings.filterwarnings("ignore", category=RuntimeWarning)
    trades = for_each_coin(functools.partial(trades_for, since=bar(args.since),
                                             until=bar(args.until)))
    if args.save:
        trades.to_pickle(args.save)
    report(trades)


if __name__ == "__main__":
    main()
