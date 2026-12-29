"""Daily report on the portfolio bot's demo run, next to what the backtest expected.

    python -m bot.demo_report            # write demo_report.html and open it
    python -m bot.demo_report --no-open  # only write it, for a scheduled task
    python -m bot.demo_report --sample   # the same report on made-up data

It only reads. It can't place, change or cancel an order, and it can run while the bot
is running. The best time is any time after 00:30 UTC, when the daily trades are done.

The comparison covers full UTC days only. The day the bot started is left out, because the
backtest has no such thing as half a day. See README.md for what each number means.
"""

import argparse
import datetime as dt
import logging
import os
import sys
import webbrowser
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from .config import LIVE_REST, load_config
from .demo_data import (ReadOnlyClient, Store, daily_marks, load_market_history, read_problems,
                        read_runs, update_minute_marks, update_store)
from .portfolio import (DAY_MS, HALT_FILE, HISTORY_FILE, ROOT, STATE_FILE, STOP_PREFIX,
                        is_candidate, parse_rules)
from .safety import MAX_DROP, SHORT_STOP, State
from .signals import MAJORS, Market, combine, sleeves

log = logging.getLogger("report")

DATA_FILE = "demo_report_data.json"
PAGE_FILE = "demo_report.html"

# What the backtest assumes and found; see research/ideas.py and research/README.md.
FEE = 0.0005
SLIPPAGE = 0.0003
COST = FEE + SLIPPAGE
SURVIVABLE_COST = 0.002      # the blend still made money at this cost per side
YEARLY_RETURN, SHARPE = 0.16, 1.10

ODD_FILL = 0.01              # a fill this far from the mark price is a demo oddity, not a cost
ON_TIME_HOURS = 1            # a run later than 01:00 UTC counts as late
DAY = pd.Timedelta(days=1)
STRATEGIES = {"carry": "Funding carry", "trend": "Trend on BTC and ETH",
              "momentum": "Momentum ranking"}


# ---------- what the demo account did ----------
@dataclass
class Account:
    """The demo account as Binance reports it now, plus its history since the start."""
    now_ms: int
    equity: float
    quantity: dict[str, float]
    entry: dict[str, float]
    marks_now: dict[str, float]
    income: list[dict]
    trades: list[dict]
    marks: pd.DataFrame           # mark price at the end of each finished day


@dataclass
class Replay:
    """The account rebuilt day by day. Tables have one row per UTC day, the last one unfinished."""
    days: pd.DataFrame            # start, price, fees, funding, other, moved, end
    price: pd.DataFrame           # price result per coin
    funding: pd.DataFrame         # funding per coin
    held: pd.DataFrame            # quantity per coin at the start of the day
    before: pd.DataFrame          # mark price at the start of the day
    after: pd.DataFrame           # mark price at the end of the day
    mismatch: float               # price result against Binance's own profit figures
    missing_marks: list[str]


def income_kind(income_type: str) -> str:
    if income_type == "REALIZED_PNL":
        return "realized"
    if income_type == "COMMISSION":
        return "fees"
    if income_type == "FUNDING_FEE":
        return "funding"
    if "TRANSFER" in income_type or "BONUS" in income_type or "DEPOSIT" in income_type:
        return "moved"          # money put in or taken out, not a result
    return "other"


def day_of(ms) -> pd.Timestamp:
    return pd.Timestamp(ms, unit="ms").floor("D")


