import math

import pytest

from bot.backtest import simulate
from bot.config import load_filters
from bot.filters import EntryFilter, FilterSettings
from bot.indicators import KDJ, RSI, kdj, rsi
from bot.strategy import BandBounceStrategy

UB, LB = 1.10, 0.90

# Wilder's worked example as published by StockCharts (RSI 14).
STOCKCHARTS = [44.34, 44.09, 44.15, 43.61, 44.33, 44.83, 45.10, 45.42, 45.84,
               46.08, 45.89, 46.03, 45.61, 46.28, 46.28]


def test_rsi_matches_wilder_reference():
    # StockCharts prints 70.53 / 66.32 because it rounds the averages to 2
    # decimals first; the unrounded values are worked out here.
    assert rsi(STOCKCHARTS[:14]) is None  # needs 15 closes for 14 changes
    ag, al = 3.34 / 14, 1.40 / 14  # first averages: plain means of 14 changes
    assert rsi(STOCKCHARTS) == pytest.approx(100 - 100 / (1 + ag / al))
    assert rsi(STOCKCHARTS) == pytest.approx(70.53, abs=0.1)
    ag, al = ag * 13 / 14, (al * 13 + 0.28) / 14  # next close 46.00 (-0.28)
    assert rsi(STOCKCHARTS + [46.00]) == pytest.approx(100 - 100 / (1 + ag / al))
    assert rsi(STOCKCHARTS + [46.00]) == pytest.approx(66.32, abs=0.1)


def test_rsi_extremes():
    assert rsi([float(i) for i in range(20)]) == 100.0
    assert rsi([float(-i) for i in range(20)]) == 0.0
    assert rsi([1.0] * 20) == 50.0


def test_rsi_peek_does_not_change_state():
    r = RSI(14)
    for c in STOCKCHARTS:
        r.update(c)
    before = r.value
    peeked = r.peek(46.00)
    assert r.value == before
    assert r.update(46.00) == pytest.approx(peeked)


def _kdj_reference(highs, lows, closes, n, m1, m2):
    k = d = 50.0
    for i in range(n - 1, len(closes)):
        hh, ll = max(highs[i - n + 1:i + 1]), min(lows[i - n + 1:i + 1])
        rsv = 50.0 if hh == ll else (closes[i] - ll) / (hh - ll) * 100
        k = ((m1 - 1) * k + rsv) / m1
        d = ((m2 - 1) * d + k) / m2
    return k, d, 3 * k - 2 * d


def test_kdj_matches_straightforward_formula():
    closes = [10 + 2 * math.sin(i / 3) + 0.3 * math.cos(i) for i in range(60)]
    highs = [c + 0.4 + 0.1 * (i % 3) for i, c in enumerate(closes)]
    lows = [c - 0.5 - 0.1 * (i % 4) for i, c in enumerate(closes)]
    got = kdj(highs, lows, closes)
    want = _kdj_reference(highs, lows, closes, 9, 3, 3)
    assert got == pytest.approx(want)


def test_kdj_hand_worked_first_bar():
    # 3 bars, n=3: HH=12, LL=8, close 11 -> RSV 75, K = (2*50+75)/3, D = (2*50+K)/3
    k, d, j = kdj([10, 11, 12], [9, 8, 10], [9.5, 10, 11], n=3)
    assert k == pytest.approx(175 / 3)
    assert d == pytest.approx((100 + 175 / 3) / 3)
    assert j == pytest.approx(3 * k - 2 * d)
    assert kdj([10, 11], [9, 8], [9.5, 10], n=3) is None


def test_kdj_direction_and_peek():
    up = [float(i) for i in range(30)]
    k, d, _ = kdj([c + 0.5 for c in up], [c - 0.5 for c in up], up)
    assert k > d and k > 80
    x = KDJ()
    for c in up:
        x.update(c + 0.5, c - 0.5, c)
    before = x.value
    peeked = x.peek(25.0, 20.0, 20.5)  # sharp drop on the open candle
    assert x.value == before and peeked[0] < before[0]
    assert x.update(25.0, 20.0, 20.5) == pytest.approx(peeked)


def _filter(settings, closes):
    return EntryFilter.from_history(settings, [(c + 0.01, c - 0.01, c) for c in closes])


def test_filters_off_allow_everything_even_without_history():
    v = EntryFilter(FilterSettings()).check(1, 1, 1)
    assert v.allow_long and v.allow_short


def test_filters_fail_closed_without_history():
    v = EntryFilter(FilterSettings(use_rsi=True, use_kdj=True)).check(1, 1, 1)
    assert not v.allow_long and not v.allow_short


def test_rsi_filter_sides():
    s = FilterSettings(use_rsi=True)
    falling = [2 - i * 0.01 for i in range(40)]
    v = _filter(s, falling).check(falling[-1], falling[-1], falling[-1])
    assert v.allow_long and not v.allow_short and v.rsi < 45
    rising = [1 + i * 0.01 for i in range(40)]
    v = _filter(s, rising).check(rising[-1], rising[-1], rising[-1])
    assert v.allow_short and not v.allow_long and v.rsi > 55


def test_kdj_filter_needs_turn():
    s = FilterSettings(use_kdj=True)
    falling = [2 - i * 0.01 for i in range(40)]
    f = _filter(s, falling)
    still_falling = f.check(1.61, 1.59, 1.595)
    assert not still_falling.allow_long and still_falling.allow_short
    turned_up = f.check(1.70, 1.60, 1.70)
    assert turned_up.allow_long and not turned_up.allow_short


