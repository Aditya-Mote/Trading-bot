"""Rehearses `python -m bot.portfolio` from start to finish against a simulated Binance.

Each test runs the real command, with its real HTTP requests, on a simulated clock."""

import sys
from decimal import Decimal

import pytest

from bot import portfolio
from bot.safety import InstanceLock, State
from simulated_binance import KEY, SECRET, SimulatedBinance


class Ended(BaseException):
    """The rehearsal has reached the time it was asked to run until."""


class Rehearsal:
    def __init__(self, sim, folder):
        self.sim, self.folder, self.locks = sim, folder, []

    def lock(self, path):
        self.locks.append(InstanceLock(path))
        return self.locks[-1]

    def run(self, *args, until=None):
        """Run the command. Returns what ended it: None, or the exception's name and text."""
        sim, sleep = self.sim, self.sim.clock.sleep
        sim.dead = False

        def sleep_until(seconds):
            sleep(seconds)
            if until and sim.clock.now >= end:
                raise Ended

        if until:
            clock = type(sim.clock)(until)
            end = clock.now
            sim.clock.sleep = sleep_until
        sys.argv = ["portfolio", *args]
        try:
            portfolio.main()
            ending = None
        except Ended:
            ending = None
        except BaseException as e:
            ending = f"{type(e).__name__}: {e}"
        sim.clock.sleep = sleep
        while self.locks:       # the end of a process would do this
            self.locks.pop().file.close()
        return ending

    @property
    def state(self):
        return State.load(self.folder / "portfolio_state.json")

    def halted(self):
        return (self.folder / "portfolio_halt.txt").exists()

    def rows(self):
        return (self.folder / "portfolio_history.csv").read_text().splitlines()[1:]


@pytest.fixture
def demo(tmp_path, monkeypatch):
    monkeypatch.setenv("BINANCE_API_KEY", KEY)
    monkeypatch.setenv("BINANCE_API_SECRET", SECRET)
    monkeypatch.setenv("BINANCE_LIVE", "false")
    monkeypatch.setenv("PORTFOLIO_CAPITAL", "")
    monkeypatch.setattr(portfolio, "ROOT", tmp_path)
    monkeypatch.setattr(portfolio, "LOCK_FILE", tmp_path / "portfolio.lock")
    monkeypatch.setattr(sys, "argv", ["portfolio"])
    sim = SimulatedBinance()
    sim.install(monkeypatch)
    rehearsal = Rehearsal(sim, tmp_path)
    monkeypatch.setattr(portfolio, "InstanceLock", rehearsal.lock)
    return sim, rehearsal


def shorts(sim):
    return {s for s, q in sim.positions().items() if q < 0}


def altcoin_shorts(sim):
    return sorted(shorts(sim) - {"BTCUSDT", "ETHUSDT"})


def assert_protected(sim):
    """Exactly one stop per short, 50% above its entry, and none on anything else."""
    stops = sorted(a["symbol"] for a in sim.algos.values())
    assert stops == sorted(shorts(sim))
    for a in sim.algos.values():
        assert float(a["triggerPrice"]) == pytest.approx(
            1.5 * float(sim.entry[a["symbol"]]), rel=1e-3)


# ---------- a normal first week ----------
def test_check_places_nothing(demo):
    sim, bot = demo
    assert bot.run("--check") is None
    assert not sim.requests("POST") and not sim.requests("DELETE") and not sim.problems()


def test_first_run(demo):
    sim, bot = demo
    assert bot.run(until="2026-12-29 15:00") is None
    assert len(sim.positions()) > 25 and altcoin_shorts(sim)
    assert_protected(sim)
    assert sim.problems() == [] and not [r for r in sim.log if r[4] >= 400]
    assert len(sim.orders) == len(sim.positions())      # one order per position
    assert set(sim.leverage.values()) == {5}
    assert len(bot.rows()) == 1


def test_a_week_with_a_restart_and_two_missed_days(demo):
    sim, bot = demo
    assert bot.run(until="2026-12-31 12:00") is None
    assert len(bot.rows()) == 3
    sim.clock.set("2027-01-02 09:00")       # computer was off
    assert bot.run(until="2027-01-06 01:00") is None    # past Tuesday's rebalance
    assert len(bot.rows()) == 3 + 5
    assert_protected(sim)
    assert not sim.problems() and not bot.state.blocked


