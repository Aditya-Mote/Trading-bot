"""Backtest the strategy on Binance futures history.

    python -m bot.backtest --days 30
    python -m bot.backtest --days 90 --symbol BTCUSDT --notional 200
    python -m bot.backtest --days 30 --rsi --kdj     # with entry confirmation
    python -m bot.backtest --days 30 --compare       # all four filter combos
    python -m bot.backtest --days 30 --stop atr --stop-mult 2 --leverage 5
    python -m bot.backtest --ticks-csv TRXUSDT-1m.csv --html report.html
    python -m bot.backtest --synthetic --days 30 --html report.html
    python -m bot.backtest --sweep                   # many combos, train/test split
    python -m bot.backtest --sweep --strategies breakout --stops band:1,atr:2,trail:2,trail:3

Downloads public candles from live Binance (no API key needed), caches them in
data/, then replays every 1m close through the same strategy the bot uses.
Fills are assumed at the 1m close with a taker fee on each side. An open
position is liquidated if a 1m candle's high/low reaches the (approximate)
liquidation price for the chosen leverage; the whole margin is then lost.

--sweep runs every combination of symbols x band intervals x entry filters x
stops x leverages. The days are split in two: settings are ranked on the first
part (train) only, and the last part (test) shows how the best of them did on
days they were not picked on. Only trust a combo that holds up in the test.
"""

import argparse
import csv
import itertools
import math
import random
import time
from dataclasses import dataclass, replace
from pathlib import Path

from . import report
from .binance_client import BinanceError, FuturesClient
from .config import LIVE_REST, load_filters
from .filters import ALLOW_ALL, EntryFilter, FilterSettings
from .breakout import BREAKOUT_STOP_MODES, STRATEGIES, make_strategy, needs_atr
from .indicators import ATR

INTERVAL_MS = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000,
               "30m": 1_800_000, "1h": 3_600_000, "2h": 7_200_000,
               "4h": 14_400_000}
DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DEFAULT_MMR = report.DEFAULT_MMR  # maintenance margin rate for the liquidation price
DEFAULT_SWEEP_NOTIONAL = 250.0  # USDT per trade in a sweep, about the bot's TRX size
STOP_MODES = BREAKOUT_STOP_MODES  # every mode; "trail" is breakout only


def _read_cache(path):
    with path.open() as f:
        return [(int(t), float(h), float(l), float(c)) for t, h, l, c in csv.reader(f)]


def _fetch(client, symbol, interval, start_ms, end_ms):
    rows, cursor = [], start_ms
    while cursor < end_ms:
        batch = client.klines(symbol, interval, 1500, cursor, end_ms - 1)
        if not batch:
            break
        rows += [(int(k[0]), float(k[2]), float(k[3]), float(k[4])) for k in batch]
        cursor = int(batch[-1][0]) + INTERVAL_MS[interval]
        time.sleep(0.2)
    return rows


def download(client, symbol, interval, start_ms, end_ms):
    """Return [(open_time_ms, high, low, close)] for [start_ms, end_ms),
    cached on disk. An older cache file that starts early enough is reused,
    and only the candles after it are downloaded."""
    DATA_DIR.mkdir(exist_ok=True)
    path = DATA_DIR / f"{symbol}_{interval}_{start_ms}_{end_ms}_hlc.csv"
    if path.exists():
        return _read_cache(path)
    best = None  # cached file covering start_ms that reaches furthest
    for old in DATA_DIR.glob(f"{symbol}_{interval}_*_*_hlc.csv"):
        try:
            c_start, c_end = (int(x) for x in old.stem.split("_")[2:4])
        except ValueError:
            continue
        if c_start <= start_ms < c_end and (best is None or c_end > best[1]):
            best = (old, c_end)
    rows = []
    fetch_from = start_ms
    if best:
        rows = [r for r in _read_cache(best[0]) if start_ms <= r[0] < end_ms]
        fetch_from = min(best[1], end_ms)
    rows += _fetch(client, symbol, interval, fetch_from, end_ms)
    with path.open("w", newline="") as f:
        csv.writer(f).writerows(rows)
    return rows


