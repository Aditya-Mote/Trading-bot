"""Download Monday's open interest and long/short ratios for the 80 most traded coins.

Run research/download.py first. Files already saved are kept, so a later run adds weeks.

    python research/fourth/download_positions.py --until 2025-01-01
"""
import argparse
import concurrent.futures as cf
import io
import pathlib
import sys
import time
import urllib.error
import urllib.request
import zipfile

import pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
from download import BUCKET, DATA, WORKERS  # noqa: E402
from ideas import load_market  # noqa: E402

OUT = DATA / "positions.pkl"
FIRST = "2021-12-01"
COLUMNS = {"sum_open_interest": "oi", "sum_toptrader_long_short_ratio": "top",
           "count_long_short_ratio": "crowd"}


def read_day(job):
    day, symbol = job
    url = f"{BUCKET}/data/futures/um/daily/metrics/{symbol}/{symbol}-metrics-{day:%Y-%m-%d}.zip"
    for attempt in range(5):
        try:
            with urllib.request.urlopen(url, timeout=40) as response:
                archive = zipfile.ZipFile(io.BytesIO(response.read()))
            break
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            if attempt == 4:
                raise
        except OSError:
            if attempt == 4:
                raise
        time.sleep(1 + attempt)
    table = pd.read_csv(archive.open(archive.namelist()[0]), usecols=list(COLUMNS))
    row = table.apply(pd.to_numeric, errors="coerce").mean().rename(COLUMNS)
    return {"day": day, "symbol": symbol, **row}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--until", default="2100-01-01", help="stop before this date")
    until = pd.Timestamp(parser.parse_args().until)
    old = pd.read_pickle(OUT) if OUT.exists() else pd.DataFrame(columns=["day", "symbol"])
    done = set(zip(old["day"], old["symbol"]))
    rank = load_market().rank
    rank = rank[(rank.index.dayofweek == 0) & (rank.index >= FIRST) & (rank.index < until)]
    wanted = rank.stack()
    jobs = [job for job in wanted.index[wanted <= 80] if job not in done]
    with cf.ThreadPoolExecutor(WORKERS) as pool:
        rows = [row for row in pool.map(read_day, jobs) if row]
    new = pd.DataFrame(rows)
    pd.concat([old, new] if len(old) else [new], ignore_index=True).to_pickle(OUT)
    print(f"asked for {len(jobs)} files, found {len(rows)}")


if __name__ == "__main__":
    main()
