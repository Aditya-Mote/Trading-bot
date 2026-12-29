import sys
from pathlib import Path

import pytest

pytest.importorskip("numba")
import numpy as np  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "research" / "pumps"))
import common  # noqa: E402


def run(prices, side, slip=0.0, funding=None, highs=None, **exits):
    close = np.array(prices, float)
    open_ = np.concatenate([close[:1], close[:-1]])
    high = np.maximum(open_, close) if highs is None else np.array(highs, float)
    options = dict(stop=0.0, trail=0.0, target=0.0, hold=100) | exits
    paid = np.zeros(len(close)) if funding is None else np.array(funding, float)
    return common.trade(open_, high, np.minimum(open_, close), close, paid,
                        np.full(len(close), slip), 0, side, options["stop"],
                        options["trail"], options["target"], options["hold"])


def test_short_earns_the_fall_less_fees():
    net, exit_bar, _, _ = run([100, 95, 90], common.SHORT)
    assert net == pytest.approx(0.10 - 0.0005 * 1.9)
    assert exit_bar == 2


def test_stop_fills_at_the_stop_price_and_pays_double_slippage():
    net, exit_bar, _, _ = run([100, 100, 160, 50], common.SHORT, slip=0.01, stop=0.5)
    fill = 99 * 1.5 * 1.02
    assert exit_bar == 2
    assert net == pytest.approx(1 - fill / 99 - 0.0005 * (1 + fill / 99))


def test_trailing_stop_follows_a_long():
    net, exit_bar, _, _ = run([100, 100, 200, 150, 300], common.LONG, trail=0.1)
    assert exit_bar == 3
    assert net == pytest.approx(0.8 - 0.0005 * 2.8)


def test_short_pays_negative_funding():
    net, _, _, funding = run([100, 100, 100], common.SHORT, funding=[0, 0, -0.01])
    assert funding == pytest.approx(-0.01)
    assert net == pytest.approx(-0.011)


def save(tmp_path, monkeypatch, second_price, pause):
    days = 20 * common.DAY
    time = np.concatenate([np.arange(days), np.arange(days) + days + pause])
    bars = np.ones((2 * days, 7), np.float32)
    bars[days:, :4] = second_price
    np.savez(tmp_path / "XUSDT.npz", time=time, bars=bars,
             funding_time=np.zeros(0, int), funding=np.zeros(0))
    monkeypatch.setattr(common, "DATA", tmp_path)


def test_reused_symbol_becomes_two_coins(tmp_path, monkeypatch):
    save(tmp_path, monkeypatch, second_price=1500, pause=5 * common.HOUR)
    first, second = common.coins("XUSDT")
    assert first.close.max() == 1 and second.close.min() == 1500


def test_short_pause_without_a_jump_stays_one_coin(tmp_path, monkeypatch):
    save(tmp_path, monkeypatch, second_price=1, pause=5 * common.HOUR)
    assert len(list(common.coins("XUSDT"))) == 1


def test_until_hides_later_candles(tmp_path, monkeypatch):
    save(tmp_path, monkeypatch, second_price=1, pause=0)
    coin, = common.coins("XUSDT", end=16 * common.DAY)
    assert coin.size == 16 * common.DAY
