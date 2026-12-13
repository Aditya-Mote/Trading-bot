"""Backtest the strategy on Binance futures history.

    python -m bot.backtest --days 30
    python -m bot.backtest --days 90 --symbol BTCUSDT --quantity 0.01
    python -m bot.backtest --ticks-csv TRXUSDT-1m.csv --html report.html
    python -m bot.backtest --synthetic --days 30 --html report.html

Downloads public candles from live Binance (no API key needed), caches them in
data/, then replays every 1m close through the same strategy the bot uses.
Fills are assumed at the 1m close with a taker fee on each side.
"""

import argparse
import csv
import math
import random
import time
from pathlib import Path

from . import report
from .binance_client import FuturesClient
from .config import LIVE_REST
from .strategy import BandBounceStrategy, bollinger

INTERVAL_MS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000,
               "30m": 1_800_000, "1h": 3_600_000, "4h": 14_400_000}
DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def download(client, symbol, interval, start_ms, end_ms):
    """Return [(open_time_ms, close)] for [start_ms, end_ms), cached on disk."""
    DATA_DIR.mkdir(exist_ok=True)
    path = DATA_DIR / f"{symbol}_{interval}_{start_ms}_{end_ms}.csv"
    if path.exists():
        with path.open() as f:
            return [(int(t), float(c)) for t, c in csv.reader(f)]
    rows, cursor = [], start_ms
    while cursor < end_ms:
        batch = client.klines(symbol, interval, 1500, cursor, end_ms - 1)
        if not batch:
            break
        rows += [(int(k[0]), float(k[4])) for k in batch]
        cursor = int(batch[-1][0]) + INTERVAL_MS[interval]
        time.sleep(0.2)
    with path.open("w", newline="") as f:
        csv.writer(f).writerows(rows)
    return rows


def simulate(ticks, band_rows, band_ms, length=20, k=2.0, qty=740.0, fee=0.0005):
    """ticks: [(open_ms, close)] of the tick interval; band_rows: same for bands.
    Returns (trades, strategy)."""
    band_close = {t: c for t, c in band_rows}
    band_times = sorted(band_close)
    strat = BandBounceStrategy()
    trades, entry = [], None
    first_usable = band_times[length - 1] if len(band_times) >= length else None
    if first_usable is None:
        return trades, strat
    idx = 0
    for t, cp in ticks:
        bucket = t - t % band_ms
        if bucket < first_usable:
            continue
        while idx < len(band_times) and band_times[idx] < bucket:
            idx += 1
        prev = [band_close[x] for x in band_times[max(0, idx - (length - 1)):idx]]
        if len(prev) < length - 1:
            continue
        lb, _, ub = bollinger(prev + [cp], k)
        for order in strat.step(cp, ub, lb):
            if not order.reduce_only:
                entry = (order.side, cp, t)
            elif entry:
                side, price, t0 = entry
                gross = (cp - price) * qty * (1 if side == "BUY" else -1)
                cost = fee * qty * (price + cp)
                trades.append({"side": "LONG" if side == "BUY" else "SHORT",
                               "open_ms": t0, "close_ms": t, "entry": price,
                               "exit": cp, "reason": order.reason,
                               "pnl": gross - cost})
                entry = None
    return trades, strat


def load_csv(path):
    """Read [(open_time_ms, close)] from a CSV file.

    Accepts the cache format in data/ (open_ms,close) and Binance kline CSVs
    such as the data.binance.vision downloads (close in column 5). Header rows
    are skipped and microsecond timestamps are converted to milliseconds.
    """
    rows = []
    with open(path, newline="") as f:
        for r in csv.reader(f):
            if not r or not r[0].strip().lstrip("-").isdigit():
                continue
            t = int(r[0])
            if t > 10**14:
                t //= 1000
            rows.append((t, float(r[4] if len(r) >= 5 else r[1])))
    rows.sort()
    return rows


def resample(ticks, band_ms):
    """Last close of each band_ms bucket, keyed by the bucket's open time."""
    out = {}
    for t, c in ticks:
        out[t - t % band_ms] = c
    return sorted(out.items())


