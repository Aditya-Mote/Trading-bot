import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from bot import demo_data, demo_report
from bot.binance_client import Position
from bot.demo_data import ReadOnlyClient, Store, fetch_period
from bot.demo_page import write_page
from bot.demo_report import (backtest_days, build_report, check_stops, classify_days, compound,
                             ordinary_range)
from bot.demo_sample import DAY_MS, SampleExchange, run_sample
from bot.signals import Market, blend

sys.path.insert(0, str(Path(__file__).parent.parent / "research"))
from ideas import COST, run  # noqa: E402


@pytest.fixture
def folder(tmp_path):
    return tmp_path


def levels(report):
    return {c.title: c.level for c in report.checks}


def report_for(folder, store=None, **settings):
    exchange = run_sample(folder, **settings)
    return exchange, build_report(exchange, exchange, folder, store or Store())


# ---------- only reading ----------
@pytest.mark.parametrize("call", [
    lambda c: c.market_order("BTCUSDT", "BUY", 1),
    lambda c: c.place_close_stop("BTCUSDT", "BUY", "1", "x"),
    lambda c: c.cancel_stop(1),
    lambda c: c.set_leverage("BTCUSDT", 5)])
def test_the_client_refuses_anything_but_reads(call, monkeypatch):
    client = ReadOnlyClient("https://example.invalid", "key", "secret")
    monkeypatch.setattr(client.session, "request",
                        lambda *a, **k: pytest.fail("a request was sent"))
    with pytest.raises(PermissionError):
        call(client)


# ---------- the backtest side ----------
def test_backtest_days_match_the_research_backtest():
    e = SampleExchange()
    market = Market(e.close, e.volume, e.funding)
    weights = blend(market)
    days = backtest_days(market, weights)
    ours = days["price"] + days["funding"] - days["traded"] * demo_report.COST
    pd.testing.assert_series_equal(ours, run(market, weights)[ours.index[0]:], check_names=False)
    assert demo_report.COST == pytest.approx(COST)


def test_replayed_market_gives_the_same_weights_as_the_full_history(folder):
    e = run_sample(folder)
    start = e.close.index[-31]
    pages, history = [], e.funding_history
    e.funding_history = lambda *a: pages.append(a[0]) or history(*a)
    market = demo_data.load_market_history(e, list(e.close), start, e.now)
    full = blend(Market(e.close, e.volume, e.funding))
    got = blend(market).loc[start:]
    pd.testing.assert_frame_equal(got, full.loc[got.index, got.columns],
                                  check_freq=False, check_index_type=False)
    assert pages.count("BTCUSDT") == 2      # more funding than fits on one page


# ---------- the demo side ----------
def test_a_perfect_run_matches_the_backtest(folder):
    _, r = report_for(folder, missed=(), late=())
    assert len(r.days) == 29
    assert compound(r.days["demo"]) == pytest.approx(compound(r.days["backtest"]), abs=0.004)
    assert r.days["demo"].corr(r.days["backtest"]) > 0.98
    assert set(levels(r).values()) == {"ok"}


def test_balances_are_rebuilt_exactly(folder):
    e, r = report_for(folder)
    # The sample account is worth this much at each midnight, worked out forwards.
    for day in r.days.index[[0, 10, -1]]:
        midnight = int(day.timestamp() * 1000) + DAY_MS
        wallet = 5000 + sum(float(b["income"]) for b in e.bookings if b["time"] < midnight)
        cost, held = {}, {}
        for t in e.fills:
            if t["time"] < midnight:
                q = float(t["qty"]) * (1 if t["side"] == "BUY" else -1)
                held[t["symbol"]] = held.get(t["symbol"], 0) + q
                cost[t["symbol"]] = cost.get(t["symbol"], 0) + q * float(t["price"])
        realized = sum(float(b["income"]) for b in e.bookings
                       if b["time"] < midnight and b["incomeType"] == "REALIZED_PNL")
        value = sum(q * e.close.at[day, s] - cost[s] for s, q in held.items())
        assert r.days.at[day, "balance"] == pytest.approx(wallet - realized + value, abs=0.01)