def test_checking_twice_and_starting_stays_within_the_request_limits(demo):
    sim, bot = demo
    bot.run("--check")
    bot.run("--check")
    bot.run(until="2026-12-29 14:30")
    assert not [r for r in sim.log if r[4] in (418, 429)]


# ---------- orders that go wrong ----------
@pytest.mark.parametrize("kind, details", [
    ("lost", {}), ("late", {"delay": 2}), ("late", {"delay": 4}),
    ("slow", {"delay": 3}),
    ((503, -1000, "Unknown error, please check your request or try again later."), {}),
    ((503, -1008, "Request throttled by system-level protection."), {}),
    ((429, -1003, "Too many requests"), {"headers": {"Retry-After": "7"}})])
def test_orders_without_a_clear_reply_are_neither_doubled_nor_dropped(demo, kind, details):
    sim, bot = demo
    bot.run("--check")
    sim.fail(kind, "POST /fapi/v1/order?", times=3, skip=4, **details)
    bot.run(until="2026-12-29 15:00")
    assert len(sim.orders) == len(sim.positions()) > 25
    assert_protected(sim)


def test_orders_carried_out_after_a_delay_are_not_doubled(demo):
    sim, bot = demo
    sim.fail("slow", "POST /fapi/v1/order?", times=1000, delay=4)
    bot.run(until="2026-12-29 14:20")
    for symbol in sim.positions():
        assert len([o for o in sim.orders if o["symbol"] == symbol]) == 1


def test_partial_fills_are_completed(demo, caplog):
    sim, bot = demo
    sim.fail("partial", "POST /fapi/v1/order?", times=6, share=0.4)
    bot.run(until="2026-12-29 15:00")
    assert len(sim.positions()) < len(sim.orders) <= len(sim.positions()) + 6
    assert_protected(sim)
    caplog.set_level("INFO")
    bot.run("--check")
    assert "0 orders planned" in caplog.text


def test_one_coin_that_is_always_refused_does_not_hold_up_the_rest(demo):
    sim, bot = demo
    sim.fail((400, -4131, "The counterparty's best price does not meet the PERCENT_PRICE filter"),
             "POST /fapi/v1/order?symbol=BTCUSDT", times=10**6)
    bot.run(until="2026-12-29 18:00")
    assert "BTCUSDT" not in sim.positions() and len(sim.positions()) > 25
    assert len(bot.rows()) == 1     # no endless retrying
    assert_protected(sim)


def test_binance_overloaded_during_the_daily_run_is_retried_the_same_day(demo):
    sim, bot = demo
    sim.fail((503, -1008, "Request throttled by system-level protection."),
             "POST /fapi/v1/order?", times=400)
    bot.run(until="2026-12-29 18:00")
    assert len(sim.positions()) > 25
    assert_protected(sim)


# ---------- internet, clock and crashes ----------
def test_internet_lost_in_the_middle_of_the_first_run(demo):
    sim, bot = demo
    sim.fail("offline", "", times=60, skip=180)
    assert bot.run(until="2026-12-29 15:30") is None
    assert len(sim.orders) == len(sim.positions()) > 25
    assert_protected(sim)


def test_no_internet_at_startup(demo):
    sim, bot = demo
    sim.fail("offline", "", times=30)
    assert bot.run(until="2026-12-29 15:30") is None
    assert len(sim.positions()) > 25


def test_clock_jump_while_running_does_not_stop_the_position_checks(demo):
    sim, bot = demo
    bot.run(until="2026-12-29 14:30")
    real = sim._get_fapi_v3_account

    def jump(p):        # the computer wakes from sleep with a wrong clock
        if sim.clock.now > start + 600:
            sim.clock.error = -40.0
        return real(p)

    start = sim.clock.now
    sim._get_fapi_v3_account = jump
    bot.run(until="2026-12-29 15:30")
    checks = [r for r in sim.requests("/fapi/v3/account") if r[0] > start + 660 and r[4] == 200]
    assert len(checks) > 40


