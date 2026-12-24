"""Backtest: short a pumped coin after its first clear red candle, at 5x.

    python research/reversal/reversal.py --design     # all combinations, 2020-2024
    python research/reversal/reversal.py --check NAME [NAME ...]    # 2025 to November 2026

The rules and the data split are in PLAN.md. Needs research/pumps/download.py to have run.
"""
import argparse
import functools
import itertools
import pathlib
import sys
import warnings

import numba as nb
import numpy as np
import pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "pumps"))
from common import (DAY, HOUR, bar, coins, for_each_coin, lag, slippage, spaced,  # noqa: E402
                    when)
from fade_spikes import COSTS, t_value  # noqa: E402

DESIGN_END, CHECK_END = "2025-01-01", "2026-12-01"
PUMPS = (0.5, 0.7, 1.0)
CANDLES = {"1h": HOUR, "2h": 2 * HOUR, "4h": 4 * HOUR}
BIG_FALL = 0.05
ENTRIES = ("now", "15m")
TARGETS = {"2%": 0.02, "3%": 0.03, "4%": 0.04}
STOPS = ("4%", "8%", "peak", "none")
PUMP_GAP, WAIT_RED, WAIT_ENTRY, HOLD = 3 * DAY, 2 * DAY, 4 * HOUR, DAY
QUARTER = 3                      # 15 minutes in five-minute bars
LEVERAGE, LIQUIDATION = 5, 0.175
TAKER, MAKER = 0.0005, 0.0002
MAIN = "100% 1h clear 15m target 4% stop 8%"


@nb.njit(cache=True)
def short(open_, high, low, close, funding, slip, signal, target, stop_price):
    """Short at the open after bar `signal`; return (profit as a share of price, exit bar, how).

    stop_price is 0 for no stop. A bar that touches both the stop and the target counts as
    a stop. how: 0 time, 1 target, 2 stop, 3 liquidated."""
    first = signal + 1
    entry = open_[first] * (1 - slip[signal])
    ruin = entry * (1 + LIQUIDATION)
    goal = entry * (1 - target)
    paid = 0.0
    last = min(first + HOLD - 1, len(close) - 1)
    for i in range(first, last + 1):
        if i > first:                # funding is charged at the start of the bar
            paid += funding[i] * open_[i] / entry
        if 0 < stop_price < ruin and high[i] >= stop_price and open_[i] < ruin:
            fill = max(stop_price, open_[i]) * (1 + 2 * slip[i])
            loss = 1 - fill / entry + paid - TAKER * (1 + fill / entry)
            return max(loss, -1 / LEVERAGE - TAKER), i, 2
        if high[i] >= ruin:
            return -1 / LEVERAGE - TAKER, i, 3
        if target > 0 and low[i] <= goal * 0.999:
            return target + paid - TAKER - MAKER * (1 - target), i, 1
    fill = close[last] * (1 + slip[last])
    result = 1 - fill / entry + paid - TAKER * (1 + fill / entry)
    return max(result, -1 / LEVERAGE - TAKER), last, 0


@nb.njit(cache=True)
def candle(open_, high, low, close, end, size):
    begin = end - size + 1
    return open_[begin], high[begin:end + 1].max(), low[begin:end + 1].min(), close[end]


@nb.njit(cache=True)
def turned(open_, high, low, close, end, size):
    """How far a red candle ending at bar `end` fell, or 0 if it held the previous low."""
    first, _, _, last = candle(open_, high, low, close, end, size)
    before = candle(open_, high, low, close, end - size, size)[2]
    return 1 - last / first if last < first and last < before else 0.0


@nb.njit(cache=True)
def first_red(open_, high, low, close, start, pump, size, fall):
    """The bar closing the first red candle after bar `pump`, or -1."""
    floor = close[pump - DAY]
    peak = high[pump - DAY:pump + 1].max()
    for i in range(pump + 1, min(pump + WAIT_RED, len(close) - 2) + 1):
        peak = max(peak, high[i])
        if (start + i + 1) % size:
            continue
        if close[i] < (floor + peak) / 2:
            return -1
        drop = turned(open_, high, low, close, i, size)
        if drop > 0 and drop >= fall:
            return i
    return -1