def test_the_parts_add_up_to_the_result(folder):
    e, r = report_for(folder)
    total = sum(s["demo"] for s in r.strategies)
    first, last = r.days.index[0], r.days["balance"].iloc[-1]
    before = r.days["balance"].iloc[0] / (1 + r.days["demo"].iloc[0])
    assert total == pytest.approx(last - before, abs=0.01)
    named = {s["name"]: s for s in r.strategies}
    assert abs(named["Everything else"]["demo"] - named["Everything else"]["backtest"]) < 40
    assert first == r.start + pd.Timedelta(days=1)


def test_a_deposit_is_not_a_profit(folder):
    e = run_sample(folder)
    before = build_report(e, e, folder, Store())
    booking = {"symbol": "", "incomeType": "TRANSFER", "income": "1000", "asset": "USDT",
               "time": e.now - 10 * DAY_MS, "tranId": 10**9, "tradeId": ""}
    e.bookings.append(booking)
    e.bookings.sort(key=lambda b: b["time"])
    e.wallet += 1000
    after = build_report(e, e, folder, Store())
    assert after.equity == pytest.approx(before.equity + 1000)
    assert compound(after.days["demo"]) == pytest.approx(compound(before.days["demo"]), abs=0.002)
    assert after.drop == pytest.approx(before.drop, abs=0.005)


def test_costs_are_measured(folder):
    _, r = report_for(folder, slippage=0.004)
    assert r.costs["fee_rate"] == pytest.approx(0.0005, rel=0.01)
    assert r.costs["slippage"] == pytest.approx(0.004, abs=0.0003)
    assert levels(r)["Trading costs far more than assumed"] == "bad"


@pytest.mark.parametrize("off, effect", [(0.93, 1), (1.07, -1)])
def test_one_odd_demo_price_does_not_hide_the_costs(folder, off, effect):
    e = run_sample(folder)
    normal = build_report(e, e, folder, Store()).costs["slippage"]
    t = max((t for t in e.fills if t["side"] == "BUY"),
            key=lambda t: float(t["price"]) * float(t["qty"]))
    mark = e.mark(t["symbol"], t["time"] - t["time"] % 60_000)
    t["price"] = str(mark * off)
    r = build_report(e, e, folder, Store())
    assert r.costs["slippage"] == pytest.approx(normal, abs=3e-5)
    assert r.costs["odd"] == {t["symbol"]: pytest.approx(effect * 0.07 * mark * float(t["qty"]))}
    assert levels(r)["Some demo prices were far from the real market"] == "warn"
    assert levels(r)["Trading costs are as assumed"] == "ok"


def test_costs_below_zero_are_not_called_ok(folder):
    _, r = report_for(folder, slippage=-0.002)
    assert levels(r)["Trading costs look too low"] == "warn"


def test_a_balance_reset_is_noticed(folder):
    e = run_sample(folder)
    e.wallet += 3000        # nothing in the account history explains this
    assert levels(build_report(e, e, folder, Store()))[
        "The balance changed without a trade"] == "warn"


def test_no_result_yet_on_the_first_day(folder):
    _, r = report_for(folder, run_days=0, missed=(), late=())
    assert r.days.empty
    write_page(folder / "r.html", r)
    assert "needs one full day" in (folder / "r.html").read_text(encoding="utf-8")
    assert "no full UTC day has passed" in demo_report.as_text(r)


def test_nothing_to_report_before_the_first_run(folder):
    e = SampleExchange()
    with pytest.raises(SystemExit, match="not finished a daily run"):
        build_report(e, e, folder, Store())


# ---------- stops and missed days ----------
def test_every_short_needs_its_own_stop():
    positions = {"A": Position(-1, 10, 10), "B": Position(-1, 10, 10), "C": Position(-1, 10, 10),
                 "D": Position(1, 10, 10)}
    stops = [{"symbol": "A", "clientAlgoId": "pfstop-1", "triggerPrice": "15"},
             {"symbol": "B", "clientAlgoId": "pfstop-2", "triggerPrice": "30"},
             {"symbol": "C", "clientAlgoId": "by-hand", "triggerPrice": "15"}]
    assert check_stops(positions, stops) == {"shorts": 3, "missing": ["C"], "wrong": ["B"]}