def replay_account(account: Account, start: pd.Timestamp) -> Replay:
    """Work backwards from today's balance and positions through every fill and booking."""
    index = pd.date_range(start, day_of(account.now_ms))
    start_ms = int(start.timestamp() * 1000)
    fills = pd.DataFrame([{
        "day": day_of(t["time"]), "symbol": t["symbol"], "price": float(t["price"]),
        "quantity": float(t["qty"]) * (1 if t["side"] == "BUY" else -1)}
        for t in account.trades if t["time"] >= start_ms],
        columns=["day", "symbol", "price", "quantity"])
    booked = pd.DataFrame([{
        "day": day_of(r["time"]), "symbol": r["symbol"], "kind": income_kind(r["incomeType"]),
        "amount": float(r["income"])}
        for r in account.income if r["time"] >= start_ms],
        columns=["day", "symbol", "kind", "amount"])

    symbols = sorted(set(account.quantity) | set(fills["symbol"]))

    def table(frame, values):
        if frame.empty:
            return pd.DataFrame(0.0, index, symbols)
        return (frame.pivot_table(index="day", columns="symbol", values=values, aggfunc="sum")
                .reindex(index=index, columns=symbols).fillna(0.0))

    after = account.marks.reindex(index=index, columns=symbols)
    after.iloc[-1] = pd.Series(account.marks_now).reindex(symbols)
    before = account.marks.reindex(index=index - DAY, columns=symbols).set_axis(index)

    bought = table(fills, "quantity")
    now = pd.Series(account.quantity, dtype=float).reindex(symbols).fillna(0.0)
    held = now - bought[::-1].cumsum()[::-1]
    size = fills["quantity"].abs().groupby(fills["symbol"]).max().reindex(symbols).fillna(0)
    held = held.where(held.abs() > 1e-6 * size, 0.0)     # rounding left over from the sums

    needed = (held != 0) | (bought != 0)
    missing = [s for s in symbols if (needed[s] & (before[s].isna() | after[s].isna())).any()]
    before, after = before.ffill().bfill(), after.ffill().bfill()

    fills["value"] = fills["quantity"] * fills["price"]
    price = held * (after - before) + bought * after - table(fills, "value")
    price = price.fillna(0.0)

    daily = booked.pivot_table(index="day", columns="kind", values="amount", aggfunc="sum") \
        if len(booked) else pd.DataFrame()
    daily = daily.reindex(index=index, columns=["realized", "fees", "funding", "other", "moved"]
                          ).fillna(0.0)
    days = daily.drop(columns="realized")
    days.insert(0, "price", price.sum(axis=1))
    days["result"] = days[["price", "fees", "funding", "other"]].sum(axis=1)
    change = days["result"] + days["moved"]
    days["end"] = account.equity - change[::-1].cumsum()[::-1].shift(-1, fill_value=0.0)
    days["start"] = days["end"] - change

    # Closed plus open profit must equal the price result, if the account started empty.
    mismatch = 0.0
    if (held.iloc[0] == 0).all():
        unrealized = sum(q * (account.marks_now[s] - account.entry[s])
                         for s, q in account.quantity.items())
        mismatch = days["price"].sum() - daily["realized"].sum() - unrealized
    funding = table(booked[booked["kind"] == "funding"], "amount")
    return Replay(days, price, funding, held, before, after, mismatch, missing)


# ---------- what the backtest expected ----------
def backtest_days(market: Market, weights: pd.DataFrame) -> pd.DataFrame:
    """The same sums as research/ideas.py, but with price, funding and cost kept apart."""
    weights = weights.reindex_like(market.close).fillna(0).where(market.close.notna(), 0)
    held = weights.shift(1).fillna(0)
    traded = (weights - held).abs().sum(axis=1).shift(1).fillna(0)
    return pd.DataFrame({"price": (held * market.returns.fillna(0)).sum(axis=1),
                         "funding": -(held * market.funding).sum(axis=1),
                         "traded": traded})


def split_by_strategy(replay: Replay, parts: dict, capital: pd.Series,
                      run_days: pd.DatetimeIndex) -> pd.DataFrame:
    """Demo result of each strategy before fees, in USDT per day.

    Several strategies can hold the same coin, and Binance only sees their sum. So each one
    is credited with the position it asked for at the last daily run, at demo prices and
    funding. What that doesn't explain (fills, rounding, skipped coins, missed runs) is
    left over and reported as such."""
    index = capital.index
    last_run = pd.Series(run_days, run_days).reindex(index, method="ffill")
    notional = replay.held * replay.before
    move = (replay.after / replay.before - 1).loc[index].fillna(0.0)
    rate = (replay.funding / notional.where(notional != 0)).loc[index].fillna(0.0)
    out = {}
    for name, weights in parts.items():
        asked = weights.reindex(columns=move.columns).fillna(0.0)
        asked = asked.reindex(pd.DatetimeIndex(last_run) - DAY).fillna(0.0).set_axis(index)
        out[name] = (asked * (move + rate)).sum(axis=1) * capital
    return pd.DataFrame(out)