def _hlc(row):
    """Accept (t, close) or (t, high, low, close) rows."""
    if len(row) == 2:
        t, c = row
        return t, c, c, c
    return row


def load_csv(path):
    """Read [(open_time_ms, high, low, close)] from a CSV file.

    Accepts Binance kline CSVs such as the data.binance.vision downloads, the
    data/ cache (open_ms,high,low,close) and plain open_ms,close. Header rows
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
            if len(r) >= 5:    # Binance kline: time, open, high, low, close, ...
                prices = r[2:5]
            elif len(r) == 4:  # data/ cache: time, high, low, close
                prices = r[1:4]
            elif len(r) == 2:  # time, close
                prices = [r[1]] * 3
            else:
                raise ValueError(f"{path}: can't read a row with {len(r)} columns")
            rows.append((t, *map(float, prices)))
    rows.sort()
    return rows


def resample(ticks, band_ms):
    """Build band_ms candles (open_ms, high, low, close) from smaller ones."""
    out = {}
    for row in ticks:
        t, h, l, c = _hlc(row)
        b = t - t % band_ms
        if b in out:
            h, l = max(h, out[b][0]), min(l, out[b][1])
        out[b] = (h, l, c)
    return [(b, *v) for b, v in sorted(out.items())]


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


def prepare(ticks, band_rows, band_ms, length=20, k=2.0,
            filters: FilterSettings | None = None, atr_period=14):
    """Work out everything that doesn't depend on the stop or the leverage,
    once, so a sweep can replay it many times.

    Returns [(t, tick_high, tick_low, close, upper, lower, allow_long,
    allow_short, atr)] for every tick that has a full band behind it.
    RSI/KDJ/ATR only see band candles that closed before the tick's candle;
    the bands and filters also include the still-open candle, like the bot."""
    band = {r[0]: _hlc(r) for r in band_rows}
    band_times = sorted(band)
    if len(band_times) < length:
        return []
    filt = EntryFilter(filters) if filters and filters.enabled else None
    atr = ATR(atr_period)
    first_usable = band_times[length - 1]
    out, fed, idx, prev = [], 0, 0, None
    cur_bucket = hi = lo = None
    shift = dev2 = 0.0  # mean and sum of squared deviations of the previous closes
    n = length
    for row in ticks:
        t, th, tl, cp = _hlc(row)
        bucket = t - t % band_ms
        new_bucket = bucket != cur_bucket
        if new_bucket:  # new band candle: reset its running high/low
            cur_bucket, hi, lo = bucket, th, tl
        else:
            hi, lo = max(hi, th), min(lo, tl)
        if bucket < first_usable:
            continue
        if new_bucket:
            while idx < len(band_times) and band_times[idx] < bucket:
                idx += 1
            while fed < idx:  # feed only candles that closed before this one
                _, h, l, c = band[band_times[fed]]
                atr.update(h, l, c)
                if filt:
                    filt.update(h, l, c)
                fed += 1
            prev = [band[x][3] for x in band_times[max(0, idx - (length - 1)):idx]]
            if len(prev) == length - 1:
                shift = sum(prev) / len(prev)
                dev2 = sum((p - shift) ** 2 for p in prev)
            else:
                prev = None
        if prev is None:
            continue
        # Bollinger over prev + [cp] (sample std), done in O(1) per tick.
        d = cp - shift
        mean = shift + d / n
        var = (dev2 + d * d - d * d / n) / (n - 1)
        sd = max(var, 0.0) ** 0.5
        ub, lb = mean + k * sd, mean - k * sd
        v = filt.check(hi, lo, cp) if filt else ALLOW_ALL
        out.append((t, th, tl, cp, ub, lb, v.allow_long, v.allow_short, atr.value))
    return out


def replay(prepared, qty=740.0, notional=None, fee=0.0005, stop_mode="band",
           stop_mult=1.0, leverage=None, mmr=DEFAULT_MMR, strategy="bounce"):
    """Run the strategy over prepare()'s output. Position size is `notional`
    USDT per trade if given, else a fixed `qty`. leverage=None turns the
    liquidation check off. Returns (trades, strategy)."""
    strat = make_strategy(strategy, stop_mode, stop_mult)
    trades, entry = [], None  # entry = (side, price, open_ms, qty, liq_price)
    for t, th, tl, cp, ub, lb, al, ash, atr in prepared:
        if entry and leverage:
            side, price, t0, q, liq = entry
            if (th >= liq) if side == "SELL" else (tl <= liq):
                margin = price * q / leverage
                trades.append(_trade(side, price, liq, t0, t, q, "liquidated",
                                     -margin, fee * q * price))
                strat.force_flat()
                entry = None
                continue
        if atr is None and needs_atr(stop_mode):
            al = ash = False  # no ATR yet, so no stop could be placed
        for order in strat.step(cp, ub, lb, al, ash, atr):
            if not order.reduce_only:
                q = notional / cp if notional else qty
                liq = None
                if leverage:
                    move = 1 / leverage - mmr
                    liq = cp * (1 - move) if order.side == "BUY" else cp * (1 + move)
                entry = (order.side, cp, t, q, liq)
            elif entry:
                side, price, t0, q, _ = entry
                gross = (cp - price) * q * (1 if side == "BUY" else -1)
                trades.append(_trade(side, price, cp, t0, t, q, order.reason,
                                     gross, fee * q * (price + cp)))
                entry = None
    return trades, strat


def _trade(side, entry, exit_, t0, t, q, reason, gross, fees):
    return {"side": "LONG" if side == "BUY" else "SHORT", "open_ms": t0,
            "close_ms": t, "entry": entry, "exit": exit_, "qty": q,
            "reason": reason, "gross": gross, "fees": fees, "pnl": gross - fees}


def simulate(ticks, band_rows, band_ms, length=20, k=2.0, qty=740.0, fee=0.0005,
             filters: FilterSettings | None = None, stop_mode="band",
             stop_mult=1.0, atr_period=14, leverage=None, notional=None,
             mmr=DEFAULT_MMR, strategy="bounce"):
    """ticks: [(open_ms, close)] or [(open_ms, high, low, close)] of the tick
    interval; band_rows: same for the band interval. filters: optional RSI/KDJ
    entry confirmation, scored on the band-interval candles.
    Returns (trades, strategy)."""
    prepared = prepare(ticks, band_rows, band_ms, length, k, filters, atr_period)
    return replay(prepared, qty, notional, fee, stop_mode, stop_mult, leverage,
                  mmr, strategy)


@dataclass
class Stats:
    trades: int = 0
    wins: int = 0
    stops: int = 0
    liquidations: int = 0
    gross: float = 0.0
    fees: float = 0.0
    net: float = 0.0
    max_dd: float = 0.0
    profit_factor: float = 0.0

    @classmethod
    def of(cls, trades):
        s = cls(trades=len(trades))
        equity = peak = 0.0
        won = lost = 0.0
        for t in trades:
            s.wins += t["pnl"] > 0
            s.stops += t["reason"].startswith("stop")
            s.liquidations += t["reason"] == "liquidated"
            s.gross += t["gross"]
            s.fees += t["fees"]
            s.net += t["pnl"]
            won += max(t["pnl"], 0)
            lost += max(-t["pnl"], 0)
            equity += t["pnl"]
            peak = max(peak, equity)
            s.max_dd = max(s.max_dd, peak - equity)
        s.profit_factor = won / lost if lost else float("inf") if won else 0.0
        return s

    @property
    def win_rate(self):
        return self.wins / self.trades if self.trades else 0.0


def summary(trades, leverage, qty=None):
    if not trades:
        return "No trades."
    s = Stats.of(trades)
    margin = trades[0]["entry"] * trades[0]["qty"] / leverage
    return (f"Trades: {s.trades}  wins: {s.wins} ({s.win_rate:.0%})  "
            f"stop-losses: {s.stops}  liquidations: {s.liquidations}\n"
            f"Net PnL after fees: {s.net:.2f} USDT  (before fees {s.gross:.2f}, "
            f"fees {s.fees:.2f})  max drawdown: {s.max_dd:.2f} USDT\n"
            f"Margin per trade at {leverage}x: ~{margin:.2f} USDT "
            f"-> net return on margin {s.net / margin:.0%}")


# ---------------------------------------------------------------- sweep

FILTER_CHOICES = {"off": (False, False), "rsi": (True, False),
                  "kdj": (False, True), "rsi+kdj": (True, True)}


def parse_stop(text):
    """'band:1.5' / 'atr:2' / 'pct:1' -> ('band', 1.5)."""
    mode, _, mult = text.partition(":")
    if mode not in STOP_MODES:
        raise argparse.ArgumentTypeError(f"stop mode must be one of {STOP_MODES}")
    return mode, float(mult or 1)


def _csv_list(text):
    return [x.strip() for x in text.split(",") if x.strip()]


def sweep(a, base_filters, client):
    symbols = [s.upper() for s in _csv_list(a.symbols)]
    intervals = _csv_list(a.band_intervals)
    filter_names = _csv_list(a.filters)
    stops = [parse_stop(s) for s in _csv_list(a.stops)]
    leverages = [int(x) for x in _csv_list(a.leverages)]
    strategies = _csv_list(a.strategies)
    for name in strategies:
        if name not in STRATEGIES:
            raise SystemExit(f"--strategies: '{name}' is not one of {list(STRATEGIES)}")
    # trailing stops only exist for the breakout strategy
    pairs = [(st, stop) for st in strategies for stop in stops
             if not (st == "bounce" and stop[0] == "trail")]
    for name in filter_names:
        if name not in FILTER_CHOICES:
            raise SystemExit(f"--filters: '{name}' is not one of {list(FILTER_CHOICES)}")
    for iv in intervals:
        if iv not in INTERVAL_MS:
            raise SystemExit(f"--band-intervals: '{iv}' is not one of {list(INTERVAL_MS)}")

    end = int(time.time() * 1000) // 3_600_000 * 3_600_000
    start = end - a.days * 86_400_000
    start -= start % max(INTERVAL_MS[i] for i in intervals)
    split = start + int((end - start) * a.train_frac)
    split -= split % 60_000
    print(f"Sweep over {a.days} days. Train: first {a.train_frac:.0%} "
          f"({(split - start) / 86_400_000:.0f} days), test: the rest "
          f"({(end - split) / 86_400_000:.0f} days).")
    n_combos = (len(symbols) * len(intervals) * len(filter_names) * len(pairs)
                * len(leverages))
    print(f"{n_combos} combinations. Fee {a.fee:.3%} per side.")

    notional = a.notional or DEFAULT_SWEEP_NOTIONAL
    print(f"Position size: {notional:.2f} USDT per trade (change with --notional).")
    rows = []
    for sym in symbols:
        print(f"\nDownloading {sym}...", flush=True)
        try:
            ticks = download(client, sym, a.tick_interval, start, end)
        except BinanceError as e:
            print(f"  skipped {sym}: {e}")
            continue
        if not ticks:
            print(f"  skipped {sym}: no candles")
            continue
        for iv in intervals:
            band_ms = INTERVAL_MS[iv]
            warmup = max(a.band_length, base_filters.history, 10 * a.atr_period) + 1
            bands = download(client, sym, iv, start - warmup * band_ms, end)
            for fname in filter_names:
                use_rsi, use_kdj = FILTER_CHOICES[fname]
                f = replace(base_filters, use_rsi=use_rsi, use_kdj=use_kdj)
                prep = prepare(ticks, bands, band_ms, a.band_length, a.band_k, f,
                               a.atr_period)
                for (st, (mode, mult)), lev in itertools.product(pairs, leverages):
                    trades, _ = replay(prep, notional=notional, fee=a.fee,
                                       stop_mode=mode, stop_mult=mult,
                                       leverage=lev, mmr=a.mmr, strategy=st)
                    tr = Stats.of([t for t in trades if t["open_ms"] < split])
                    te = Stats.of([t for t in trades if t["open_ms"] >= split])
                    rows.append({"strategy": st, "symbol": sym, "band": iv,
                                 "filter": fname,
                                 "stop": f"{mode}:{mult:g}", "leverage": lev,
                                 "train": tr, "test": te})
                print(f"  {sym} {iv} {fname}: done", flush=True)
    if not rows:
        raise SystemExit("Nothing to compare.")
    _print_sweep(rows, a, notional)


def _row_text(r, notional):
    tr, te = r["train"], r["test"]
    margin = notional / r["leverage"]

    def cell(s):
        return (f"{s.trades:4d} {s.win_rate:4.0%} {s.net:8.2f} "
                f"{s.max_dd:7.2f} {s.liquidations:3d}")
    return (f"{r['strategy'][:8]:8s} {r['symbol']:9s} {r['band']:4s} "
            f"{r['filter']:7s} {r['stop']:8s} "
            f"{r['leverage']:3d}x | {cell(tr)} | {cell(te)} | "
            f"{te.net / margin:6.0%}")


def _print_sweep(rows, a, notional):
    head = (f"{'strategy':8s} {'symbol':9s} {'band':4s} {'filter':7s} {'stop':8s} {'lev':>4s} | "
            f"{'trd':>4s} {'win':>4s} {'net':>8s} {'maxDD':>7s} {'liq':>3s} | "
            f"{'trd':>4s} {'win':>4s} {'net':>8s} {'maxDD':>7s} {'liq':>3s} | "
            f"{'test ROM':>8s}")
    title = (f"{'':47s}|{'TRAIN (picked on this)':^31s}|"
             f"{'TEST (unseen days)':^31s}|")
    ranked = sorted((r for r in rows if r["train"].trades >= a.min_trades),
                    key=lambda r: r["train"].net, reverse=True)
    print(f"\nAll PnL in USDT after fees, {notional:.2f} USDT per trade. "
          "test ROM = test net / margin per trade.")
    print(f"\n== Top {a.top} by TRAIN net PnL (at least {a.min_trades} train trades) ==")
    print(title)
    print(head)
    for r in ranked[:a.top]:
        print(_row_text(r, notional))

    base = [r for r in rows if r["stop"] == "band:1" and r["filter"] == "off"
            and r["leverage"] == rows[0]["leverage"] and r["strategy"] == "bounce"]
    if base:
        print(f"\n== Original settings (no filter, original stop, "
              f"{rows[0]['leverage']}x) for reference ==")
        print(head)
        for r in base:
            print(_row_text(r, notional))

    good_train = [r for r in ranked if r["train"].net > 0]
    both = [r for r in good_train if r["test"].net > 0]
    print(f"\n{len(rows)} combos run, {len(ranked)} with enough train trades.")
    print(f"Profitable in train: {len(good_train)}. Of those, also profitable "
          f"in test: {len(both)}.")
    if ranked:
        top = ranked[:a.top]
        held = sum(r["test"].net > 0 for r in top)
        print(f"Top {len(top)} by train: {held} stayed profitable in test.")
    print("A combo only counts if it wins in BOTH parts with a decent number of "
          "trades. With this many combos, some will win in train by luck alone.")

    if a.sweep_csv:
        fields = ["trades", "wins", "stops", "liquidations", "gross", "fees",
                  "net", "max_dd", "profit_factor"]
        with open(a.sweep_csv, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["strategy", "symbol", "band", "filter", "stop", "leverage"]
                       + [f"train_{x}" for x in fields]
                       + [f"test_{x}" for x in fields])
            for r in rows:
                w.writerow([r["strategy"], r["symbol"], r["band"], r["filter"], r["stop"],
                            r["leverage"]]
                           + [round(getattr(r["train"], x), 6) for x in fields]
                           + [round(getattr(r["test"], x), 6) for x in fields])
        print(f"Wrote all {len(rows)} combos to {a.sweep_csv}")


# ---------------------------------------------------------------- main

def main():
    p = argparse.ArgumentParser(
        description="Backtest the band strategy on Binance futures history.")
    p.add_argument("--symbol", default="TRXUSDT")
    p.add_argument("--days", type=int, default=None,
                   help="days of history (default 30, or 90 with --sweep)")
    p.add_argument("--quantity", type=float, default=740,
                   help="fixed coins per trade (ignored if --notional is set)")
    p.add_argument("--notional", type=float,
                   help="USDT per trade instead of a fixed quantity "
                        f"(a sweep defaults to {DEFAULT_SWEEP_NOTIONAL:g})")
    p.add_argument("--leverage", type=int, default=29)
    p.add_argument("--mmr", type=float, default=DEFAULT_MMR,
                   help="maintenance margin rate for the liquidation price")
    p.add_argument("--band-interval", default="30m")
    p.add_argument("--band-length", type=int, default=20)
    p.add_argument("--band-k", type=float, default=2.0)
    p.add_argument("--tick-interval", default="1m")
    p.add_argument("--fee", type=float, default=0.0005, help="taker fee per side")
    p.add_argument("--strategy", default="bounce", choices=STRATEGIES,
                   help="bounce = original (fade the band), breakout = trade "
                        "closes outside the band, exit at the middle band")
    p.add_argument("--stop", default="band", choices=STOP_MODES,
                   help="band = strategy's own stop, atr = entry -/+ mult x ATR, "
                        "pct = entry -/+ mult percent, trail = trailing "
                        "mult x ATR (breakout only)")
    p.add_argument("--stop-mult", type=float, default=1.0,
                   help="band: scale of the original stop; atr: ATRs; pct: percent")
    p.add_argument("--atr-period", type=int, default=14)
    p.add_argument("--rsi", action=argparse.BooleanOptionalAction,
                   help="confirm entries with RSI (default: RSI_FILTER in .env)")
    p.add_argument("--kdj", action=argparse.BooleanOptionalAction,
                   help="confirm entries with KDJ (default: KDJ_FILTER in .env)")
    p.add_argument("--compare", action="store_true",
                   help="run no filter, RSI, KDJ and RSI+KDJ side by side")
    src = p.add_argument_group("data source (default: download from Binance)")
    src.add_argument("--ticks-csv", help="read tick candles from this CSV instead of Binance")
    src.add_argument("--bands-csv", help="band candles CSV (default: built from the ticks)")
    src.add_argument("--synthetic", action="store_true",
                     help="use a random price path (no network), for trying the reports")
    src.add_argument("--seed", type=int, default=1, help="seed for --synthetic")
    out = p.add_argument_group("outputs (the last run with --compare)")
    out.add_argument("--trades-csv", help="write every trade to this CSV")
    out.add_argument("--equity-csv", help="write the equity curve to this CSV")
    out.add_argument("--html", help="write an HTML report with the equity curve")
    out.add_argument("--leverages-table", default=",".join(map(str, report.DEFAULT_LEVERAGES)),
                     help="comma-separated leverages for the report's leverage table")
    g = p.add_argument_group("sweep")
    g.add_argument("--sweep", action="store_true",
                   help="run every combination below with a train/test split")
    g.add_argument("--strategies", default="bounce",
                   help="any of bounce,breakout")
    g.add_argument("--symbols", default="TRXUSDT,XRPUSDT,DOGEUSDT,ETHUSDT,BTCUSDT")
    g.add_argument("--band-intervals", default="15m,30m,1h,4h")
    g.add_argument("--filters", default="off,rsi",
                   help="any of off,rsi,kdj,rsi+kdj")
    g.add_argument("--stops", default="band:1,band:1.5,band:2,atr:1.5,atr:2,atr:3,pct:1,pct:2",
                   help="mode:mult pairs (trail:N is used by breakout only)")
    g.add_argument("--leverages", default="29,10,5")
    g.add_argument("--train-frac", type=float, default=2 / 3,
                   help="share of the days used to rank combos (rest = test)")
    g.add_argument("--min-trades", type=int, default=20,
                   help="ignore combos with fewer train trades than this")
    g.add_argument("--top", type=int, default=15)
    g.add_argument("--sweep-csv", default="sweep.csv",
                   help="write every combo's results here")
    a = p.parse_args()
    if a.days is None:
        a.days = 90 if a.sweep else 30
    if not 0 < a.train_frac < 1:
        raise SystemExit("--train-frac must be between 0 and 1")
    # Thresholds and periods come from .env / environment (see .env.example).
    base = load_filters()
    if a.sweep:
        if a.synthetic or a.ticks_csv or a.html or a.trades_csv or a.equity_csv:
            raise SystemExit("--sweep downloads its own data and writes --sweep-csv; "
                             "it can't be combined with the data source or output options")
        sweep(a, base, FuturesClient(LIVE_REST))
        return
    if a.strategy == "bounce" and a.stop == "trail":
        raise SystemExit("--stop trail only works with --strategy breakout")
    if a.bands_csv and not a.ticks_csv:
        raise SystemExit("--bands-csv needs --ticks-csv")

    chosen = replace(base,
                     use_rsi=base.use_rsi if a.rsi is None else a.rsi,
                     use_kdj=base.use_kdj if a.kdj is None else a.kdj)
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
        start -= start % band_ms  # begin on a band candle, so its high/low are complete
        print(f"Downloading {a.days} days of {a.symbol} candles...")
        # Extra warm-up candles so RSI/KDJ/ATR have settled before the first tick.
        warmup = max(a.band_length, base.history, 10 * a.atr_period) + 1
        bands = download(client, a.symbol, a.band_interval, start - warmup * band_ms, end)
        ticks = download(client, a.symbol, a.tick_interval, start, end)
    runs = ([replace(base, use_rsi=r, use_kdj=k)
             for r, k in ((False, False), (True, False), (False, True), (True, True))]
            if a.compare else [chosen])
    print(f"Data: {source}")
    print(f"Strategy: {a.strategy}  stop: {a.stop} x{a.stop_mult:g}  "
          f"leverage: {a.leverage}x")
    trades = []
    for f in runs:
        prep = prepare(ticks, bands, band_ms, a.band_length, a.band_k, f, a.atr_period)
        trades, strat = replay(prep, a.quantity, a.notional, a.fee, a.stop,
                               a.stop_mult, a.leverage, a.mmr, a.strategy)
        print(f"\n== Entry filters: {f.describe()} ==")
        if a.compare:
            print(summary(trades, a.leverage))
        if f.enabled:
            print(f"Bounces skipped by filter: {strat.skipped_long} long, "
                  f"{strat.skipped_short} short")

    # The full report covers the last run. Each leverage gets its own replay, so
    # its liquidations come from candle highs and lows and free up later trades.
    trades = report.enrich(trades, ticks)
    m = report.metrics(trades, a.leverage)
    leverages = sorted({int(x) for x in _csv_list(a.leverages_table)} | {a.leverage})
    lev_rows = [report.leverage_row(
        replay(prep, a.quantity, a.notional, a.fee, a.stop, a.stop_mult, lev,
               a.mmr, a.strategy)[0], lev, a.mmr) for lev in leverages] if trades else []
    if not a.compare:
        print(report.format_text(m, lev_rows))

    if a.trades_csv and trades:
        report.write_trades_csv(a.trades_csv, trades)
        print(f"Wrote {a.trades_csv}")
    curve = report.equity_curve(trades, ticks[0][0]) if trades else []
    if a.equity_csv and trades:
        report.write_equity_csv(a.equity_csv, curve)
        print(f"Wrote {a.equity_csv}")
    if a.html:
        title = f"Backtest: {a.symbol}" + (" (synthetic data)" if a.synthetic else "")
        size = f"{a.notional:g} USDT per trade" if a.notional else f"Qty {a.quantity:g}"
        note = (f"Data: {source}. Strategy {a.strategy}, stop {a.stop} x{a.stop_mult:g}, "
                f"entry filters {runs[-1].describe()}. {size}, fee {a.fee:.3%} per side, "
                f"bands {a.band_interval}, ticks {a.tick_interval}. Funding is not included.")
        report.write_html(a.html, title, m, curve, lev_rows, trades, note)
        print(f"Wrote {a.html}")


if __name__ == "__main__":
    main()
