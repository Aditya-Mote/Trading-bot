import datetime as dt
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest
import requests

from bot import portfolio
from bot.binance_client import BinanceError, FuturesClient, Position
from bot.portfolio import Order, PortfolioBot, Rules, parse_rules, plan_orders, round_quantity
from bot.safety import InstanceLock, State, next_rebalance
from bot.signals import MAX_ALTCOIN, Market, blend, carry, combine

RULE = Rules(Decimal("0.1"), Decimal("0.1"), Decimal("1000"), 5.0)
DAY = portfolio.DAY_MS


def symbol_info(symbol, **changes):
    info = {"symbol": symbol, "status": "TRADING", "contractType": "PERPETUAL",
            "quoteAsset": "USDT", "underlyingType": "COIN",
            "filters": [
                {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001", "maxQty": "9000000"},
                {"filterType": "MARKET_LOT_SIZE", "stepSize": "0.001", "minQty": "0.001", "maxQty": "5000000"},
                {"filterType": "PRICE_FILTER", "tickSize": "0.001"},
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
        self.entry, self.stops, self.moved, self.no_stops = {}, {}, {}, False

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
        return self.close.iloc[-1].to_dict() | self.moved

    def positions(self):
        return {s: Position(float(q), self.entry[s], self.mark_prices()[s])
                for s, q in self.held.items() if q}

    def sync_time(self):
        pass

    def stop_orders(self):
        return [{"symbol": s, "algoId": i, "clientAlgoId": c, "triggerPrice": p}
                for i, (s, c, p) in self.stops.items()]

    def place_close_stop(self, symbol, side, trigger, client_id):
        if self.no_stops:
            raise BinanceError("not supported")
        assert side == "BUY" and symbol not in [s for s, *_ in self.stops.values()]
        self.stops[max(self.stops, default=0) + 1] = (symbol, client_id, trigger)

    def cancel_stop(self, algo_id):
        del self.stops[algo_id]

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
        self.entry[symbol] = self.mark_prices()[symbol]
        if reduce_only:
            assert held * signed < 0 and abs(signed) <= abs(held)
        self.held[symbol] = held + signed


@pytest.fixture
def setup(tmp_path, monkeypatch):
    fake = FakeBinance()
    monkeypatch.setattr(portfolio, "utc_now", lambda: dt.datetime.fromtimestamp(
        fake.now / 1000, dt.timezone.utc))
    bot = PortfolioBot(fake, fake, folder=tmp_path, pause_s=0)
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
    for symbol, p in fake.positions().items():
        assert p.quantity * prices[symbol] == pytest.approx(weights[symbol] * 1000, rel=0.01)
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
    assert fake.positions()["C5USDT"].quantity * price == pytest.approx(-100, rel=0.01)
    assert fake.orders == ["C5USDT"] * 3


def test_one_rejected_order_does_not_stop_the_rest(setup):
    fake, bot = setup
    fake.reject = {"BTCUSDT"}
    bot.run_day()
    assert "BTCUSDT" not in fake.positions() and len(fake.positions()) > 25


def test_refuses_positions_it_did_not_open(setup):
    fake, bot = setup
    fake.held["C3USDT"], fake.entry["C3USDT"] = Decimal(740), 1.0
    with pytest.raises(SystemExit, match="C3USDT"):
        bot.refuse_foreign_positions()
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
    assert sum(abs(p.quantity) * prices[s] for s, p in fake.positions().items()) < 500 * 1.5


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


# ---------- safety ----------
def shorts(fake):
    return {s for s, p in fake.positions().items() if p.quantity < 0}


def test_leaves_a_position_it_did_not_open_alone(setup):
    fake, bot = setup
    fake.held["C3USDT"], fake.entry["C3USDT"] = Decimal(740), 1.0
    bot.run_day()
    bot.close_all()
    assert list(fake.positions()) == ["C3USDT"] and fake.held["C3USDT"] == 740


def test_every_short_gets_one_stop_and_no_long_does(setup):
    fake, bot = setup
    bot.run_day()
    assert {s for s, *_ in fake.stops.values()} == shorts(fake) != set()
    for symbol, _, trigger in fake.stops.values():
        assert float(trigger) == pytest.approx(1.5 * fake.entry[symbol], abs=0.001)
    before = dict(fake.stops)
    bot.place_stops(fake.positions())
    assert fake.stops == before
    bot.close_all()
    assert fake.stops == {}


def test_other_stops_on_the_account_are_kept(setup):
    fake, bot = setup
    fake.stops[99] = ("ABCUSDT", "made-by-hand", "5")
    bot.run_day()
    bot.close_all()
    assert list(fake.stops) == [99]


def test_pumped_short_is_closed_and_sits_out_until_rebalance(setup):
    fake, bot = setup
    fake.no_stops = True          # the bot must cope without Binance's stops
    bot.run_day()
    coin = sorted(shorts(fake) - {"BTCUSDT", "ETHUSDT"})[0]
    fake.moved[coin] = fake.entry[coin] * 1.6
    bot.watch()
    assert coin not in fake.positions()
    bot.run_day()
    assert coin not in fake.positions()
    until = pd.Timestamp(bot.state.blocked[coin])
    assert until.dayofweek == 0 and until >= pd.Timestamp("2026-12-18")


def test_block_ends_with_the_weekly_rebalance(setup):
    fake, bot = setup
    coin = next(iter(bot.targets()))
    last_day = f"{fake.close.index[-1]:%Y-%m-%d}"
    bot.state.blocked[coin] = last_day
    assert coin in bot.targets()
    bot.state.blocked[coin] = "2026-12-21"
    assert coin not in bot.targets()


def test_stop_that_fired_while_the_bot_was_off_is_noticed(setup, tmp_path):
    fake, bot = setup
    bot.run_day()
    coin = sorted(shorts(fake))[0]
    fake.held[coin] = Decimal(0)
    restarted = PortfolioBot(fake, fake, folder=tmp_path, pause_s=0)
    restarted.refuse_foreign_positions()
    restarted.run_day()
    assert coin not in fake.positions() and coin in restarted.state.blocked


def test_daily_loss_limit_closes_and_resumes_next_day(setup):
    fake, bot = setup
    due = bot.step(portfolio.utc_now())
    fake.wallet = 915.0
    bot.step(due)
    assert fake.positions()           # one bad reading is not enough
    bot.step(due)
    assert fake.positions() == {} and fake.stops == {}
    bot.run_day()
    assert fake.positions() == {}     # also after a restart on the same day
    fake.now += DAY
    fake.close.loc[fake.close.index[-1] + pd.Timedelta(days=1)] = fake.close.iloc[-1]
    fake.volume.loc[fake.volume.index[-1] + pd.Timedelta(days=1)] = fake.volume.iloc[-1]
    bot.step(due)
    assert fake.positions()


def test_large_drop_halts_until_resumed(setup):
    fake, bot = setup
    due = bot.step(portfolio.utc_now())
    fake.now += DAY
    bot.state.day, bot.state.day_equity = "2026-12-19", 710.0
    fake.wallet = 690.0
    bot.step(due + dt.timedelta(days=9))
    with pytest.raises(SystemExit, match="Stopped"):
        bot.step(due + dt.timedelta(days=9))
    assert fake.positions() == {} and bot.halted()
    bot.resume()
    bot.check_losses(690.0)
    bot.check_losses(690.0)
    assert not bot.halted()


def test_emergency_stop_during_trading_opens_nothing_more(setup):
    fake, bot = setup
    real_order = fake.market_order

    def order_then_halt(*args):
        real_order(*args)
        if len(fake.orders) == 5:
            bot.halt("test")

    fake.market_order = order_then_halt
    bot.run_day()
    assert len(fake.positions()) == 5
    with pytest.raises(SystemExit):
        bot.step(portfolio.utc_now())
    assert fake.positions() == {} and fake.stops == {}


def test_errors_do_not_end_the_bot_and_the_day_is_retried(setup, monkeypatch):
    fake, bot = setup
    working = fake.account
    fake.account = lambda: (_ for _ in ()).throw(requests.ConnectionError("offline"))
    due = bot.step(portfolio.utc_now())
    assert (due - portfolio.utc_now()).total_seconds() == portfolio.RETRY_S
    assert fake.positions() == {}
    fake.account = working
    fake.now += portfolio.RETRY_S * 1000
    bot.step(due)
    assert fake.positions()


def test_crash_in_the_middle_of_trading_is_repaired_on_restart(setup, tmp_path):
    fake, bot = setup
    real_order = fake.market_order

    def crash(*args):
        real_order(*args)
        if len(fake.orders) == 7:
            raise MemoryError

    fake.market_order = crash
    with pytest.raises(MemoryError):
        bot.run_day()
    fake.market_order = real_order
    restarted = PortfolioBot(fake, fake, folder=tmp_path, pause_s=0)
    restarted.refuse_foreign_positions()
    restarted.run_day()
    assert restarted.plan(restarted.targets(), 1000) == []


def test_state_file_from_the_first_version_still_loads(tmp_path):
    (tmp_path / "s.json").write_text('{"symbols": ["BTCUSDT"]}')
    assert State.load(tmp_path / "s.json").symbols == ["BTCUSDT"]


def test_only_one_copy_can_run(tmp_path):
    first = InstanceLock(tmp_path / "lock")
    with pytest.raises(SystemExit, match="already running"):
        InstanceLock(tmp_path / "lock")
    first.file.close()
    InstanceLock(tmp_path / "lock")


def test_next_rebalance():
    assert next_rebalance(dt.date(2026, 12, 21), 0) == "2026-12-21"
    assert next_rebalance(dt.date(2026, 12, 22), 0) == "2026-12-28"


def test_reads_are_retried_and_orders_are_not(monkeypatch):
    client, calls = FuturesClient("https://example.invalid"), []
    monkeypatch.setattr("bot.binance_client.time.sleep", lambda s: None)

    def fail(method, url, timeout):
        calls.append(method)
        raise requests.ConnectionError

    monkeypatch.setattr(client.session, "request", fail)
    for method, expected in (("GET", 4), ("POST", 1)):
        calls.clear()
        with pytest.raises(requests.ConnectionError):
            client._request(method, "/x")
        assert len(calls) == expected


def test_check_places_nothing(setup):
    fake, bot = setup
    bot.show_plan()
    assert fake.orders == [] and fake.stops == {} and not bot.state_file.exists()


def test_loss_limit_hit_during_the_daily_run_opens_nothing(setup):
    fake, bot = setup
    bot.check_losses(1000.0)
    bot.check_losses(900.0)     # first bad check
    fake.wallet = 900.0
    bot.run_day()               # second one, inside the run
    assert bot.paused() and not fake.orders


@pytest.mark.parametrize("quantity, sent", [
    (740.0, "740"), (0.015, "0.015"), (Decimal("1234567.80"), "1234567.8"), (700, "700")])
def test_order_quantity_has_no_trailing_zeros(monkeypatch, quantity, sent):
    client = FuturesClient("https://example.invalid", "k", "s")
    seen = {}
    monkeypatch.setattr(client, "_request", lambda m, p, params, signed: seen.update(params))
    client.market_order("TRXUSDT", "BUY", quantity)
    assert seen["quantity"] == sent


def test_a_rejected_close_does_not_leave_other_shorts_unchecked(setup):
    fake, bot = setup
    fake.no_stops = True
    bot.run_day()
    first, second = sorted(shorts(fake) - {"BTCUSDT", "ETHUSDT"})[:2]
    for coin in (first, second):
        fake.moved[coin] = fake.entry[coin] * 1.6
    fake.reject = {first}
    bot.watch()
    assert first in fake.positions() and second not in fake.positions()
    assert first in bot.state.shorts and first not in bot.state.blocked
    fake.reject = set()
    bot.watch()
    assert first not in fake.positions()


def test_a_coin_with_a_frozen_price_gets_no_weight():
    fake = FakeBinance(days=300)
    fake.close.iloc[-60:, 5] = 3.0
    fake.funding.iloc[:, 5] = 0.01      # would be the first pick for a short
    weights = carry(Market(fake.close, fake.volume, fake.funding)).iloc[-1]
    assert weights.iloc[5] == 0
    assert weights.sum() == pytest.approx(0, abs=1e-9)      # both sides still filled
    assert weights.abs().sum() > 0.8


def test_cap_applies_to_altcoins_only():
    table = pd.DataFrame({"BTCUSDT": [0.3], "AUSDT": [-0.08], "BUSDT": [0.04]})
    capped = combine({"one": table, "two": table}).iloc[0]
    assert capped.to_dict() == {"BTCUSDT": 0.6, "AUSDT": -MAX_ALTCOIN, "BUSDT": MAX_ALTCOIN}