@nb.njit(cache=True)
def quarter_entry(open_, high, low, close, start, red, peak):
    for i in range(red + 1, min(red + WAIT_ENTRY, len(close) - 2) + 1):
        if high[i] > peak:
            return -1
        if (start + i + 1) % QUARTER == 0 and turned(open_, high, low, close, i, QUARTER) > 0:
            return i
    return -1


def pumps(coin, rise):
    crossed = coin.close / lag(coin.close, DAY) - 1 >= rise
    return spaced(crossed, PUMP_GAP)


def entries(coin, rise):
    """(setup name, signal bar, pump's high so far) for every way of entering each pump."""
    candles = coin.open, coin.high, coin.low, coin.close, coin.start
    for pump in pumps(coin, rise):
        def peak(i):
            return coin.high[pump - DAY:i + 1].max()
        yield f"{rise:.0%} at once", pump, peak(pump)
        for (name, size), (kind, fall) in itertools.product(
                CANDLES.items(), (("clear", 0.0), ("big", BIG_FALL))):
            red = first_red(*candles, pump, size, fall)
            if red < 0:
                continue
            yield f"{rise:.0%} {name} {kind} now", red, peak(red)
            entry = quarter_entry(*candles, red, peak(red))
            if entry >= 0:
                yield f"{rise:.0%} {name} {kind} 15m", entry, peak(entry)


def trades_in(coin, since):
    costs = {name: slippage(coin, share) for name, share in COSTS.items()}
    rows = []
    for rise in PUMPS:
        for setup, i, peak in entries(coin, rise):
            if coin.start + i < since or i + 2 >= coin.size:
                continue
            for (goal, target), stop in itertools.product(TARGETS.items(), STOPS):
                price = coin.open[i + 1]
                level = {"4%": price * 1.04, "8%": price * 1.08, "peak": peak * 1.01,
                         "none": 0.0}[stop]
                row = dict(rule=f"{setup} target {goal} stop {stop}", symbol=coin.symbol,
                           bar=coin.start + i)
                for name, slip in costs.items():
                    row[name], exit_bar, how = short(coin.open, coin.high, coin.low, coin.close,
                                                     coin.funding, slip, i, target, level)
                    if name == "measured":
                        row |= dict(exit=coin.start + exit_bar, how=how)
                rows.append(row)
    return pd.DataFrame(rows)


def tables_for(symbol, since, until):
    return [trades_in(coin, since) for coin in coins(symbol, until)]


def load(since, until):
    warnings.filterwarnings("ignore", category=RuntimeWarning)
    return for_each_coin(functools.partial(tables_for, since=bar(since), until=bar(until)))


def summary(trades):
    """Averages in % of the money put in, that is five times the price move."""
    margin = 100 * LEVERAGE
    win = margin * trades.measured[trades.measured > 0].mean()
    loss = -margin * trades.measured[trades.measured <= 0].mean()
    return pd.Series(dict(
        trades=len(trades), average=margin * trades.measured.mean(),
        harsh=margin * trades.harsh.mean(), t=t_value(trades, "measured"),
        won=100 * (trades.measured > 0).mean(), break_even=100 * loss / (loss + win), hit_target=100 * (trades.how == 1).mean(),
        stopped=100 * (trades.how == 2).mean(), liquidated=100 * (trades.how == 3).mean(),
        average_win=win, average_loss=-loss))


def yearly(trades):
    return trades.groupby(when(trades.bar).year).apply(summary).round(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--design", action="store_true")
    group.add_argument("--check", nargs="+", metavar="NAME")
    parser.add_argument("--save")
    args = parser.parse_args()
    pd.set_option("display.width", 200)
    trades = load("2020-01-01", DESIGN_END) if args.design else load(DESIGN_END, CHECK_END)
    if args.check:
        trades = trades[trades.rule.isin(args.check)]
    if args.save:
        trades.to_pickle(args.save)
    if args.design:
        table = trades.groupby("rule").apply(summary).sort_values("t", ascending=False)
        print(table.round(1).to_string())
        print(f"\n{MAIN}\n{yearly(trades[trades.rule == MAIN]).to_string()}")
    else:
        for name in args.check:
            chosen = trades[trades.rule == name]
            print(f"\n{name}\n{summary(chosen).round(2).to_string()}\n{yearly(chosen).to_string()}")


if __name__ == "__main__":
    main()
