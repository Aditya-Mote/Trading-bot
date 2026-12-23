"""What did selling $2,000 right after a spike really cost? Checks past trades one by one.

    python research/pumps/fade_spikes.py --until 2026-01-01 --save trades.pkl
    python research/pumps/measure_costs.py trades.pkl
"""
import io
import multiprocessing as mp
import sys
import zipfile

import numpy as np
import pandas as pd

from common import BAR_MS, when
from download import BUCKET, fetch

SAMPLE, DOLLARS = 200, 2000


def cost(trade):
    """Sale price against the price at the signal, for orders sent 2 and 5 seconds later."""
    symbol, signal = trade
    moment = (signal + 1) * BAR_MS
    day = f"{when(signal + 1):%Y-%m-%d}"
    url = f"{BUCKET}/data/futures/um/daily/aggTrades/{symbol}/{symbol}-aggTrades-{day}.zip"
    try:
        archive = zipfile.ZipFile(io.BytesIO(fetch(url, attempts=3)))
    except Exception as error:
        print(f"skipped {symbol} {day}: {error}")
        return None
    names = ["id", "price", "quantity", "first", "last", "time", "seller_aggressive"]
    tape = pd.read_csv(archive.open(archive.namelist()[0]), names=names, header=None,
                       dtype=str, usecols=["price", "quantity", "time", "seller_aggressive"])
    tape = tape[tape.time.str.isdigit()]
    tape = tape.assign(price=tape.price.astype(float), quantity=tape.quantity.astype(float),
                       time=tape.time.astype("int64"))
    before = tape[tape.time < moment]
    if before.empty:
        return None
    result = {}
    for delay in (2, 5):
        sold = tape[(tape.time >= moment + delay * 1000)
                    & (tape.seller_aggressive.str.lower() == "true")]
        value = sold.price * sold.quantity
        sold = sold[value.cumsum().shift(fill_value=0) < DOLLARS]
        if sold.empty:
            return None
        average = np.average(sold.price, weights=sold.quantity)
        result[f"{delay} s later"] = 100 * (1 - average / before.price.iloc[-1])
    return result


def main():
    trades = pd.read_pickle(sys.argv[1])
    trades = trades[when(trades.bar).year >= 2023].sample(SAMPLE, random_state=0)
    with mp.Pool(8) as pool:
        costs = [c for c in pool.imap_unordered(cost, zip(trades.symbol, trades.bar)) if c]
    print(f"cost in % of price, {len(costs)} trades")
    print(pd.DataFrame(costs).describe(percentiles=[0.5, 0.9]).round(2).to_string())


if __name__ == "__main__":
    main()
