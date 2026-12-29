"""Everything the demo report reads: the Binance account, prices and the bot's own files.

Nothing here can place, change or cancel an order. ReadOnlyClient refuses every request
that is not a plain read.
"""

import concurrent.futures as cf
import csv
import datetime as dt
import json
import logging
import os
import re
import time
from pathlib import Path

import pandas as pd

from .binance_client import BinanceError, FuturesClient
from .portfolio import DAY_MS, FUNDING_DAYS, HISTORY_DAYS, TREND_HISTORY_DAYS, WORKERS
from .signals import MAJORS, Market

log = logging.getLogger("report")

PAGE = 1000                 # most rows Binance returns at once
FUNDING_PAGE = 200          # Binance allows far fewer funding requests with bigger pages
WEEK_MS = 7 * DAY_MS - 1    # longest period one account request may cover
MAX_CANDLES = 1500
PAUSE_S = 0.1               # keeps well under the request limit the bot shares


class ReadOnlyClient(FuturesClient):
    def _request(self, method, path, params=None, signed=False):
        if method != "GET":
            raise PermissionError(f"The report only reads. Refused: {method} {path}")
        return super()._request(method, path, params, signed)

    def income(self, start_ms: int, end_ms: int) -> list[dict]:
        """Realized profit, fees, funding and transfers (Binance keeps three months)."""
        time.sleep(PAUSE_S)
        return self._request("GET", "/fapi/v1/income",
                             {"startTime": start_ms, "endTime": end_ms, "limit": PAGE}, signed=True)

    def user_trades(self, symbol: str, start_ms: int, end_ms: int) -> list[dict]:
        time.sleep(PAUSE_S)
        return self._request("GET", "/fapi/v1/userTrades",
                             {"symbol": symbol, "startTime": start_ms, "endTime": end_ms,
                              "limit": PAGE}, signed=True)

    def mark_klines(self, symbol: str, interval: str, start_ms: int, limit: int) -> list:
        time.sleep(PAUSE_S)
        return self._request("GET", "/fapi/v1/markPriceKlines",
                             {"symbol": symbol, "interval": interval, "startTime": start_ms,
                              "limit": limit})


# ---------- saved account history ----------
class Store:
    """Account history kept on disk, because Binance deletes it after three months."""

    def __init__(self, path: Path | None = None):
        self.path = path
        saved = {}
        if path and path.is_file():
            saved = json.loads(path.read_text(encoding="utf-8"))
        self.income: dict[str, dict] = saved.get("income", {})
        self.trades: dict[str, dict] = saved.get("trades", {})
        self.minute_marks: dict[str, float] = saved.get("minute_marks", {})
        self.stop_checks: dict[str, dict] = saved.get("stop_checks", {})
        self.read_until: int = saved.get("read_until", 0)
        self.trades_until: dict[str, int] = saved.get("trades_until", {})

    def save(self) -> None:
        if not self.path:
            return
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps({
            "income": self.income, "trades": self.trades, "minute_marks": self.minute_marks,
            "stop_checks": self.stop_checks, "read_until": self.read_until,
            "trades_until": self.trades_until}), encoding="utf-8")
        os.replace(temporary, self.path)


def fetch_period(get, start: int, end: int) -> list[dict]:
    """All rows from start to end, both included, however many pages that takes.

    A full page is split in two, so it doesn't matter which end Binance cuts off."""
    if end - start > WEEK_MS:
        return (fetch_period(get, start, start + WEEK_MS)
                + fetch_period(get, start + WEEK_MS + 1, end))
    rows = get(start, end)
    if len(rows) < PAGE or end == start:
        return rows
    middle = (start + end) // 2
    return fetch_period(get, start, middle) + fetch_period(get, middle + 1, end)


def update_store(client, store: Store, symbols, start_ms: int, now_ms: int) -> None:
    # A day of overlap picks up entries that Binance booked late.
    since = max(start_ms, store.read_until - DAY_MS)
    for row in fetch_period(client.income, since, now_ms):
        key = f"{row['incomeType']}|{row['tranId']}|{row['symbol']}|{row.get('tradeId', '')}"
        store.income[key] = row
    store.read_until = now_ms

    # Ask for every coin by name. A tiny fill can be free, and then nothing in the income
    # history points to it.
    for symbol in sorted(set(symbols) | {r["symbol"] for r in store.income.values()
                                         if r["symbol"]}):
        def get(start, end, symbol=symbol):
            return client.user_trades(symbol, start, end)

        since = max(start_ms, store.trades_until.get(symbol, 0) - DAY_MS)
        for t in fetch_period(get, since, now_ms):
            store.trades[f"{symbol}|{t['id']}"] = t
        store.trades_until[symbol] = now_ms