# ---------- checks ----------
@dataclass
class Check:
    level: str       # ok, warn, bad or info
    title: str
    text: str


def check_stops(positions, stops) -> dict:
    """Which open shorts have no working stop on Binance."""
    held = {}
    for o in stops:
        if o["clientAlgoId"].startswith(STOP_PREFIX) and o.get("side", "BUY") == "BUY":
            held.setdefault(o["symbol"], []).append(float(o["triggerPrice"]))
    shorts = {s: p for s, p in positions.items() if p.quantity < 0}
    wrong = [s for s, p in shorts.items() if s in held
             and not any(abs(t / (p.entry * (1 + SHORT_STOP)) - 1) < 0.01 for t in held[s])]
    return {"shorts": len(shorts), "missing": sorted(set(shorts) - set(held)),
            "wrong": sorted(wrong)}


def classify_days(runs: pd.DataFrame, start: pd.Timestamp, now: pd.Timestamp) -> pd.Series:
    """on time, late, missed or due for each UTC day since the start."""
    out = {}
    for day in pd.date_range(start, now.floor("D")):
        times = runs.index[runs.index.floor("D") == day]
        if day == start:
            out[day] = "started"
        elif len(times):
            out[day] = "on time" if times[0] < day + pd.Timedelta(hours=ON_TIME_HOURS) else "late"
        elif now < day + pd.Timedelta(hours=ON_TIME_HOURS):
            out[day] = "due"
        else:
            out[day] = "missed"
    return pd.Series(out)


def measure_fills(trades: list[dict], minute_marks: dict, replay: Replay,
                  start_ms: int) -> dict:
    """Traded value, and how much worse than the mark price the fills were.

    Demo has its own thin order book, so a coin can trade far from the mark price, which
    follows the real market. One such fill can outweigh all the others. They are kept
    out of the average and listed with their effect in USDT (above 0 is a gain)."""
    value = measured = slipped = drifted = after_start = 0.0
    odd: dict[str, float] = {}
    for t in trades:
        if t["time"] < start_ms:
            continue
        price, size = float(t["price"]), float(t["price"]) * float(t["qty"])
        side = 1 if t["side"] == "BUY" else -1
        value += size
        mark = minute_marks.get(f"{t['symbol']}|{t['time'] - t['time'] % 60_000}")
        if not mark:
            continue
        if abs(price / mark - 1) > ODD_FILL:
            odd[t["symbol"]] = odd.get(t["symbol"], 0.0) - side * (price - mark) * float(t["qty"])
            continue
        measured += size
        slipped += side * (price / mark - 1) * size
        day = day_of(t["time"])
        midnight = replay.before.at[day, t["symbol"]]
        if day > replay.days.index[0] and midnight > 0:     # the bot can start at any hour
            after_start += size
            drifted += side * (mark / midnight - 1) * size
    return {"value": value, "slippage": slipped / measured if measured else None,
            "drift": drifted / after_start if after_start else None, "odd": odd}


@dataclass
class Report:
    now: pd.Timestamp
    start: pd.Timestamp
    equity: float
    drop: float                   # from the best balance, as a share
    worst_drop: float
    days: pd.DataFrame            # full days compared: demo and backtest, share of capital
    today: float
    start_day: float
    strategies: list[dict]
    costs: dict
    runs: pd.Series
    checks: list[Check]
    problems: list[str]
    stops: dict
    sample: bool = False
    notes: list[str] = field(default_factory=list)