def test_both_filters_must_agree():
    s = FilterSettings(use_rsi=True, use_kdj=True)
    falling = [2 - i * 0.01 for i in range(40)]
    f = _filter(s, falling)
    # still falling: RSI says long is fine, KDJ says not yet
    assert not f.check(1.61, 1.59, 1.595).allow_long


def test_load_filters_from_env():
    s = load_filters({"RSI_FILTER": "true", "RSI_LONG_MAX": "35", "KDJ_N": "14"})
    assert s.use_rsi and not s.use_kdj
    assert s.rsi_long_max == 35 and s.kdj_n == 14 and s.rsi_period == 14
    assert not load_filters({}).enabled


def test_strategy_skip_disarms_and_frees_other_side():
    s = BandBounceStrategy()
    out = []
    for p in [1.0, 0.94, 0.995]:
        out += s.step(p, UB, LB, allow_long=False)
    assert out == [] and s.skipped_long == 1
    assert s.position == "FLAT" and s.triggerl == 0 and s.sell == 0
    # the short side can arm again now
    s.step(1.06, UB, LB)
    assert s.triggers == 1


def test_strategy_short_skip():
    s = BandBounceStrategy()
    out = []
    for p in [1.0, 1.06, 1.005]:
        out += s.step(p, UB, LB, allow_short=False)
    assert out == [] and s.skipped_short == 1 and s.buy == 0


def test_filter_never_blocks_exits():
    s = BandBounceStrategy()
    reasons = []
    for p, allow in [(0.94, True), (0.995, True), (0.89, False)]:
        reasons += [o.reason for o in s.step(p, UB, LB, allow, allow)]
    assert reasons == ["open_long", "stop_long"]


def _wave(n):
    rows = []
    for i in range(n):
        c = 1 + 0.1 * math.sin(i / 400) + 0.01 * math.sin(i / 7)
        rows.append((i * 60_000, c + 0.002, c - 0.002, c))
    return rows


def test_simulate_filters_off_is_unchanged():
    ticks = _wave(60 * 24 * 10)
    bands = [r for r in ticks if r[0] % 1_800_000 == 0]
    plain, _ = simulate(ticks, bands, 1_800_000, qty=100)
    off, _ = simulate(ticks, bands, 1_800_000, qty=100, filters=FilterSettings())
    closes_only, _ = simulate([(t, c) for t, _, _, c in ticks],
                              [(t, c) for t, _, _, c in bands], 1_800_000, qty=100)
    assert plain and plain == off == closes_only


def test_simulate_with_filters_trades_less_or_equal():
    ticks = _wave(60 * 24 * 10)
    bands = [r for r in ticks if r[0] % 1_800_000 == 0]
    plain, _ = simulate(ticks, bands, 1_800_000, qty=100)
    for f in (FilterSettings(use_rsi=True), FilterSettings(use_kdj=True),
              FilterSettings(use_rsi=True, use_kdj=True)):
        trades, strat = simulate(ticks, bands, 1_800_000, qty=100, filters=f)
        assert strat.skipped_long + strat.skipped_short > 0
        assert all(t["close_ms"] >= t["open_ms"] for t in trades)


def test_live_bot_market_uses_open_candle(monkeypatch):
    from bot.config import load_config
    from bot.run import Bot
    from bot.strategy import bollinger

    monkeypatch.setenv("BINANCE_API_KEY", "k")
    monkeypatch.setenv("BINANCE_API_SECRET", "s")
    monkeypatch.setenv("RSI_FILTER", "true")
    monkeypatch.setenv("KDJ_FILTER", "true")
    cfg = load_config()
    m = 1_800_000
    rows = [(i * m, 1 + 0.01 * math.sin(i / 5) + 0.002,
             1 + 0.01 * math.sin(i / 5) - 0.002, 1 + 0.01 * math.sin(i / 5))
            for i in range(400)]
    # Binance already lists the next band candle (opened at 400*m) when the
    # last 1m candle of candle 399 closes.
    listed = rows + [(400 * m, 1.0, 1.0, 1.0)]

    class FakeClient:
        def candles(self, symbol, interval, limit):
            assert limit >= cfg.filters.history + 1
            return listed[-limit:]

    tick_open = 399 * m + 29 * 60_000
    lb, mid, ub, v = Bot(cfg, FakeClient()).market(0.95, tick_open)
    want = bollinger([r[3] for r in rows[-20:-1]] + [0.95])
    assert (lb, mid, ub) == pytest.approx(want)
    used = listed[-(cfg.filters.history + 2):-2]  # history closed candles
    ref = EntryFilter.from_history(cfg.filters, [r[1:] for r in used]).check(
        rows[-1][1], 0.95, 0.95)
    assert (v.allow_long, v.allow_short, v.rsi) == (ref.allow_long, ref.allow_short, ref.rsi)


def test_bad_filter_settings_stop_at_startup():
    with pytest.raises(SystemExit):
        load_filters({"RSI_LONG_MAX": "60", "RSI_SHORT_MIN": "40"})
    with pytest.raises(SystemExit):
        load_filters({"RSI_PERIOD": "5000"})
    with pytest.raises(SystemExit):
        load_filters({"KDJ_N": "0"})


def test_backtest_flags_can_turn_env_filters_off(monkeypatch):
    import sys
    from bot import backtest
    monkeypatch.setenv("RSI_FILTER", "true")
    seen = []
    monkeypatch.setattr(backtest, "download", lambda *a: [])
    monkeypatch.setattr(backtest, "prepare",
                        lambda ticks, bands, ms, length, k, filters, atr: (seen.append(filters), [])[1])
    monkeypatch.setattr(sys, "argv", ["backtest", "--no-rsi"])
    backtest.main()
    assert seen and not seen[0].use_rsi
