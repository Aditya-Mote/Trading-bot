"""Backtest the strategy on Binance futures history.

    python -m bot.backtest --days 30
    python -m bot.backtest --days 90 --symbol BTCUSDT --quantity 0.01

Downloads public candles from live Binance (no API key needed), caches them in
data/, then replays every 1m close through the same strategy the bot uses.
Fills are assumed at the 1m close with a taker fee on each side.
"""

import argparse
import csv
import time
from pathlib import Path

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


def summary(trades, leverage, qty):
    if not trades:
        return "No trades."
    pnl = [t["pnl"] for t in trades]
    total, wins = sum(pnl), sum(p > 0 for p in pnl)
    equity, peak, dd = 0.0, 0.0, 0.0
    for p in pnl:
        equity += p
        peak = max(peak, equity)
        dd = max(dd, peak - equity)
    margin = trades[0]["entry"] * qty / leverage
    stops = sum(t["reason"].startswith("stop") for t in trades)
    return (f"Trades: {len(trades)}  wins: {wins} ({wins / len(trades):.0%})  "
            f"stop-losses: {stops}\n"
            f"Net PnL after fees: {total:.2f} USDT  "
            f"max drawdown: {dd:.2f} USDT\n"
            f"Margin per trade at {leverage}x: ~{margin:.2f} USDT "
            f"-> net return on margin {total / margin:.0%}")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--symbol", default="TRXUSDT")
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--quantity", type=float, default=740)
    p.add_argument("--leverage", type=int, default=29)
    p.add_argument("--band-interval", default="30m")
    p.add_argument("--tick-interval", default="1m")
    p.add_argument("--fee", type=float, default=0.0005, help="taker fee per side")
    p.add_argument("--trades-csv", help="write every trade to this CSV")
    a = p.parse_args()

    client = FuturesClient(LIVE_REST)
    band_ms = INTERVAL_MS[a.band_interval]
    end = int(time.time() * 1000) // 60_000 * 60_000
    start = end - a.days * 86_400_000
    print(f"Downloading {a.days} days of {a.symbol} candles...")
    bands = download(client, a.symbol, a.band_interval, start - 20 * band_ms, end)
    ticks = download(client, a.symbol, a.tick_interval, start, end)
    trades, _ = simulate(ticks, bands, band_ms, qty=a.quantity, fee=a.fee)
    print(summary(trades, a.leverage, a.quantity))
    if a.trades_csv and trades:
        with open(a.trades_csv, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(trades[0]))
            w.writeheader()
            w.writerows(trades)
        print(f"Wrote {a.trades_csv}")


if __name__ == "__main__":
    main()
