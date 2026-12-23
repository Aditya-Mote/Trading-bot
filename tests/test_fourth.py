"""Rules tested in research/fourth, checked on made-up prices."""
import pathlib
import sys

import numpy as np
import pandas as pd
import pytest

ROOT = pathlib.Path(__file__).parent.parent
sys.path[:0] = [str(ROOT / "research" / "fourth"), str(ROOT / "research"), str(ROOT)]

import test_ideas as fourth  # noqa: E402
from bot.signals import Market  # noqa: E402

DAYS, COINS = 460, 70


def make(days=DAYS):
    rng = np.random.default_rng(1)
    dates = pd.date_range("2022-01-03", periods=DAYS)
    names = ["BTCUSDT", "ETHUSDT"] + [f"C{i}USDT" for i in range(COINS - 2)]
    table = lambda values: pd.DataFrame(values, dates, names).iloc[:days]  # noqa: E731
    close = table(100 * np.exp(np.cumsum(rng.normal(0, 0.04, (DAYS, COINS)), axis=0)))
    volume = table(rng.uniform(1e6, 1e7, (DAYS, COINS)))
    funding = table(rng.normal(0, 0.002, (DAYS, COINS)))
    d = fourth.Data.__new__(fourth.Data)
    d.market, d.volume, d.symbols = Market(close, volume, funding), volume, names
    start = np.arange(COINS) * 5
    d.age = pd.DataFrame(np.arange(DAYS)[:, None] - start[None, :] + 200, dates, names).iloc[:days]
    mondays = dates[dates.dayofweek == 0]
    rows = pd.DataFrame(rng.uniform(0.5, 3, (len(mondays) * COINS, 3)), columns=["oi", "top", "crowd"])
    rows["day"], rows["symbol"] = np.repeat(mondays, COINS), names * len(mondays)
    d.positions = rows[rows["day"] < dates[0] + pd.Timedelta(days=days)]
    return d


@pytest.fixture(scope="module")
def full():
    return make()


@pytest.mark.parametrize("number", fourth.IDEAS)
def test_rules_never_use_later_days(full, number):
    rule = fourth.IDEAS[number][1]
    short = rule(make(DAYS - 60))
    pd.testing.assert_frame_equal(short, rule(full).loc[short.index], check_freq=False)
    assert short.abs().to_numpy().sum() > 0


@pytest.mark.parametrize("number", [1, 2, 3, 4, 5, 6, 10, 11, 12])
def test_hedged_rules_are_balanced(full, number):
    weights = fourth.IDEAS[number][1](full)
    assert weights.sum(axis=1).abs().max() < 1e-9
    assert weights.abs().sum(axis=1).max() < 1.0001 or number == 11


def test_new_listing_rule_shorts_only_young_coins(full):
    weights = fourth.new_listings(full)
    monday = weights.index.dayofweek == 0
    age = full.age[monday][weights[monday] < 0].stack()
    assert age.min() >= 30 and age.max() <= 180


def test_weekend_rule_holds_one_day_against_the_move(full):
    weights = fourth.weekend(full)
    assert (weights[weights.index.dayofweek != 6] == 0).all().all()
    move = full.market.close / full.market.close.shift(2) - 1
    assert (np.sign(weights) * np.sign(move)).max().max() <= 0
