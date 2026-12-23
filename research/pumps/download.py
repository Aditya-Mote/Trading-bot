"""Download five-minute candles and funding for every Binance USDT perpetual.

Delisted coins are included, which matters here: many pumped coins are later removed.
Reads Binance's public data bucket, so no API key is needed. About 6 GB is downloaded
and one file per coin is kept in research/pumps/data/.

    python research/pumps/download.py
"""
import concurrent.futures as cf
import io
import multiprocessing as mp
import pathlib
import re
import time
import urllib.error
import urllib.request
import zipfile
from urllib.parse import quote

import numpy as np

BUCKET = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
ROOT = "data/futures/um/monthly/"
DATA = pathlib.Path(__file__).parent / "data"
BAR_MS = 300_000
THREADS = 12     # per process
PROCESSES = 16   # mostly waiting on the network


def fetch(url, attempts=6):
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code == 404 or attempt == attempts - 1:
                raise
        except Exception:
            if attempt == attempts - 1:
                raise
        time.sleep(1 + attempt)


def list_bucket(prefix, folders=False):
    """Every key (or sub-folder) under a prefix, following pagination."""
    pattern = (r"<CommonPrefixes><Prefix>([^<]*)</Prefix>" if folders
               else r"<Key>([^<]*)</Key>")
    found, marker = [], ""
    while True:
        url = f"{BUCKET}?prefix={quote(prefix)}&max-keys=1000"
        if folders:
            url += "&delimiter=/"
        if marker:
            url += f"&marker={quote(marker)}"
        page = fetch(url).decode()
        items = re.findall(pattern, page)
        found += items
        if "<IsTruncated>true" not in page or not items:
            return found
        marker = items[-1]


def read_table(key, columns):
    """The chosen columns of a zipped CSV, with or without a header row."""
    archive = zipfile.ZipFile(io.BytesIO(fetch(f"{BUCKET}/{quote(key)}")))
    text = archive.read(archive.namelist()[0])
    skip = 0 if text[:1].isdigit() else 1
    return np.loadtxt(io.BytesIO(text), delimiter=",", skiprows=skip,
                      usecols=columns, ndmin=2)


def save_symbol(symbol):
    path = DATA / f"{symbol}.npz"
    if path.exists():
        return symbol, 0
    keys = [k for k in list_bucket(f"{ROOT}klines/{symbol}/5m/") if k.endswith(".zip")]
    rates = [k for k in list_bucket(f"{ROOT}fundingRate/{symbol}/") if k.endswith(".zip")]
    if not keys:
        return symbol, 0
    with cf.ThreadPoolExecutor(THREADS) as pool:
        # open time, open, high, low, close, quote volume, trades, taker buy quote volume
        bars = np.concatenate(list(pool.map(
            lambda k: read_table(k, (0, 1, 2, 3, 4, 7, 8, 10)), keys)))
        funding = list(pool.map(lambda k: read_table(k, (0, 2)), rates))
    funding = np.concatenate(funding) if funding else np.zeros((0, 2))
    _, first = np.unique(bars[:, 0], return_index=True)
    bars = bars[first]
    partial = path.with_suffix(".tmp.npz")
    np.savez(partial, time=(bars[:, 0] // BAR_MS).astype(np.int32),
             bars=bars[:, 1:].astype(np.float32),
             funding_time=(funding[:, 0] // BAR_MS).astype(np.int32),
             funding=funding[:, 1].astype(np.float32))
    partial.rename(path)   # so an interrupted run never leaves half a file
    return symbol, len(bars)


def main():
    DATA.mkdir(exist_ok=True)
    folders = list_bucket(ROOT + "klines/", folders=True)
    symbols = [f.split("/")[-2] for f in folders]
    symbols = [s for s in symbols if s.endswith("USDT")]
    total = 0
    with mp.Pool(PROCESSES) as pool:
        for i, (symbol, rows) in enumerate(pool.imap_unordered(save_symbol, symbols), 1):
            total += rows
            if i % 25 == 0:
                print(f"{i}/{len(symbols)} coins, {total / 1e6:.0f}M candles", flush=True)
    print(f"done: {len(list(DATA.glob('*.npz')))} coins", flush=True)


if __name__ == "__main__":
    main()
