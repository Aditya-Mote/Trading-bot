import sys
from pathlib import Path

import pytest

pytest.importorskip("numba")
import numpy as np  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "research" / "reversal"))
import reversal  # noqa: E402


def run(closes, target=0.0, stop=0.0, highs=None, funding=None):
    close = np.array(closes, float)
    open_ = np.concatenate([close[:1], close[:-1]])
    high = np.maximum(open_, close) if highs is None else np.array(highs, float)
    paid = np.zeros(len(close)) if funding is None else np.array(funding, float)
    return reversal.short(open_, high, np.minimum(open_, close), close, paid,
                          np.zeros(len(close)), 0, target, stop)


def test_target_is_a_resting_order():
    net, bar, how = run([100, 100, 90], target=0.06)
    assert (bar, how) == (2, 1)
    assert net == pytest.approx(0.06 - 0.0005 - 0.0002 * 0.94)


def test_target_needs_the_price_to_go_beyond_it():
    assert run([100, 100, 94], target=0.06)[2] == 0


def test_stop_counts_when_one_bar_touches_both():
    assert run([100, 100, 90], target=0.06, stop=104, highs=[100, 100, 105])[2] == 2


def test_liquidation_loses_the_whole_margin():
    net, _, how = run([100, 100, 120, 50])
    assert how == 3
    assert net * reversal.LEVERAGE == pytest.approx(-1.0025)


def test_a_stop_beyond_liquidation_does_not_protect():
    assert run([100, 100, 120], stop=119)[2] == 3


def test_short_pays_negative_funding():
    assert run([100, 100, 100], funding=[0, 0, -0.01])[0] == pytest.approx(-0.011)


def day_of_pump(after):
    """A flat day, a doubling, then the given closes."""
    close = np.concatenate([np.full(reversal.DAY, 100.0), [200.0], after])
    open_ = np.concatenate([close[:1], close[:-1]])
    return open_, np.maximum(open_, close), np.minimum(open_, close), close


def test_red_candle_must_break_the_previous_low():
    pump, hour = reversal.DAY, reversal.HOUR
    # Rises for the rest of its hour and the next, then falls.
    after = np.concatenate([np.linspace(201, 230, 2 * hour - 1), np.linspace(229, 180, hour), [180]])
    candles = day_of_pump(after)
    red = reversal.first_red(*candles, 0, pump, hour, 0.0)
    assert red == pump + 3 * hour - 1
    assert reversal.first_red(*candles, 0, pump, hour, 0.5) == -1


def test_no_trade_after_half_the_rise_is_gone():
    pump, hour = reversal.DAY, reversal.HOUR
    candles = day_of_pump(np.full(3 * hour, 120.0))
    assert reversal.first_red(*candles, 0, pump, hour, 0.0) == -1