def update_minute_marks(client, store: Store) -> None:
    """The mark price at the start of each minute in which something was filled."""
    for t in store.trades.values():
        minute = t["time"] - t["time"] % 60_000
        key = f"{t['symbol']}|{minute}"
        if key in store.minute_marks:
            continue
        rows = client.mark_klines(t["symbol"], "1m", minute, 1)
        if rows and rows[0][0] == minute:
            store.minute_marks[key] = float(rows[0][1])


def daily_marks(client, symbols, first_day: pd.Timestamp, now_ms: int) -> pd.DataFrame:
    """Demo mark price at the end of each finished UTC day, from the day before first_day."""
    start = int((first_day - pd.Timedelta(days=1)).timestamp() * 1000)
    today = now_ms - now_ms % DAY_MS
    index = pd.date_range(pd.Timestamp(start, unit="ms"),
                          pd.Timestamp(today, unit="ms") - pd.Timedelta(days=1))
    table = pd.DataFrame(index=index, columns=sorted(symbols), dtype=float)
    for symbol in table:
        for row in client.mark_klines(symbol, "1d", start, min(len(index) + 1, MAX_CANDLES)):
            if row[0] < today:
                table.loc[pd.Timestamp(row[0], unit="ms"), symbol] = float(row[4])
    return table


# ---------- market history for the backtest ----------
def load_market_history(data, symbols, first_day: pd.Timestamp, now_ms: int) -> Market:
    """Like portfolio.load_market, but going back far enough to replay every day of the run."""
    today = now_ms - now_ms % DAY_MS
    run_days = (pd.Timestamp(today, unit="ms") - first_day).days

    def candles(symbol):
        days = TREND_HISTORY_DAYS if symbol in MAJORS else HISTORY_DAYS
        try:
            rows = data.klines(symbol, "1d", min(days + run_days + 1, MAX_CANDLES))
        except BinanceError as e:       # such as a coin that was delisted during the run
            log.warning("No price history for %s: %s", symbol, e)
            return []
        return [r for r in rows if r[0] < today]

    close, volume = {}, {}
    with cf.ThreadPoolExecutor(WORKERS) as pool:
        for symbol, rows in zip(symbols, pool.map(candles, symbols)):
            if rows:
                index = pd.to_datetime([r[0] for r in rows], unit="ms")
                close[symbol] = pd.Series([float(r[4]) for r in rows], index)
                volume[symbol] = pd.Series([float(r[7]) for r in rows], index)
    close = pd.DataFrame(close).sort_index().asfreq("D")
    volume = pd.DataFrame(volume)

    # Positions can date from the weekly rebalance before the first day.
    ranked = Market(close, volume, pd.DataFrame(index=close.index)).top()
    ranked = ranked.loc[first_day - pd.Timedelta(days=9):].any()
    ranked = sorted(set(ranked.index[ranked]) | set(MAJORS))
    since = int((first_day - pd.Timedelta(days=FUNDING_DAYS + 9)).timestamp() * 1000)

    def daily_funding(symbol):
        rows = page = data.funding_history(symbol, since, FUNDING_PAGE)
        while len(page) == FUNDING_PAGE:
            page = data.funding_history(symbol, rows[-1]["fundingTime"] + 1, FUNDING_PAGE)
            rows = rows + page
        index = pd.to_datetime([r["fundingTime"] for r in rows], unit="ms")
        rates = pd.Series([float(r["fundingRate"]) for r in rows], index, dtype=float)
        return rates.groupby(rates.index.floor("D")).sum()

    with cf.ThreadPoolExecutor(WORKERS) as pool:
        funding = pd.DataFrame(dict(zip(ranked, pool.map(daily_funding, ranked))))
    return Market(close, volume, funding)


# ---------- the bot's own files ----------
def read_runs(path: Path) -> pd.DataFrame:
    """The bot's log of daily runs: time, equity and number of positions."""
    if not path.is_file():
        return pd.DataFrame({"equity": [], "positions": []}, index=pd.DatetimeIndex([]))
    with path.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    return pd.DataFrame({"equity": [float(r["equity"]) for r in rows],
                         "positions": [int(r["positions"]) for r in rows]},
                        index=pd.DatetimeIndex([r["time_utc"] for r in rows])).sort_index()


def read_problems(path: Path, since: dt.date) -> list[str]:
    """Warnings and errors the bot has logged since a date (in the PC's own time)."""
    if not path.is_file():
        return []
    with path.open(encoding="utf-8", errors="replace") as f:
        return [line.strip() for line in f
                if re.match(r"\d{4}-\d\d-\d\d \S+ (WARNING|ERROR|CRITICAL) ", line)
                and line[:10] >= since.isoformat()]
