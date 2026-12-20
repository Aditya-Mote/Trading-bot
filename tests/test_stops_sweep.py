import math
import random
import sys

import pytest

from bot import backtest
from bot.backtest import Stats, prepare, replay, simulate
from bot.config import load_stop
from bot.indicators import ATR, atr
from bot.strategy import BandBounceStrategy, bollinger

# Fixed band 0.90 .. 1.10 -> gap 0.05, lgap 0.025
UB, LB = 1.10, 0.90


def run(prices, atr_value=None, **kw):
    s = BandBounceStrategy(**kw)
    out = []
    for p in prices:
        out += [(o.reason, p) for o in s.step(p, UB, LB, atr=atr_value)]
    return s, out


def test_band_stop_mult_widens_the_original_stop():
    # original stop at 0.995 - 0.10 = 0.895; with mult 2 it is 0.795
    assert [r for r, _ in run([0.94, 0.995, 0.89])[1]] == ["open_long", "stop_long"]
    _, out = run([0.94, 0.995, 0.89], stop_mult=2)
    assert [r for r, _ in out] == ["open_long"]
    _, out = run([0.94, 0.995, 0.89, 0.79], stop_mult=2)
    assert [r for r, _ in out] == ["open_long", "stop_long"]


def test_atr_stop_is_fixed_from_entry():
    # long opens at 0.995, ATR 0.02 x 2 -> stop at 0.955
    _, out = run([0.94, 0.995, 0.96], atr_value=0.02, stop_mode="atr", stop_mult=2)
    assert [r for r, _ in out] == ["open_long"]
    _, out = run([0.94, 0.995, 0.955], atr_value=0.02, stop_mode="atr", stop_mult=2)
    assert [r for r, _ in out] == ["open_long", "stop_long"]


def test_pct_stop_on_a_short():
    # short opens at 1.005, 1% stop -> 1.01505
    _, out = run([1.06, 1.005, 1.015], stop_mode="pct", stop_mult=1)
    assert [r for r, _ in out] == ["open_short"]
    s, out = run([1.06, 1.005, 1.016], stop_mode="pct", stop_mult=1)
    assert [r for r, _ in out] == ["open_short", "stop_short"]
    assert s.position == "FLAT"


def test_atr_mode_needs_an_atr_and_bad_settings_fail():
    with pytest.raises(ValueError):
        run([0.94, 0.995], stop_mode="atr")
    with pytest.raises(ValueError):
        BandBounceStrategy(stop_mode="trailing")
    with pytest.raises(ValueError):
        BandBounceStrategy(stop_mult=0)


def test_atr_wilder():
    # constant range 2 -> ATR 2; then a gap up widens true range
    x = ATR(3)
    for _ in range(3):
        x.update(11, 9, 10)
    assert x.value == pytest.approx(2)
    x.update(16, 14, 15)  # TR = 16 - 10 = 6
    assert x.value == pytest.approx((2 * 2 + 6) / 3)
    assert atr([11, 11], [9, 9], [10, 10], 3) is None


def _walk(days, seed=1, vol=0.0012):
    random.seed(seed)
    p, ticks = 0.3, []
    for i in range(60 * 24 * days):
        p *= math.exp(random.gauss(0, vol))
        ticks.append((i * 60_000, p * (1 + abs(random.gauss(0, vol / 2))),
                      p * (1 - abs(random.gauss(0, vol / 2))), p))
    bands = []
    for b in range(0, len(ticks), 30):
        ch = ticks[b:b + 30]
        bands.append((ch[0][0], max(x[1] for x in ch), min(x[2] for x in ch), ch[-1][3]))
    return ticks, bands


def test_fast_bands_match_bollinger():
    ticks, bands = _walk(3)
    prep = prepare(ticks, bands, 1_800_000)
    t, _, _, cp, ub, lb, *_ = prep[500]
    i = t // 1_800_000
    want_lb, _, want_ub = bollinger([b[3] for b in bands[i - 19:i]] + [cp])
    assert (lb, ub) == pytest.approx((want_lb, want_ub), rel=1e-9)


