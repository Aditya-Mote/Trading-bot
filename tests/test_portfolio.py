import datetime as dt
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

from bot import portfolio
from bot.binance_client import BinanceError, FuturesClient
from bot.portfolio import Order, PortfolioBot, Rules, parse_rules, plan_orders, round_quantity
from bot.signals import Market, blend

RULE = Rules(Decimal("0.1"), Decimal("0.1"), Decimal("1000"), 5.0)
DAY = portfolio.DAY_MS


def symbol_info(symbol, **changes):
    info = {"symbol": symbol, "status": "TRADING", "contractType": "PERPETUAL",
            "quoteAsset": "USDT", "underlyingType": "COIN",
            "filters": [
                {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001", "maxQty": "9000000"},
                {"filterType": "MARKET_LOT_SIZE", "stepSize": "0.001", "minQty": "0.001", "maxQty": "5000000"},
                {"filterType": "MIN_NOTIONAL", "notional": "5"}]}
    return info | changes


class FakeBinance:
    """A market with 60 coins and a demo account that fills at the mark price."""

    def __init__(self, days=500, coins=60, end="2026-12-17"):
        rng = np.random.default_rng(1)
        names = ["BTCUSDT", "ETHUSDT"] + [f"C{i}USDT" for i in range(coins - 2)]
        index = pd.date_range(end=end, periods=days, freq="D")
        steps = rng.normal(0, 0.04, (days, coins))
        self.close = pd.DataFrame(10 * np.exp(steps.cumsum(0)), index, names)
        self.volume = pd.DataFrame(rng.uniform(1, 2, (days, coins)) * np.arange(coins, 0, -1) * 1e6,
                                   index, names)
        self.funding = pd.DataFrame(rng.normal(1e-4, 1e-4, (days, coins)), index, names)
        self.now = int(index[-1].timestamp() * 1000) + DAY + 3_600_000
        self.held, self.wallet, self.orders, self.reject = {}, 1000.0, [], set()

    def server_time(self):
        return self.now

    def exchange_info(self):
        return {"symbols": [symbol_info(s) for s in self.close]
                + [symbol_info("TSLAUSDT", contractType="TRADIFI_PERPETUAL", underlyingType="EQUITY")]}

    def klines(self, symbol, interval, limit):
        rows = [[int(t.timestamp() * 1000), 0, 0, 0, str(c), 0, 0, str(v)]
                for t, c, v in zip(self.close.index, self.close[symbol], self.volume[symbol])]
        today = self.now - self.now % DAY
        return (rows + [[today, 0, 0, 0, "999", 0, 0, "1"]])[-limit:]  # unfinished candle

    def funding_history(self, symbol, start_ms, limit=1000):
        rows = self.funding[symbol]
        return [{"fundingTime": int(t.timestamp() * 1000) + 5, "fundingRate": str(r)}
                for t, r in rows.items() if t.timestamp() * 1000 >= start_ms]

    def mark_prices(self):
        return self.close.iloc[-1].to_dict()

    def positions(self):
        return {s: float(q) for s, q in self.held.items() if q}

    def account(self):
        return {"totalMarginBalance": str(self.wallet)}

    def set_leverage(self, symbol, leverage):
        pass

    def market_order(self, symbol, side, quantity, reduce_only=False):
        if symbol in self.reject:
            raise BinanceError("rejected")
        self.orders.append(symbol)
        signed = quantity if side == "BUY" else -quantity
        held = self.held.get(symbol, Decimal(0))
        if reduce_only:
            assert held * signed < 0 and abs(signed) <= abs(held)
        self.held[symbol] = held + signed


@pytest.fixture
def setup(tmp_path):
    fake = FakeBinance()
    bot = PortfolioBot(fake, fake, state_file=tmp_path / "s.json",
                       history_file=tmp_path / "h.csv", pause_s=0)
    return fake, bot


def test_targets_match_the_backtest(setup):
    fake, bot = setup
    expected = blend(Market(fake.close, fake.volume, fake.funding)).iloc[-1]
    got = pd.Series(bot.targets()).reindex(expected.index).fillna(0)
    pd.testing.assert_series_equal(got, expected, check_names=False)


def test_run_reaches_target_then_stays_put(setup):
    fake, bot = setup
    weights = bot.targets()
    bot.run_day()
    prices = fake.mark_prices()
    for symbol, quantity in fake.positions().items():
        assert quantity * prices[symbol] == pytest.approx(weights[symbol] * 1000, rel=0.01)
    assert len(fake.positions()) > 25
    placed = len(fake.orders)
    bot.run_day()
    assert len(fake.orders) == placed


def test_close_everything(setup):
    fake, bot = setup
    bot.run_day()
    bot.move_to({}, 0.0)
    assert fake.positions() == {}


def test_flip_closes_then_opens(setup):
    fake, bot = setup
    price = fake.mark_prices()["C5USDT"]
    bot.move_to({"C5USDT": 0.1}, 1000)
    bot.move_to({"C5USDT": -0.1}, 1000)
    assert fake.positions()["C5USDT"] * price == pytest.approx(-100, rel=0.01)
    assert fake.orders == ["C5USDT"] * 3


def test_one_rejected_order_does_not_stop_the_rest(setup):
    fake, bot = setup
    fake.reject = {"BTCUSDT"}
    bot.run_day()
    assert "BTCUSDT" not in fake.positions() and len(fake.positions()) > 25


def test_refuses_positions_it_did_not_open(setup):
    fake, bot = setup
    fake.held["TRXUSDT"] = Decimal(740)
    with pytest.raises(SystemExit, match="TRXUSDT"):
        bot.run_day()
    assert fake.orders == []


def test_waits_for_yesterdays_candles(setup):
    fake, bot = setup
    fake.now += DAY
    with pytest.raises(RuntimeError, match="no candles"):
        bot.run_day()


def test_capital_setting_caps_position_size(setup):
    fake, bot = setup
    bot.capital = 500
    bot.run_day()
    prices = fake.mark_prices()
    assert sum(abs(q) * prices[s] for s, q in fake.positions().items()) < 500 * 1.5


def test_only_crypto_perpetuals_are_tradable():
    info = {"symbols": [symbol_info("BTCUSDT"), symbol_info("OLDUSDT", status="SETTLING"),
                        symbol_info("TSLAUSDT", contractType="TRADIFI_PERPETUAL"),
                        symbol_info("BTCUSDC", quoteAsset="USDC")]}
    assert list(parse_rules(info)) == ["BTCUSDT"]


def test_round_quantity():
    assert round_quantity(1.29, RULE) == Decimal("1.2")
    assert round_quantity(-1.29, RULE) == Decimal("-1.2")
    assert round_quantity(0.05, RULE) == 0
    assert round_quantity(5000, RULE) == 1000


def test_small_drift_is_ignored_and_dust_targets_are_closed():
    prices, rules = {"AUSDT": 10.0}, {"AUSDT": RULE}
    assert plan_orders({"AUSDT": 0.1}, 1000, {"AUSDT": 9.0}, prices, rules) == []
    assert plan_orders({"AUSDT": 0.1}, 1000, {"AUSDT": 5.0}, prices, rules) == [
        Order("AUSDT", Decimal("5.0"), False)]
    assert plan_orders({"AUSDT": 0.001}, 1000, {"AUSDT": 5.0}, prices, rules) == [
        Order("AUSDT", Decimal("-5.0"), True)]


def test_large_quantities_are_sent_in_full(monkeypatch):
    client, sent = FuturesClient("https://example.invalid"), {}
    monkeypatch.setattr(client, "_request", lambda m, p, params=None, signed=False: sent.update(params))
    client.market_order("PEPEUSDT", "BUY", Decimal("12345678"))
    assert sent["quantity"] == "12345678"
    client.market_order("TRXUSDT", "BUY", 740.0)
    assert float(sent["quantity"]) == 740


def test_next_run_is_just_after_midnight_utc():
    now = dt.datetime(2026, 12, 24, 23, 5, tzinfo=dt.timezone.utc)
    assert portfolio.seconds_to_next_run(now) == 3600


def test_coin_that_loses_its_price_history_is_dropped():
    fake = FakeBinance(days=300)
    before = blend(Market(fake.close, fake.volume, fake.funding))
    mondays = before.index[(before.index.dayofweek == 0) & (before.index >= "2026-11-01")]
    held = before.loc[mondays[0]].drop(["BTCUSDT", "ETHUSDT"]).abs().idxmax()
    fake.close.loc[mondays[0] + pd.Timedelta(days=2), held] = np.nan
    after = blend(Market(fake.close, fake.volume, fake.funding))
    assert before.loc[mondays[0], held] != 0
    assert (after.loc[mondays[1]:mondays[1] + pd.Timedelta(days=20), held] == 0).all()
