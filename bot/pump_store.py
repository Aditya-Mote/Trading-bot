"""What the pump watcher has seen, kept in one SQLite file so a restart loses nothing."""

import csv
import json
import sqlite3
import zlib
from pathlib import Path

TABLES = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value INTEGER);
CREATE TABLE IF NOT EXISTS pumps (
    id INTEGER PRIMARY KEY, symbol TEXT, bar INTEGER, price REAL, day_ago REAL,
    done INTEGER DEFAULT 0, UNIQUE (symbol, bar));
CREATE TABLE IF NOT EXISTS books (
    id INTEGER PRIMARY KEY, symbol TEXT, ms INTEGER, summary TEXT, levels BLOB);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY, pump_id INTEGER, symbol TEXT, rule TEXT, entered_ms INTEGER,
    entry REAL, slip REAL, live INTEGER, rise REAL, book_id INTEGER, sells_to_buys REAL,
    next_ms INTEGER, last REAL, exit_ms INTEGER, exit REAL, how TEXT, funding REAL,
    profit REAL, UNIQUE (pump_id, rule));
"""
YES, NO, OWN = "you said yes", "you said no", "your own pick"
YOURS = (YES, NO, OWN)


class Store:
    def __init__(self, path: Path | str):
        self.db = sqlite3.connect(path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(TABLES)

    def all(self, sql: str, *values) -> list[sqlite3.Row]:
        return self.db.execute(sql, values).fetchall()

    def one(self, sql: str, *values) -> sqlite3.Row | None:
        return self.db.execute(sql, values).fetchone()

    def insert(self, table: str, **row) -> int:
        with self.db:
            return self.db.execute(
                f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                tuple(row.values())).lastrowid

    def update(self, table: str, row_id: int, **row) -> None:
        with self.db:
            self.db.execute(f"UPDATE {table} SET {', '.join(f'{k} = ?' for k in row)} WHERE id = ?",
                            (*row.values(), row_id))

    def get(self, key: str) -> int | None:
        row = self.one("SELECT value FROM meta WHERE key = ?", key)
        return row and row["value"]

    def set(self, key: str, value: int) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))

    def add_book(self, symbol: str, ms: int, summary: dict, depth: dict | None = None) -> int:
        """depth, the full list of orders, is only kept for the moment a trade starts."""
        levels = zlib.compress(json.dumps(depth).encode()) if depth else None
        return self.insert("books", symbol=symbol, ms=ms, summary=json.dumps(summary),
                           levels=levels)

    def export(self, folder: Path) -> list[Path]:
        """Write trades and order book totals as CSV files for Excel."""
        trades = [dict(r) for r in self.all("SELECT * FROM trades ORDER BY entered_ms")]
        books = []
        for r in self.all("SELECT symbol, ms, summary FROM books ORDER BY ms"):
            s = json.loads(r["summary"])
            row = {"symbol": r["symbol"], "ms": r["ms"], "price": s["price"]}
            for side in ("buys", "sells"):
                row |= {f"{side}_{i}pct": v for i, v in enumerate(s[side], 1)}
                value, price = s[f"biggest_{side}"] or (None, None)
                row |= {f"biggest_{side}": value, f"biggest_{side}_price": price}
            books.append(row)
        paths = []
        for name, rows in (("pump_trades.csv", trades), ("pump_books.csv", books)):
            path = folder / name
            with path.open("w", newline="", encoding="utf-8-sig") as f:
                if rows:
                    writer = csv.DictWriter(f, list(rows[0]))
                    writer.writeheader()
                    writer.writerows(rows)
            paths.append(path)
        return paths
