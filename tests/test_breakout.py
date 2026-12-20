import sys

import pytest

from bot import backtest
from bot.breakout import BreakoutStrategy, make_strategy
from bot.strategy import BandBounceStrategy

# Fixed band 0.90 .. 1.10, middle 1.00
UB, LB = 1.10, 0.90


def run(prices, atr=None, **kw):
    s = BreakoutStrategy(**kw)
    out = []
    for p in prices:
        out += [(o.reason, p) for o in s.step(p, UB, LB, atr=atr)]
    return s, out


def test_long_breakout_exits_at_middle_band():
    s, out = run([1.0, 1.11, 1.15, 1.05, 0.99], stop_mode="band")
    assert out == [("open_long", 1.11), ("close_long", 0.99)]
    assert s.position == "FLAT"


def test_short_breakout_and_fixed_atr_stop():
    # short at 0.89, ATR 0.02 x 2 -> stop at 0.93
    _, out = run([1.0, 0.89, 0.92], atr=0.02, stop_mode="atr", stop_mult=2)
    assert [r for r, _ in out] == ["open_short"]
    _, out = run([1.0, 0.89, 0.93], atr=0.02, stop_mode="atr", stop_mult=2)
    assert [r for r, _ in out] == ["open_short", "stop_short"]


def test_trailing_stop_follows_the_best_close():
    # long at 1.11, ATR 0.02 x 2 = 0.04 trail; best 1.30 -> stop 1.26
    s, out = run([1.11, 1.20, 1.30, 1.27], atr=0.02, stop_mode="trail", stop_mult=2)
    assert [r for r, _ in out] == ["open_long"]
    assert s.stop_price == pytest.approx(1.26)
    s.step(1.26, UB, LB, atr=0.02)
    assert s.position == "FLAT"


def test_no_reentry_until_price_returns_inside_band():
    s, out = run([1.11, 1.17, 1.12], atr=0.01, stop_mode="trail", stop_mult=1)
    # trail 0.01: best 1.17 -> stop 1.16, so 1.12 stops it out while still above the band
    assert [r for r, _ in out] == ["open_long", "stop_long"]
    s.step(1.15, UB, LB, atr=0.01)
    assert s.position == "FLAT"  # still above the band: not re-armed
    s.step(1.05, UB, LB, atr=0.01)
    assert s.step(1.12, UB, LB, atr=0.01)[0].reason == "open_long"


def test_filter_blocks_breakout_entry():
    s = BreakoutStrategy(stop_mode="band")
    assert s.step(1.12, UB, LB, allow_long=False) == []
    assert s.skipped_long == 1 and s.position == "FLAT"


def test_factory_and_bad_settings():
    assert isinstance(make_strategy("bounce"), BandBounceStrategy)
    assert isinstance(make_strategy("breakout", "trail", 2), BreakoutStrategy)
    with pytest.raises(ValueError):
        make_strategy("bounce", "trail", 2)  # bounce has no trailing stop
    with pytest.raises(ValueError):
        make_strategy("scalp")
    with pytest.raises(ValueError):
        BreakoutStrategy(stop_mode="trail").step(1.2, UB, LB)  # needs atr


def test_replay_breakout_on_a_trend_makes_money():
    # Steady uptrend in steps: breakouts should catch it.
    ticks, p = [], 1.0
    for i in range(60 * 24 * 10):
        p *= 1.00005 if (i // 600) % 3 else 0.99998
        ticks.append((i * 60_000, p, p, p))
    bands = [ticks[i] for i in range(0, len(ticks), 30)]
    prep = backtest.prepare(ticks, bands, 1_800_000)
    trades, _ = backtest.replay(prep, notional=100, fee=0, strategy="breakout",
                                stop_mode="trail", stop_mult=3)
    assert trades and sum(t["pnl"] for t in trades) > 0


def test_sweep_with_both_strategies_skips_bounce_trail(monkeypatch, tmp_path, capsys):
    import math
    m = 1_800_000

    def fake_download(client, symbol, interval, s, e):
        step = 60_000 if interval == "1m" else m
        return [(t, 1 + 0.05 * math.sin(t / 3e7) + 0.001,
                 1 + 0.05 * math.sin(t / 3e7) - 0.001, 1 + 0.05 * math.sin(t / 3e7))
                for t in range(s - s % step, e, step)]

    monkeypatch.setattr(backtest, "download", fake_download)
    out = tmp_path / "s.csv"
    monkeypatch.setattr(sys, "argv", [
        "backtest", "--sweep", "--days", "6", "--symbols", "TRXUSDT",
        "--band-intervals", "30m", "--filters", "off", "--strategies",
        "bounce,breakout", "--stops", "band:1,trail:2", "--leverages", "5",
        "--min-trades", "1", "--sweep-csv", str(out)])
    backtest.main()
    lines = out.read_text().splitlines()[1:]
    combos = {tuple(l.split(",")[:5:4]) for l in lines}
    assert combos == {("bounce", "band:1"), ("breakout", "band:1"), ("breakout", "trail:2")}
    assert "250.00 USDT per trade" in capsys.readouterr().out


def test_download_reuses_older_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(backtest, "DATA_DIR", tmp_path)
    monkeypatch.setattr(backtest.time, "sleep", lambda s: None)
    m = 60_000
    calls = []

    class Client:
        def klines(self, symbol, interval, limit, start, end):
            calls.append((start, end))
            return [[t, 0, 1.1, 0.9, 1.0] for t in range(start, min(end + 1, start + limit * m), m)]

    first = backtest.download(Client(), "TRXUSDT", "1m", 0, 100 * m)
    assert len(first) == 100
    calls.clear()
    again = backtest.download(Client(), "TRXUSDT", "1m", 10 * m, 130 * m)
    assert calls == [(100 * m, 130 * m - 1)]  # only the new candles
    assert [r[0] for r in again] == list(range(10 * m, 130 * m, m))