def test_a_missing_stop_is_shown_first(folder):
    e = run_sample(folder)
    e.stops = e.stops[1:]
    store = Store()
    r = build_report(e, e, folder, store)
    assert r.checks[0].level == "bad" and "proper stop" in r.checks[0].title
    assert len(list(store.stop_checks.values())[0]["missing"]) == 1


def test_missed_and_late_days():
    runs = pd.DataFrame({"equity": 1.0, "positions": 1}, index=pd.DatetimeIndex(
        ["2026-12-01 14:00", "2026-12-02 00:06", "2026-12-04 08:00", "2026-12-05 00:06"]))
    days = classify_days(runs, pd.Timestamp("2026-12-01"), pd.Timestamp("2026-12-06 00:03"))
    assert list(days) == ["started", "on time", "missed", "late", "on time", "due"]


def test_a_stopped_bot_is_reported(folder):
    e = run_sample(folder)
    (folder / "portfolio_halt.txt").write_text("2026-06-30 00:10 UTC: closed by hand\n")
    assert levels(build_report(e, e, folder, Store()))["The bot is stopped"] == "bad"


# ---------- reading and saving history ----------
def test_long_periods_and_full_pages_are_read_completely(monkeypatch):
    monkeypatch.setattr(demo_data, "PAGE", 10)
    rows = [{"time": int(t)} for t in np.linspace(0, 20 * DAY_MS, 300)]

    def newest_first_page(start, end):      # whichever end Binance cuts off
        assert end - start <= demo_data.WEEK_MS
        return [r for r in rows if start <= r["time"] <= end][-10:]

    got = fetch_period(newest_first_page, 0, 20 * DAY_MS)
    assert sorted(r["time"] for r in got) == [r["time"] for r in rows]


def test_a_second_report_reads_only_what_is_new(folder):
    e = run_sample(folder)
    first = build_report(e, e, folder, Store(folder / "data.json"))
    calls, trade_calls = [], []
    e.user_trades = lambda *a: trade_calls.append(a) or []
    e.income, income = lambda s, t: calls.append((s, t)) or income(s, t), e.income
    second = build_report(e, e, folder, Store(folder / "data.json"))
    assert len(calls) == 1 and calls[0][1] - calls[0][0] == DAY_MS
    assert all(end - start == DAY_MS for _, start, end in trade_calls)
    pd.testing.assert_frame_equal(first.days, second.days)


def test_fills_without_a_fee_are_found(folder):
    e = run_sample(folder)
    normal = build_report(e, e, folder, Store())
    is_open = [s for s, q in e.held.items() if q]
    closed = [s for s, q in e.held.items() if not q]
    assert closed
    for symbol in (is_open[-1], closed[0]):
        for b in [b for b in e.bookings if b["symbol"] == symbol]:
            if b["incomeType"] == "COMMISSION":
                e.bookings.remove(b)
                e.wallet -= float(b["income"])
    r = build_report(e, e, folder, Store())
    assert r.costs["value"] == normal.costs["value"]
    assert set(levels(r)) == set(levels(normal))


def test_missing_fills_are_reported(folder):
    e = run_sample(folder)
    coin = next(s for s, q in e.held.items() if q)
    e.fills = [t for t in e.fills if t["symbol"] != coin]
    r = build_report(e, e, folder, Store())
    assert levels(r)["Some fills are missing"] == "warn"
    assert coin in next(c.text for c in r.checks if c.title == "Some fills are missing")


# ---------- the page ----------
def test_sample_page_says_it_is_made_up(folder):
    page = folder / "r.html"
    write_page(page, demo_report_sample())
    text = page.read_text(encoding="utf-8")
    assert "MADE-UP DATA" in text and "{{" not in text and "http" not in text
    assert "ordinary luck" in text


def demo_report_sample():
    from bot.demo_sample import sample_report
    return sample_report()


def test_ordinary_range_widens_with_time():
    low, high = ordinary_range(56)
    assert -0.10 < low < -0.08 and 0.13 < high < 0.15