def test_liquidation_loses_the_margin():
    # Long opens at 0.995, then a 1m candle wicks 10% down: at 29x that is
    # past the liquidation price, even though the close is back up.
    rows = [(i * 60_000, p, p, p) for i, p in enumerate([1.0, 0.94, 0.995])]
    rows.append((3 * 60_000, 0.996, 0.89, 0.99))
    prep = [(t, h, l, c, UB, LB, True, True, None) for t, h, l, c in rows]
    trades, s = replay(prep, notional=100, leverage=29, stop_mult=5)
    assert [t["reason"] for t in trades] == ["liquidated"]
    assert trades[0]["pnl"] == pytest.approx(-100 / 29 - 0.0005 * 100)
    assert s.position == "FLAT"
    trades, _ = replay(prep, notional=100, leverage=5, stop_mult=5)
    assert trades == []  # 5x survives an 11% wick


def test_notional_sizing_and_stats():
    ticks, bands = _walk(20)
    trades, _ = simulate(ticks, bands, 1_800_000, notional=200, leverage=10,
                         stop_mode="atr", stop_mult=2)
    assert trades
    assert all(t["qty"] * t["entry"] == pytest.approx(200) for t in trades)
    s = Stats.of(trades)
    assert s.net == pytest.approx(sum(t["pnl"] for t in trades))
    assert s.net == pytest.approx(s.gross - s.fees)
    assert 0 <= s.wins <= s.trades and s.max_dd >= 0


def test_sweep_runs_offline_and_splits_train_test(monkeypatch, tmp_path, capsys):
    ticks, bands = _walk(12)
    m = 1_800_000
    start = None

    def fake_download(client, symbol, interval, s, e):
        nonlocal start
        if interval == "1m":
            start = s
            return [(s + t, h, l, c) for t, h, l, c in ticks if s + t < e]
        assert interval == "30m"
        n = (e - s) // m
        return [(s + i * m, *bands[i % len(bands)][1:]) for i in range(n)]

    monkeypatch.setattr(backtest, "download", fake_download)
    out = tmp_path / "sweep.csv"
    monkeypatch.setattr(sys, "argv", [
        "backtest", "--sweep", "--days", "12", "--symbols", "TRXUSDT",
        "--band-intervals", "30m", "--filters", "off,rsi",
        "--stops", "band:1,atr:2", "--leverages", "29,5", "--min-trades", "1",
        "--sweep-csv", str(out)])
    backtest.main()
    text = capsys.readouterr().out
    assert "TRAIN" in text and "TEST" in text and "Original settings" in text
    lines = out.read_text().splitlines()
    assert len(lines) == 1 + 2 * 2 * 2
    assert lines[0].startswith("strategy,symbol,band,filter,stop,leverage,train_trades")


def test_stop_settings_from_env():
    assert load_stop({}) == {"strategy": "bounce", "stop_mode": "band",
                             "stop_mult": 1.0, "atr_period": 14}
    assert load_stop({"STOP_MODE": "ATR", "STOP_MULT": "2.5"})["stop_mode"] == "atr"
    assert load_stop({"STRATEGY": "breakout", "STOP_MODE": "trail"})["stop_mode"] == "trail"
    for bad in ({"STOP_MODE": "x"}, {"STOP_MULT": "0"}, {"ATR_PERIOD": "abc"},
                {"STOP_MODE": "trail"}, {"STRATEGY": "scalp"}):
        with pytest.raises(SystemExit):
            load_stop(bad)


def test_live_bot_passes_atr_to_strategy(monkeypatch):
    from bot.config import load_config
    from bot.run import Bot

    monkeypatch.setenv("BINANCE_API_KEY", "k")
    monkeypatch.setenv("BINANCE_API_SECRET", "s")
    monkeypatch.setenv("STOP_MODE", "atr")
    monkeypatch.setenv("STOP_MULT", "2")
    cfg = load_config()
    m = 1_800_000
    rows = [(i * m, 1.01, 0.99, 1.0) for i in range(300)]

    class FakeClient:
        def candles(self, symbol, interval, limit):
            assert limit >= 10 * cfg.atr_period + 1
            return rows[-limit:]

    bot = Bot(cfg, FakeClient())
    assert bot.strategy.stop_mode == "atr" and bot.strategy.stop_mult == 2
    bot.market(1.0)
    assert bot.last_atr == pytest.approx(0.02)