def synthetic_ticks(days, seed=1, start_price=0.1, tick_ms=60_000):
    """A random, mean-reverting 1m price path for testing without Binance."""
    rnd = random.Random(seed)
    n = days * 86_400_000 // tick_ms
    t0 = 1_700_000_000_000 // tick_ms * tick_ms
    x, out = 0.0, []
    for i in range(n):
        x += -0.002 * x + rnd.gauss(0, 0.0012)
        wave = 0.02 * math.sin(i / 300) + 0.01 * math.sin(i / 47)
        out.append((t0 + i * tick_ms, round(start_price * math.exp(x + wave), 7)))
    return out


def summary(trades, leverage, qty, ticks=None, fee=0.0005):
    """Text summary. Kept for callers of the old API; see bot.report."""
    rich = report.enrich(trades, ticks or [], qty, fee)
    return report.format_text(report.metrics(rich, qty, leverage))


def main():
    p = argparse.ArgumentParser(description="Backtest the band-bounce strategy.")
    p.add_argument("--symbol", default="TRXUSDT")
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--quantity", type=float, default=740)
    p.add_argument("--leverage", type=int, default=29)
    p.add_argument("--band-interval", default="30m")
    p.add_argument("--tick-interval", default="1m")
    p.add_argument("--fee", type=float, default=0.0005, help="taker fee per side")
    p.add_argument("--mmr", type=float, default=report.DEFAULT_MMR,
                   help="maintenance margin rate used for liquidation estimates")
    src = p.add_argument_group("data source (default: download from Binance)")
    src.add_argument("--ticks-csv", help="read tick candles from this CSV instead of Binance")
    src.add_argument("--bands-csv", help="band candles CSV (default: resampled from ticks)")
    src.add_argument("--synthetic", action="store_true",
                     help="use a random price path (no network), for trying the reports")
    src.add_argument("--seed", type=int, default=1, help="seed for --synthetic")
    out = p.add_argument_group("outputs")
    out.add_argument("--trades-csv", help="write every trade to this CSV")
    out.add_argument("--equity-csv", help="write the equity curve to this CSV")
    out.add_argument("--html", help="write an HTML report with the equity curve")
    out.add_argument("--leverages", default=",".join(map(str, report.DEFAULT_LEVERAGES)),
                     help="comma-separated leverages for the leverage table")
    a = p.parse_args()

    band_ms = INTERVAL_MS[a.band_interval]
    if a.synthetic:
        source = f"synthetic random walk, seed {a.seed}"
        ticks = synthetic_ticks(a.days, a.seed)
        bands = resample(ticks, band_ms)
    elif a.ticks_csv:
        source = a.ticks_csv
        ticks = load_csv(a.ticks_csv)
        bands = load_csv(a.bands_csv) if a.bands_csv else resample(ticks, band_ms)
    else:
        source = f"Binance {a.symbol} {a.tick_interval}/{a.band_interval}"
        client = FuturesClient(LIVE_REST)
        end = int(time.time() * 1000) // 60_000 * 60_000
        start = end - a.days * 86_400_000
        print(f"Downloading {a.days} days of {a.symbol} candles...")
        bands = download(client, a.symbol, a.band_interval, start - 20 * band_ms, end)
        ticks = download(client, a.symbol, a.tick_interval, start, end)

    trades, _ = simulate(ticks, bands, band_ms, qty=a.quantity, fee=a.fee)
    trades = report.enrich(trades, ticks, a.quantity, a.fee)
    m = report.metrics(trades, a.quantity, a.leverage, a.mmr)
    leverages = sorted({int(x) for x in a.leverages.split(",") if x.strip()} | {a.leverage})
    lev_rows = report.leverage_table(trades, a.quantity, leverages, a.mmr) if trades else []
    print(f"Data: {source}")
    print(report.format_text(m, lev_rows))

    if a.trades_csv and trades:
        report.write_trades_csv(a.trades_csv, trades)
        print(f"Wrote {a.trades_csv}")
    if a.equity_csv and trades:
        report.write_equity_csv(a.equity_csv, report.equity_curve(trades, ticks[0][0]))
        print(f"Wrote {a.equity_csv}")
    if a.html:
        title = f"Backtest: {a.symbol}" + (" (synthetic data)" if a.synthetic else "")
        note = (f"Data: {source}. Qty {a.quantity:g}, fee {a.fee:.3%} per side, "
                f"bands {a.band_interval}, ticks {a.tick_interval}. Funding is not included.")
        report.write_html(a.html, title, m, report.equity_curve(trades, ticks[0][0]) if trades else [],
                          lev_rows, trades, note)
        print(f"Wrote {a.html}")


if __name__ == "__main__":
    main()