@pytest.mark.parametrize("at", [1, 9, 30])
def test_crash_during_the_first_run(demo, at):
    sim, bot = demo
    sim.fail("crash", "POST /fapi/v1/order?", skip=at)
    assert "SimulatedCrash" in bot.run(until="2026-12-29 15:00")
    assert len(sim.positions()) == at + 1
    assert bot.run(until="2026-12-29 15:00") is None
    assert len(sim.orders) == len(sim.positions()) > 25
    assert_protected(sim)


@pytest.mark.parametrize("fault", ["crash", "offline"])
def test_interrupted_rebalance_does_not_block_the_shorts_it_closed(demo, fault):
    sim, bot = demo
    bot.run(until="2026-12-31 12:00")
    before = set(altcoin_shorts(sim))
    done = len(sim.orders)
    # Tuesday 5 January is a rebalance day: fail part-way through its closing orders.
    sim.clock.set("2027-01-05 09:00")
    sim.fail(fault, "" if fault == "offline" else "POST /fapi/v1/order?",
             times=60 if fault == "offline" else 1, skip=175 if fault == "offline" else 14)
    bot.run(until="2027-01-05 12:00")
    sim.dead = False
    if fault == "crash":
        assert 0 < len(sim.orders) - done
    bot.run(until="2027-01-05 13:00")
    assert before - set(altcoin_shorts(sim))    # some shorts were closed by the plan
    assert bot.state.blocked == {}
    assert_protected(sim)


# ---------- stops ----------
@pytest.mark.parametrize("expire", [False, True])
def test_stop_fires_and_the_coin_sits_out(demo, expire):
    sim, bot = demo
    sim.stops_expire_with_position = expire
    bot.run(until="2026-12-29 15:00")
    coin = altcoin_shorts(sim)[0]
    sim.move(coin, 1.6)
    assert coin not in sim.positions()          # Binance closed it, not the bot
    bot.run(until="2027-01-04 23:00")
    assert coin not in sim.positions() and coin in bot.state.blocked
    assert_protected(sim)


def test_stop_that_fires_while_the_plan_is_being_made_is_respected(demo):
    sim, bot = demo
    bot.run(until="2026-12-29 15:00")
    coin = altcoin_shorts(sim)[0]
    real, seen = sim._get_fapi_v1_fundingRate, []

    def pump(p):
        if not seen:
            seen.append(1)
            sim.move(coin, 1.6)
        return real(p)

    sim._get_fapi_v1_fundingRate = pump
    bot.run(until="2026-12-29 15:30")
    assert seen and coin not in sim.positions() and coin in bot.state.blocked


def test_bot_closes_the_short_itself_when_binance_refuses_stops(demo):
    sim, bot = demo
    sim.fail((400, -4120, "refused"), "POST /fapi/v1/algoOrder", times=10**6)
    bot.run(until="2026-12-29 15:00")
    coin = altcoin_shorts(sim)[0]
    sim.move(coin, 1.6)
    assert coin in sim.positions()
    bot.run(until="2026-12-29 15:10")
    assert coin not in sim.positions() and coin in bot.state.blocked


def test_failed_stops_are_retried_within_minutes(demo):
    sim, bot = demo
    sim.fail((503, -1000, "Service Unavailable."), "POST /fapi/v1/algoOrder", times=8)
    bot.run(until="2026-12-29 14:20")
    assert_protected(sim)


def test_lost_reply_to_a_stop_leaves_one_stop(demo):
    sim, bot = demo
    sim.fail("lost", "POST /fapi/v1/algoOrder", times=3)
    sim.fail("lost", "DELETE /fapi/v1/algoOrder", times=3)
    bot.run(until="2026-12-31 16:00")
    assert_protected(sim)


# ---------- loss limits, --close and --resume ----------
def test_daily_loss_limit(demo):
    sim, bot = demo
    bot.run(until="2026-12-29 15:00")
    sim.wallet -= 500
    bot.run(until="2026-12-29 23:50")
    assert sim.positions() == {} and sim.algos == {} and not bot.halted()
    bot.run(until="2026-12-30 01:00")
    assert len(sim.positions()) > 25


