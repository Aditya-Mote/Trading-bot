import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from bot.signals import Market

sys.path.insert(0, str(Path(__file__).parent.parent / "research"))
from stress import simulate  # noqa: E402

DATES = pd.date_range("2020-08-28", periods=20)   # results start on 1 September


def table(value):
    return pd.DataFrame(np.broadcast_to(value, (len(DATES), 2)).copy(), DATES, ["AUSDT", "BUSDT"], dtype=float)


@pytest.fixture
def world():
    close = table(100)
    extra = {"high": close.copy(), "low": close.copy(),
             "step": pd.Series(0.1, close.columns)}
    return Market(close, table(1e6), table(0)), extra


def test_flat_prices_only_cost_the_entry(world):
    market, extra = world
    out = simulate(market, table([0.5, -0.5]), extra, cost=0.001)
    assert out.equity.iloc[-1] == pytest.approx(1e6 * 0.999)
    assert out.turnover.sum() == 0


def test_short_is_closed_at_the_stop_and_waits_for_monday(world):
    market, extra = world
    extra["high"].loc["2020-09-03", "BUSDT"] = 170   # a Thursday
    out = simulate(market, table([0, -0.1]), extra, cost=0, stop=0.5, stop_slip=0)
    assert out.stopped["2020-09-03"] == 1
    assert out.ret["2020-09-03"] == pytest.approx(-0.05)
    assert (out.coins["2020-09-03":"2020-09-06"] == 0).all()
    assert out.coins["2020-09-07"] == 1


def test_orders_below_the_minimum_are_skipped(world):
    market, extra = world
    out = simulate(market, table([0.5, 0.001]), extra, 5000, min_order=np.array([20, 20]))
    assert (out.coins == 1).all()


def test_longs_pay_positive_funding(world):
    market, extra = world
    market.funding.loc["2020-09-05", "AUSDT"] = 0.01
    out = simulate(market, table([0.5, 0]), extra, cost=0)
    assert out.ret["2020-09-05"] == pytest.approx(-0.005)
