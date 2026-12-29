"""The pump ideas that did not work: riding, shorting after the top, spotting early.

    python research/pumps/other_versions.py --until 2026-01-01
"""
import argparse
import functools
import warnings

import numpy as np
import pandas as pd

from common import (DAY, HOUR, LONG, SHORT, bar, coins, for_each_coin, lag, past_max, past_min,
                    past_sum, slippage, spaced, trade)

COST_SHARE = 0.05    # the measured cost level; see README.md
GAP = 3 * DAY


def tables_for(symbol, since, until):
    return [events_in(coin, since) for coin in coins(symbol, until)]


def events_in(coin, since):
    close, slip = coin.close, slippage(coin, COST_SHARE)
    usual = lag(past_sum(coin.volume, 7 * DAY), DAY) / 7
    quiet = lag(past_max(coin.high, 7 * DAY), DAY) / lag(past_min(coin.low, 7 * DAY), DAY) < 1.4
    high = lag(past_max(coin.high, 7 * DAY), 1)
    rows = []

    def add(idea, i, side, stop, trail, hold):
        if coin.start + i < since or i + 2 >= coin.size:
            return
        entry, ahead = coin.open[i + 1], slice(i + 1, i + 1 + GAP)
        net = trade(coin.open, coin.high, coin.low, close, coin.funding, slip, i, side, stop,
                    trail, 0.0, hold)[0]
        rows.append(dict(idea=idea, bar=coin.start + i, net=net,
                         up50=coin.high[ahead].max() / entry > 1.5,
                         down20=coin.low[ahead].min() / entry < 0.8))

    def rise(bars):
        return close / lag(close, bars) - 1

    def busy(bars, times):
        return past_sum(coin.volume, bars) > times * usual * bars / DAY

    for bars, jump, name in ((3, 0.05, "5% in 15 min"), (12, 0.10, "10% in 1 h"),
                             (48, 0.20, "20% in 4 h"), (DAY, 0.50, "50% in 24 h")):
        for i in spaced(quiet & (rise(bars) > jump) & (close > high) & busy(bars, 5), GAP):
            add(f"ride {name}, 10% trail", i, LONG, 0.10, 0.10, 3 * DAY)
            add(f"ride {name}, 20% trail", i, LONG, 0.20, 0.20, 3 * DAY)

    for jump in (0.5, 0.7, 1.0):
        for i in spaced((rise(DAY) > jump) & (coin.high >= high), GAP):
            peak, j = coin.high[max(0, i - DAY):i + 1].max(), i
            last = min(i + GAP, coin.size - 2)
            while j < last and close[j] > 0.85 * peak:
                j += 1
                peak = max(peak, coin.high[j])
            if j < last:
                add(f"short {jump:.0%} day after 15% drop", j, SHORT, 0.5, 0.0, DAY)

    flat = (np.abs(rise(HOUR)) < 0.03) & (past_max(coin.high, HOUR) < 1.08 * past_min(coin.low, HOUR))
    for times in (3, 10, 20):
        for i in spaced(quiet & flat & busy(HOUR, times), GAP):
            add(f"early: {times}x volume, flat price", i, LONG, 0.10, 0.0, 3 * DAY)
    # Every third day at a fixed hour, to compare with.
    clock = (np.arange(coin.size) + coin.start) % GAP == 0
    for i in np.flatnonzero(quiet & flat & clock):
        add("early: any quiet hour", i, LONG, 0.10, 0.0, 3 * DAY)
    return pd.DataFrame(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since", default="2020-01-01")
    parser.add_argument("--until", default="2100-01-01")
    args = parser.parse_args()
    warnings.filterwarnings("ignore", category=RuntimeWarning)
    found = for_each_coin(functools.partial(tables_for, since=bar(args.since), until=bar(args.until)))
    table = found.groupby("idea").agg(trades=("net", "size"), average=("net", "mean"),
                                      median=("net", "median"), won=("net", lambda x: (x > 0).mean()),
                                      up50=("up50", "mean"), down20=("down20", "mean"))
    table.iloc[:, 1:] *= 100
    print(table.round(1).to_string())


if __name__ == "__main__":
    main()
