"""Download Binance USDT-M daily candles and funding rates for every USDT perpetual.

Reads Binance's public data bucket (the storage behind data.binance.vision), so no
API key is needed. Delisted coins are included, which avoids survivorship bias.

    python research/download.py            # writes research/data/panel.pkl
"""
import concurrent.futures as cf
import io
import pathlib
import re
import time
import urllib.request
import zipfile
from decimal import Decimal
from urllib.parse import quote

import pandas as pd

BUCKET = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
ROOT = "data/futures/um/monthly/"
DATA = pathlib.Path(__file__).parent / "data"
WORKERS = 48


def fetch(url, attempts=5):
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(url, timeout=40) as resp:
                return resp.read()
        except Exception:
            if attempt == attempts - 1:
                raise
            time.sleep(1 + attempt)


def list_bucket(prefix, folders=False):
    """Return every key (or sub-folder) under a prefix, following pagination."""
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


def read_rows(key):
    archive = zipfile.ZipFile(io.BytesIO(fetch(f"{BUCKET}/{quote(key)}")))
    text = archive.read(archive.namelist()[0]).decode()
    # Newer files have a header row and older ones do not.
    return [line.split(",") for line in text.splitlines() if line[:1].isdigit()]


def download(pool, symbols, kind, interval=""):
    folder = f"{interval}/" if interval else ""
    listings = pool.map(lambda s: list_bucket(f"{ROOT}{kind}/{s}/{folder}"), symbols)
    keys = [k for keys in listings for k in keys if k.endswith(".zip")]
    print(f"{kind}: {len(keys)} files", flush=True)
    rows = {}
    for key, part in zip(keys, pool.map(read_rows, keys)):
        rows.setdefault(key.split("/")[5], []).extend(part)
    return rows


def quantity_step(rows):
    """Smallest order step, read from the decimals in the last four weeks of volume."""
    places = max(-Decimal(r[5]).normalize().as_tuple().exponent for r in rows[-28:])
    return 10.0 ** -max(places, 0)


def find_non_crypto(close, volume):
    """Stock, ETF and commodity perps: listed since 2025, much quieter at weekends."""
    weekend = close.index.dayofweek >= 5
    ratio = volume[weekend].median() / volume[~weekend].median()
    listed = close.apply(lambda s: s.first_valid_index().year)
    flagged = set(close.columns[(ratio < 0.45) & (listed >= 2025)])
    return sorted(flagged | ({"PAXGUSDT", "XAUTUSDT"} & set(close.columns)))


def main():
    with cf.ThreadPoolExecutor(WORKERS) as pool:
        folders = list_bucket(ROOT + "klines/", folders=True)
        symbols = [f.split("/")[-2] for f in folders]
        symbols = [s for s in symbols if s.endswith("USDT")]
        candles = download(pool, symbols, "klines", "1d")
        funding_rows = download(pool, symbols, "fundingRate")

    close, high, low, volume, funding, midnight, step = {}, {}, {}, {}, {}, {}, {}
    for symbol, rows in candles.items():
        if len(rows) < 30:
            continue
        index = pd.to_datetime([int(r[0]) for r in rows], unit="ms")
        frame = pd.DataFrame({"close": [float(r[4]) for r in rows],
                              "high": [float(r[2]) for r in rows],
                              "low": [float(r[3]) for r in rows],
                              "volume": [float(r[7]) for r in rows]}, index)
        frame = frame[~frame.index.duplicated()].sort_index()
        close[symbol], volume[symbol] = frame["close"], frame["volume"]
        step[symbol] = quantity_step(rows)
        high[symbol], low[symbol] = frame["high"], frame["low"]
    for symbol, rows in funding_rows.items():
        index = pd.to_datetime([int(r[0]) for r in rows], unit="ms")
        rates = pd.Series([float(r[-1]) for r in rows], index)
        funding[symbol] = rates.groupby(index.floor("D")).sum()
        # The 00:00 payment alone: the bot trades at 00:05, just after it.
        at_midnight = rates[index.hour == 0]
        midnight[symbol] = at_midnight.groupby(at_midnight.index.floor("D")).sum()

    close = pd.DataFrame(close).sort_index().asfreq("D")
    volume = pd.DataFrame(volume).reindex_like(close)
    funding = pd.DataFrame(funding).reindex_like(close)
    extra = {name: pd.DataFrame(table).reindex_like(close) for name, table in
             (("high", high), ("low", low), ("midnight_funding", midnight))}
    DATA.mkdir(exist_ok=True)
    pd.to_pickle({"close": close, "volume": volume, "funding": funding, **extra, "step": pd.Series(step),
                  "non_crypto": find_non_crypto(close, volume)}, DATA / "panel.pkl")
    print(f"{close.shape[1]} coins, {close.index[0]:%Y-%m-%d} to {close.index[-1]:%Y-%m-%d}")


if __name__ == "__main__":
    main()