def test_drop_limit_stops_for_good_until_resume(demo):
    sim, bot = demo
    bot.run(until="2026-12-29 15:00")
    sim.wallet -= 1700
    assert "Stopped" in bot.run(until="2026-12-30 01:00")
    assert sim.positions() == {} and sim.algos == {} and bot.halted()
    assert "Stopped" in bot.run(until="2026-12-30 01:00")
    assert bot.run("--resume") is None
    assert bot.run(until="2026-12-30 01:00") is None
    assert len(sim.positions()) > 25


def test_close_and_resume(demo):
    sim, bot = demo
    bot.run(until="2026-12-29 15:00")
    assert bot.run("--close") is None
    assert sim.positions() == {} and sim.algos == {} and bot.halted()
    assert "Stopped" in bot.run(until="2026-12-30 01:00")
    bot.run("--resume")
    assert bot.run("--once") is None
    assert len(sim.positions()) > 25


def test_close_keeps_trying_through_bad_internet(demo):
    sim, bot = demo
    bot.run(until="2026-12-29 15:00")
    sim.fail("offline", "", times=40, skip=12)
    sim.fail((503, -1000, "Service Unavailable."), "POST /fapi/v1/order?", times=100)
    assert bot.run("--close") is None
    assert sim.positions() == {} and sim.algos == {}


def test_close_says_so_when_a_position_cannot_be_closed(demo):
    sim, bot = demo
    bot.run(until="2026-12-29 15:00")
    coin = altcoin_shorts(sim)[0]
    sim.fail((400, -4131, "no counterparty"), f"POST /fapi/v1/order?symbol={coin}", times=10**6)
    ended = bot.run("--close")
    assert list(sim.positions()) == [coin]
    assert "SystemExit" in ended and coin in ended


def test_close_while_the_bot_is_in_the_middle_of_opening(demo):
    sim, bot = demo
    real = sim._post_fapi_v1_order

    def order(p):
        reply = real(p)
        if len(sim.orders) == 10:
            (bot.folder / "portfolio_halt.txt").write_text("closed by hand")
        return reply

    sim._post_fapi_v1_order = order
    assert "Stopped" in bot.run(until="2026-12-29 15:00")
    assert len(sim.orders) == 20 and sim.positions() == {} and sim.algos == {}


# ---------- coins and accounts that change ----------
def test_held_coin_that_is_being_delisted_is_still_closed(demo):
    sim, bot = demo
    bot.run(until="2026-12-29 15:00")
    coin = altcoin_shorts(sim)[0]
    sim.info[coin]["contractType"] = "PERPETUAL_DELIVERING"     # still trades for now
    assert bot.run("--close") is None
    assert sim.positions() == {}


def test_position_above_the_market_order_limit_is_closed_in_parts(demo):
    sim, bot = demo
    bot.run(until="2026-12-29 15:00")
    coin = altcoin_shorts(sim)[0]
    size = abs(sim.held[coin])
    step = Decimal(sim.filter(coin, "LOT_SIZE")["stepSize"])
    sim.filter(coin, "MARKET_LOT_SIZE")["maxQty"] = f"{(size / 2 // step + 1) * step:f}"
    assert bot.run("--close") is None
    assert sim.positions() == {}


def test_empty_account_gets_a_clear_message(demo):
    sim, bot = demo
    sim.wallet = Decimal(0)
    assert "no USDT" in bot.run(until="2026-12-29 15:00")


def test_history_file_open_in_excel_does_not_upset_the_run(demo, monkeypatch):
    sim, bot = demo
    (bot.folder / "portfolio_history.csv").mkdir()      # can't be opened for writing
    bot.run(until="2026-12-29 16:00")
    assert len(sim.requests("GET /fapi/v1/klines")) == len(sim.symbols)     # ran once


def test_banned_address_stops_sending_until_the_ban_ends(demo):
    sim, bot = demo
    bot.run(until="2026-12-29 15:00")
    sim.fail((418, -1003, "banned"), "/fapi/v3/account", headers={"Retry-After": "600"})
    start = sim.clock.now
    bot.run(until="2026-12-29 15:30")
    after = [r[0] for r in sim.log if r[0] > start]
    ban = next(r[0] for r in sim.log if r[4] == 418)
    assert not [t for t in after if ban < t < ban + 595]
    assert [t for t in after if t > ban + 600]