def percent(x: float, places: int = 2) -> str:
    text = f"{x * 100:+.{places}f}%"
    return text.replace("-", "\N{MINUS SIGN}") if float(text[:-1]) else f"{0:.{places}f}%"


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def make_checks(stops, history, runs, costs, days, replay, bot_runs, halted) -> list[Check]:
    checks = []

    def add(level, title, text):
        checks.append(Check(level, title, text))

    if halted:
        add("bad", "The bot is stopped", f"{halted}. It won't trade again until you run "
            "python -m bot.portfolio --resume and start it.")

    unprotected = stops["missing"] + stops["wrong"]
    earlier = sum(bool(h["missing"] or h["wrong"]) for h in history.values())
    if unprotected:
        add("bad", "A short has no proper stop",
            f"{', '.join(unprotected)}: no stop at 50% above the entry was found on Binance. "
            "Check that the bot is running; it repairs its stops every hour.")
    elif stops["shorts"]:
        add("ok", "Every short has its stop", f"{plural(stops['shorts'], 'short')} open, "
            "each with a stop held by Binance.")
    else:
        add("info", "No shorts are open", "There is nothing that needs a stop right now.")
    if earlier and not unprotected:
        add("warn", "Stops were missing before", f"On {plural(earlier, 'earlier report day')} "
            "at least one short had no stop. See the bot's warnings below.")

    missed, late = (runs == "missed").sum(), (runs == "late").sum()
    due = len(runs) - 1 - (runs == "due").sum()
    if missed or late:
        parts = ([f"{missed} missed"] if missed else []) + ([f"{late} late"] if late else [])
        add("warn", "Some daily runs did not happen on time", f"Of {plural(due, 'daily run')}: "
            f"{' and '.join(parts)}. The usual cause is that the PC was off or asleep at 00:05 UTC.")
    elif due:
        add("ok", "No missed days", f"All {plural(due, 'daily run')} happened on time.")

    if costs["odd"]:
        effect = sum(costs["odd"].values())
        coins = sorted(costs["odd"], key=lambda s: -abs(costs["odd"][s]))
        named = ", ".join(coins[:5]) + (f" and {len(coins) - 5} more" if len(coins) > 5 else "")
        add("warn", "Some demo prices were far from the real market",
            f"Fills in {named} were more than {ODD_FILL:.0%} away from the mark price. Together "
            f"they {'added' if effect >= 0 else 'cost'} {abs(effect):,.2f} USDT, which a real "
            "account would probably not see. They are left out of the slippage figure.")

    if costs["slippage"] is not None:
        total = costs["fee_rate"] + costs["slippage"]
        text = (f"Fees plus slippage come to {total:.3%} of each trade. The backtest assumes "
                f"{COST:.2%}, and still made money at {SURVIVABLE_COST:.2%}.")
        if total > SURVIVABLE_COST:
            add("bad", "Trading costs far more than assumed", text)
        elif total <= 0:
            add("warn", "Trading costs look too low", text + " Trading can't cost less than "
                "nothing, so the demo's prices are flattering the result.")
        elif total > 1.5 * COST:
            add("warn", "Trading costs more than assumed", text)
        else:
            add("ok", "Trading costs are as assumed", text)

    if len(days) >= 5:
        gap = costs["funding_demo"] - costs["funding_backtest"]
        text = (f"The demo received {percent(costs['funding_demo'])} of the account in funding, "
                f"and the backtest expected {percent(costs['funding_backtest'])}.")
        if abs(gap) > max(0.002, 0.3 * abs(costs["funding_backtest"])):
            add("warn", "Funding differs from the backtest", text + " Funding carry earns its "
                "money from funding, so the demo can't show how that strategy does until these agree.")
        else:
            add("ok", "Funding matches the backtest", text)

    if len(days) >= 10:
        match = days["demo"].corr(days["backtest"])
        text = (f"Day by day, the demo and the backtest move together with a correlation of "
                f"{match:.2f} (1 is identical).")
        if match >= 0.8:
            add("ok", "The bot follows the strategy", text)
        else:
            add("warn", "The bot does not follow the strategy closely", text +
                " Look at missed days, skipped coins and costs before reading the results.")

    opening = replay.held.iloc[0]
    if (opening != 0).any():
        add("warn", "Some fills are missing", "The bot started with an empty account, but the fills "
            f"found don't add up to its positions in {', '.join(opening.index[opening != 0])}. The "
            "results of those coins are only roughly right.")
    start_equity = replay.days["start"].iloc[0]
    if abs(replay.mismatch) > 0.001 * start_equity:
        add("warn", "The account history does not add up", f"{replay.mismatch:+,.2f} USDT of the "
            "result can't be matched to Binance's own profit figures, so treat the split below "
            "with care.")
    logged = bot_runs[bot_runs.index.map(lambda t: t - t.floor("D") < pd.Timedelta(hours=1))]
    logged = logged["equity"].groupby(logged.index.floor("D")).first()
    logged = logged.drop(replay.days.index[0], errors="ignore")
    apart = (logged / replay.days["start"].reindex(logged.index) - 1).abs()
    if (apart > 0.03).any():
        add("warn", "The balance changed without a trade", f"On {apart.idxmax():%d %b} the bot "
            "logged a different balance from the one in the account history. A reset of the demo "
            "account does this.")
    if replay.missing_marks:
        add("info", "Some demo prices are missing", "The nearest known price was used for "
            f"{', '.join(replay.missing_marks)}.")
    order = {"bad": 0, "warn": 1, "ok": 2, "info": 3}
    return sorted(checks, key=lambda c: order[c.level])


