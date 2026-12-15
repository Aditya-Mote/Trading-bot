"""Backtest the strategy on Binance futures history.

    python -m bot.backtest --days 30
    python -m bot.backtest --days 90 --symbol BTCUSDT --quantity 0.01
    python -m bot.backtest --days 30 --rsi --kdj     # with entry confirmation
    python -m bot.backtest --days 30 --compare       # all four filter combos

Downloads public candles from live Binance (no API key needed), caches them in
data/, then replays every 1m close through the same strategy the bot uses.
Fills are assumed at the 1m close with a taker fee on each side.
"""

import argparse
import csv
import time
from dataclasses import replace
from pathlib import Path

from .binance_client import FuturesClient
from .config import LIVE_REST, load_filters
from .filters import ALLOW_ALL, EntryFilter, FilterSettings
from .strategy import BandBounceStrategy, bollinger

INTERVAL_MS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000,
               "30m": 1_800_000, "1h": 3_600_000, "4h": 14_400_000}
DATA_DIR = Path(__file__).resolve().parent.parent / "data"


def download(client, symbol, interval, start_ms, end_ms):
    """Return [(open_time_ms, high, low, close)] for [start_ms, end_ms),
    cached on disk."""
    DATA_DIR.mkdir(exist_ok=True)
    path = DATA_DIR / f"{symbol}_{interval}_{start_ms}_{end_ms}_hlc.csv"
    if path.exists():
        with path.open() as f:
            return [(int(t), float(h), float(l), float(c))
                    for t, h, l, c in csv.reader(f)]
    rows, cursor = [], start_ms
    while cursor < end_ms:
        batch = client.klines(symbol, interval, 1500, cursor, end_ms - 1)
        if not batch:
            break
        rows += [(int(k[0]), float(k[2]), float(k[3]), float(k[4])) for k in batch]
        cursor = int(batch[-1][0]) + INTERVAL_MS[interval]
        time.sleep(0.2)
    with path.open("w", newline="") as f:
        csv.writer(f).writerows(rows)
    return rows


def _hlc(row):
    """Accept (t, close) or (t, high, low, close) rows."""
    if len(row) == 2:
        t, c = row
        return t, c, c, c
    return row


def simulate(ticks, band_rows, band_ms, length=20, k=2.0, qty=740.0, fee=0.0005,
             filters: FilterSettings | None = None):
    """ticks: [(open_ms, close)] or [(open_ms, high, low, close)] of the tick
    interval; band_rows: same for the band interval. filters: optional RSI/KDJ
    entry confirmation, scored on the band-interval candles.
    Returns (trades, strategy)."""
    band = {r[0]: _hlc(r) for r in band_rows}
    band_times = sorted(band)
    strat = BandBounceStrategy()
    filt = EntryFilter(filters) if filters and filters.enabled else None
    fed = 0  # band candles already fed to the filter
    trades, entry = [], None
    first_usable = band_times[length - 1] if len(band_times) >= length else None
    if first_usable is None:
        return trades, strat
    idx = 0
    cur_bucket, hi, lo = None, None, None
    for row in ticks:
        t, th, tl, cp = _hlc(row)
        bucket = t - t % band_ms
        if bucket != cur_bucket:  # new band candle: reset its running high/low
            cur_bucket, hi, lo = bucket, th, tl
        else:
            hi, lo = max(hi, th), min(lo, tl)
        if bucket < first_usable:
            continue
        while idx < len(band_times) and band_times[idx] < bucket:
            idx += 1
        prev = [band[x][3] for x in band_times[max(0, idx - (length - 1)):idx]]
        if len(prev) < length - 1:
            continue
        lb, _, ub = bollinger(prev + [cp], k)
        verdict = ALLOW_ALL
        if filt:
            while fed < idx:  # feed only candles that closed before this one
                _, h, l, c = band[band_times[fed]]
                filt.update(h, l, c)
                fed += 1
            verdict = filt.check(hi, lo, cp)
        for order in strat.step(cp, ub, lb, verdict.allow_long, verdict.allow_short):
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
    p.add_argument("--trades-csv", help="write every trade to this CSV (the last run with --compare)")
    p.add_argument("--rsi", action=argparse.BooleanOptionalAction,
                   help="confirm entries with RSI (default: RSI_FILTER in .env)")
    p.add_argument("--kdj", action=argparse.BooleanOptionalAction,
                   help="confirm entries with KDJ (default: KDJ_FILTER in .env)")
    p.add_argument("--compare", action="store_true",
                   help="run no filter, RSI, KDJ and RSI+KDJ side by side")
    a = p.parse_args()
    # Thresholds and periods come from .env / environment (see .env.example).
    base = load_filters()
    chosen = replace(base,
                     use_rsi=base.use_rsi if a.rsi is None else a.rsi,
                     use_kdj=base.use_kdj if a.kdj is None else a.kdj)

    client = FuturesClient(LIVE_REST)
    band_ms = INTERVAL_MS[a.band_interval]
    end = int(time.time() * 1000) // 60_000 * 60_000
    start = end - a.days * 86_400_000
    start -= start % band_ms  # begin on a band candle, so its high/low are complete
    print(f"Downloading {a.days} days of {a.symbol} candles...")
    # Extra warm-up candles so RSI/KDJ have settled before the first tick.
    warmup = max(20, base.history) + 1
    bands = download(client, a.symbol, a.band_interval, start - warmup * band_ms, end)
    ticks = download(client, a.symbol, a.tick_interval, start, end)
    runs = ([replace(base, use_rsi=r, use_kdj=k)
             for r, k in ((False, False), (True, False), (False, True), (True, True))]
            if a.compare else [chosen])
    for f in runs:
        trades, strat = simulate(ticks, bands, band_ms, qty=a.quantity, fee=a.fee,
                                 filters=f)
        print(f"\n== Entry filters: {f.describe()} ==")
        print(summary(trades, a.leverage, a.quantity))
        if f.enabled:
            print(f"Bounces skipped by filter: {strat.skipped_long} long, "
                  f"{strat.skipped_short} short")
    if a.trades_csv and trades:
        with open(a.trades_csv, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(trades[0]))
            w.writeheader()
            w.writerows(trades)
        print(f"Wrote {a.trades_csv}")


if __name__ == "__main__":
    main()
