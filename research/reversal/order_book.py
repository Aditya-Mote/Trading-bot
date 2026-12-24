"""Do piled-up sell orders make the trade better? Uses Binance's order book totals.

    python research/reversal/order_book.py

Binance publishes the orders within 1 to 5% of the price every 30 seconds from January 2023.
See PLAN.md for the two measures and the test.
"""
import io
import multiprocessing as mp
import urllib.error
import zipfile
from urllib.parse import quote

import numpy as np
import pandas as pd

from reversal import CHECK_END, load, summary, t_value, when
from common import BAR_MS
from download import BUCKET, fetch

RULE = "50% 1h clear 15m target 4% stop 8%"
MINUTES = 15


def snapshots(symbol, day):
    name = f"{symbol}-bookDepth-{day:%Y-%m-%d}"
    try:
        raw = fetch(f"{BUCKET}/" + quote(
            f"data/futures/um/daily/bookDepth/{symbol}/{name}.zip"))
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return pd.DataFrame(columns=["timestamp", "percentage", "notional"])
        raise
    table = pd.read_csv(zipfile.ZipFile(io.BytesIO(raw)).open(f"{name}.csv"),
                        usecols=["timestamp", "percentage", "notional"])
    return table.assign(timestamp=pd.to_datetime(table.timestamp))


def book_before(trade):
    """(sell pile, low buyers) over the minutes before the entry; NaN without data."""
    symbol, signal = trade
    end = pd.Timestamp((signal + 1) * BAR_MS, unit="ms")
    begin = end - pd.Timedelta(minutes=MINUTES)
    days = sorted({begin.normalize(), (end - pd.Timedelta(seconds=1)).normalize()})
    table = pd.concat([snapshots(symbol, day) for day in days])
    table = table[(table.timestamp >= begin) & (table.timestamp < end)]
    if table.empty:
        return np.nan, np.nan
    book = table.pivot_table(index="timestamp", columns="percentage", values="notional")
    return (book[5] / book[-5]).median(), (1 - book[-2] / book[-5]).median()


def difference_t(trades, signal):
    """t-value of the average with the signal minus the average without it, by day."""
    parts = []
    for group in (trades[signal], trades[~signal]):
        parts.append((group.measured.mean(), group.measured.mean() / t_value(group, "measured")))
    (yes, yes_error), (no, no_error) = parts
    return (yes - no) / np.hypot(yes_error, no_error)


def main():
    trades = load("2023-01-01", CHECK_END)
    trades = trades[trades.rule == RULE].reset_index(drop=True)
    with mp.Pool(48) as pool:
        books = pool.map(book_before, list(zip(trades.symbol, trades.bar)), chunksize=1)
    trades[["sell_pile", "low_buyers"]] = books
    print(f"{RULE}: {len(trades)} trades, {trades.sell_pile.notna().sum()} with order book data")
    trades = trades.dropna()
    early = when(trades.bar).year <= 2024
    limits = trades.loc[early, ["sell_pile", "low_buyers"]].median()
    print("2023-24 medians:", limits.round(3).to_dict())
    piled, low = trades.sell_pile > limits.sell_pile, trades.low_buyers > limits.low_buyers
    pd.set_option("display.width", 200)
    for name, signal in (("both (the test)", piled & low), ("sell pile", piled),
                         ("low buyers", low)):
        print(f"\n{name}: t of the difference {difference_t(trades, signal):.1f}")
        table = {(period, "yes" if value else "no"): summary(trades[part & (signal == value)])
                 for period, part in (("2023-24", early), ("2025-26", ~early))
                 for value in (True, False)}
        print(pd.DataFrame(table).T.round(1).to_string())
    return trades


if __name__ == "__main__":
    main()