# ---------- putting it together ----------
def build_report(trade, data, folder: Path, store: Store, capital: float | None = None,
                 sample: bool = False) -> Report:
    bot_runs = read_runs(folder / HISTORY_FILE.name)
    if bot_runs.empty:
        raise SystemExit("The portfolio bot has not finished a daily run yet, so there is nothing "
                         "to report. Start it with: python -m bot.portfolio")
    start = bot_runs.index[0].floor("D")
    trade.sync_time()
    now_ms = trade.server_time()
    now, start_ms = pd.Timestamp(now_ms, unit="ms"), int(start.timestamp() * 1000)

    log.info("Reading the demo account since %s", f"{start:%Y-%m-%d}")
    positions = trade.positions()
    bot_coins = set(State.load(folder / STATE_FILE.name).symbols)
    update_store(trade, store, bot_coins | set(positions), start_ms, now_ms)
    store.save()
    update_minute_marks(trade, store)
    income = [r for r in store.income.values() if r["asset"] == "USDT"]
    trades = list(store.trades.values())
    symbols = set(positions) | {t["symbol"] for t in trades if t["time"] >= start_ms}
    account = Account(now_ms, float(trade.account()["totalMarginBalance"]),
                      {s: p.quantity for s, p in positions.items()},
                      {s: p.entry for s, p in positions.items()}, trade.mark_prices(),
                      income, trades, daily_marks(trade, symbols, start, now_ms))
    stops = check_stops(positions, trade.stop_orders())
    store.stop_checks[f"{now:%Y-%m-%d}"] = stops
    store.save()

    replay = replay_account(account, start)
    traded_capital = replay.days["start"].clip(upper=capital or float("inf"))
    full = replay.days.index[1:-1]          # without the start day and today
    results = replay.days["result"] / traded_capital

    log.info("Working out what the backtest expected")
    rules, real = parse_rules(trade.exchange_info()), parse_rules(data.exchange_info())
    coins = [s for s in real if s in rules and is_candidate(s)]
    coins += sorted(bot_coins - set(coins))
    market = load_market_history(data, coins, start, now_ms)
    parts = sleeves(market)
    expected = backtest_days(market, combine(parts)).reindex(full).fillna(0.0)
    expected_total = expected["price"] + expected["funding"] - expected["traded"] * COST
    days = pd.DataFrame({"demo": results[full], "backtest": expected_total,
                         "balance": replay.days["end"][full]})

    money = traded_capital[full]
    run_days = pd.DatetimeIndex(sorted(set(bot_runs.index.floor("D"))))
    demo_parts = split_by_strategy(replay, parts, money, run_days).sum()
    booked = replay.days.loc[full]
    strategies = []
    for name, label in STRATEGIES.items():
        alone = backtest_days(market, parts[name]).reindex(full).fillna(0.0)
        strategies.append({"name": label, "demo": demo_parts[name],
                           "backtest": ((alone["price"] + alone["funding"]) * money).sum()})
    cost = -expected["traded"] * money
    strategies.append({"name": "Fees", "demo": booked["fees"].sum(), "backtest": (cost * FEE).sum()})
    strategies.append({"name": "Everything else",
                       "demo": booked["result"].sum() - sum(r["demo"] for r in strategies),
                       "backtest": (expected_total * money).sum()
                       - sum(r["backtest"] for r in strategies)})

    costs = measure_fills(trades, store.minute_marks, replay, start_ms)
    costs["fees"] = -replay.days["fees"].sum()
    costs["fee_rate"] = costs["fees"] / costs["value"] if costs["value"] else 0.0
    costs["funding_demo"] = (booked["funding"] / money).sum()
    costs["funding_backtest"] = expected["funding"].sum()

    # Returns are chained, so money put in or taken out doesn't look like a result.
    growth = (1 + replay.days["result"] / replay.days["start"]).cumprod()
    best = growth.cummax().clip(lower=1.0)
    halt_file = folder / HALT_FILE.name
    halted = halt_file.read_text(encoding="utf-8").strip() if halt_file.is_file() else ""
    runs = classify_days(bot_runs, start, now)
    history = {k: v for k, v in store.stop_checks.items() if k != f"{now:%Y-%m-%d}"}
    return Report(
        now=now, start=start, equity=account.equity, drop=growth.iloc[-1] / best.iloc[-1] - 1,
        worst_drop=(growth / best - 1).min(), days=days,
        today=results.iloc[-1], start_day=results.iloc[0], strategies=strategies, costs=costs,
        runs=runs, checks=make_checks(stops, history, runs, costs, days, replay, bot_runs, halted),
        problems=read_problems(folder / "portfolio.log", start.date()), stops=stops, sample=sample)


def compound(returns: pd.Series) -> float:
    return (1 + returns).prod() - 1


def ordinary_range(n: int) -> tuple[float, float]:
    """Where 19 of 20 results land after n days if the backtest is exactly right."""
    years = n / 365
    spread = 2 * YEARLY_RETURN / SHARPE * years ** 0.5
    return YEARLY_RETURN * years - spread, YEARLY_RETURN * years + spread


def headline(r: Report) -> str:
    n = len(r.days)
    if not n:
        return ("The bot has started, but no full UTC day has passed yet. The comparison with the "
                "backtest begins tomorrow.")
    demo, expected = compound(r.days["demo"]), compound(r.days["backtest"])
    return (f"After {plural(n, 'full day')} the demo is at {percent(demo)}. The backtest gives "
            f"{percent(expected)} for the same days.")


def caution(r: Report) -> str:
    low, high = ordinary_range(max(len(r.days), 1))
    years = (2 / SHARPE) ** 2
    return (f"This does not show whether the strategies make money. Even if the backtest is exactly "
            f"right, anything from {percent(low, 1)} to {percent(high, 1)} is ordinary luck over "
            f"{plural(max(len(r.days), 1), 'day')}, and telling skill from luck would take about "
            f"{years:.0f} years. A few weeks can show whether the bot trades as designed: right "
            "positions, stops in place, costs as assumed, no missed days.")


def as_text(r: Report) -> str:
    marks = {"ok": "OK  ", "warn": "LOOK", "bad": "BAD ", "info": "    "}
    lines = ["MADE-UP DATA, not your account"] if r.sample else []
    lines += [headline(r), f"Balance {r.equity:,.2f} USDT, {percent(r.drop, 1)} from its best "
              f"(the bot stops at -{MAX_DROP:.0%}).", ""]
    lines += [f"{marks[c.level]} {c.title}. {c.text}" for c in r.checks]
    return "\n".join(lines + ["", caution(r)])


def main():
    from .demo_page import write_page

    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--sample", action="store_true", help="show the report on made-up data")
    p.add_argument("--no-open", action="store_true", help="don't open the page in the browser")
    args = p.parse_args()
    for stream in (sys.stdout, sys.stderr):     # a Windows console can't print every coin name
        stream.reconfigure(errors="backslashreplace")
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    if args.sample:
        from .demo_sample import sample_report
        report, page = sample_report(), ROOT / "demo_report_sample.html"
    else:
        cfg = load_config()
        if cfg.live:
            raise SystemExit("This report is for the demo account. Set BINANCE_LIVE=false in .env.")
        capital = float(os.environ.get("PORTFOLIO_CAPITAL") or 0) or None
        report = build_report(ReadOnlyClient(cfg.rest_url, cfg.api_key, cfg.api_secret),
                              ReadOnlyClient(LIVE_REST), ROOT, Store(ROOT / DATA_FILE), capital)
        page = ROOT / PAGE_FILE
    write_page(page, report)
    print("\n" + as_text(report) + f"\n\nFull report: {page}")
    if not args.no_open:
        webbrowser.open(page.as_uri())


if __name__ == "__main__":
    main()
