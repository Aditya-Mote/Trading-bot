import numpy as np
import pytest
import requests

from bot import pump_rules as rules
from bot import pump_watch
from bot.binance_client import BinanceError
from bot.pump_rules import AT_ONCE, BAR_MS, DAY, HOUR, MAIN, MINUTE_MS, Candles, Exit
from bot.pump_score import likely_range, scoreboard, summary, verdict
from bot.pump_store import NO, OWN, YES, Store
from bot.pump_watch import Watcher, attempt

START = 1_790_000_000_000 // 86_400_000 * 86_400_000     # a UTC midnight
SIZES = {"1m": 1, "5m": 5, "1h": 60}


def pump_path():
    """One-minute closes: 2 flat days, a rise to double, 1h of turning, then a long fall."""
    return np.concatenate([np.full(2 * 1440, 100.0), np.linspace(100, 200, 240),
                           np.linspace(200, 196, 60), np.linspace(196, 150, 600),
                           np.full(2880, 150.0)])


class FakeBinance:
    """Public market data for a few coins at a moment that the test moves forward."""

    time_offset_ms = 0

    def __init__(self, **paths):
        self.paths = {f"{name}USDT": path for name, path in paths.items()}
        self.now_ms, self.down, self.removed, self.requests = START, False, set(), []
        self.rate = 0.0

    def seconds(self):
        return self.now_ms / 1000

    def check(self, what):
        self.requests.append(what)
        if self.down:
            raise requests.ConnectionError("offline")

    def sync_time(self):
        self.check("time")

    def exchange_info(self):
        self.check("info")
        lot = {"stepSize": "1", "minQty": "1", "maxQty": "1000"}
        return {"symbols": [
            {"symbol": s, "status": "TRADING", "contractType": "PERPETUAL", "quoteAsset": "USDT",
             "underlyingType": "COIN", "filters": [
                 {"filterType": "LOT_SIZE", **lot}, {"filterType": "PRICE_FILTER", "tickSize": "1"},
                 {"filterType": "MIN_NOTIONAL", "notional": "5"}]} for s in self.paths]}

    def minutes(self, symbol):
        close = self.paths[symbol][:max((self.now_ms - START) // MINUTE_MS + 1, 1)]
        return np.concatenate([close[:1], close[:-1]]), close

    def price(self, symbol):
        return self.minutes(symbol)[1][-1]

    def tickers(self):
        self.check("tickers")
        out = []
        for s in self.paths:
            day = self.minutes(s)[1][-1440:]
            out.append({"symbol": s, "highPrice": str(day.max()), "lowPrice": str(day.min()),
                        "priceChangePercent": "0"})
        return out

    def klines(self, symbol, interval, limit, start_ms=None, end_ms=None):
        self.check("klines")
        if symbol in self.removed:
            raise BinanceError("Invalid symbol.", 400)
        size = SIZES[interval]
        open_, close = self.minutes(symbol)
        first = (0 if start_ms is None else -((START - start_ms) // MINUTE_MS // size) * size)
        rows = []
        for i in range(max(first, 0), len(close), size):
            o, c = open_[i:i + size], close[i:i + size]
            rows.append([START + i * MINUTE_MS, str(o[0]), str(max(o.max(), c.max())),
                         str(min(o.min(), c.min())), str(c[-1])])
        if start_ms is None:
            return rows[-limit:]
        return [r for r in rows if r[0] >= start_ms][:limit]

    def depth(self, symbol, limit):
        self.check("depth")
        price = self.price(symbol)
        return {"bids": [[str(price * (1 - k / 1000)), str(1000 / price)] for k in range(1, 61)],
                "asks": [[str(price * (1 + k / 1000)), str(3000 / price)] for k in range(1, 61)]}

    def funding_history(self, symbol, start_ms, limit):
        self.check("funding")
        return [{"fundingTime": t + 3, "fundingRate": str(self.rate), "markPrice": ""}
                for t in range(START, self.now_ms, 8 * 3_600_000) if t >= start_ms]


def make(market, path=":memory:"):
    said = []
    watcher = Watcher(market, Store(path), said.append, market.seconds, lambda s: None)
    watcher.connect()
    return watcher, said


def run(watcher, market, until_minute, on_minute=lambda m: None):
    """Live time: settle every minute, scan every five, six seconds after the candle closes."""
    while (minute := (market.now_ms - START) // MINUTE_MS) < until_minute:
        market.now_ms = START + (minute + 1) * MINUTE_MS + 6000
        if (minute + 1) % 5 == 0:
            watcher.scan()
        watcher.settle()
        on_minute(minute + 1)


def trades(watcher):
    return {t["rule"]: t for t in watcher.store.all("SELECT * FROM trades")}


@pytest.fixture
def market():
    return FakeBinance(PUMP=pump_path(), CALM=np.full(8000, 5.0))


def start_before_pump(market):
    market.now_ms = START + 2850 * MINUTE_MS + 6000
    watcher, said = make(market)
    return watcher, said


# ---------- signals ----------
def test_signals_need_a_full_day_and_a_red_candle():
    rows = [[START + i * BAR_MS, 100, 100, 100, 100] for i in range(DAY)]
    rows += [[START + (DAY + i) * BAR_MS, 160, 161, 159, 160] for i in range(HOUR)]
    candles = Candles(rows)
    pump = START // BAR_MS + DAY
    assert rules.find_pumps(candles) == [pump]
    assert rules.find_pumps(candles, last_pump=pump) == []
    assert rules.find_signals(candles, pump) == {AT_ONCE: pump}
    red = [[START + (DAY + HOUR + i) * BAR_MS, 160 - i, 160 - i, 159 - i, 159 - i] for i in range(HOUR)]
    candles.add(red)
    signals = rules.find_signals(candles, pump)
    assert signals["1h"] == pump + 2 * HOUR - 1
    assert "1h+15m" not in signals
    assert not rules.find_pumps(Candles(rows[1:DAY]))     # listed less than a day ago


def test_candles_fill_gaps_and_ignore_repeats():
    candles = Candles([[0, 1, 2, 1, 2], [3 * BAR_MS, 5, 6, 5, 6], [3 * BAR_MS, 9, 9, 9, 9]])
    assert candles.close == [2, 2, 2, 6]
    candles.trim(2)
    assert (candles.start, candles.end, candles.close) == (2, 4, [2, 6])


# ---------- the pretend short ----------
@pytest.mark.parametrize("bar, how, price", [
    ((100, 101, 95, 96), "target", 96),
    ((100, 108, 95, 96), "stop", 108 * 1.002),         # both touched: the stop counts
    ((110, 111, 109, 110), "stop", 110 * 1.002),       # opened beyond the stop
    ((118, 119, 117, 118), "liquidated", 117.5),
])
def test_how_a_short_ends(bar, how, price):
    end = rules.find_exit(100, 0, 0, [(0, *bar)])
    assert end.how == how and end.price == pytest.approx(price)


def test_target_must_be_beaten_and_time_runs_out():
    assert rules.find_exit(100, 0, 0, [(0, 100, 100, 96, 97)]) is None
    last = rules.HOLD_MS - MINUTE_MS
    assert rules.find_exit(100, 0, 0, [(last, 100, 100, 99, 99)]).how == "time"


def test_profit_counts_leverage_fees_and_funding():
    win = rules.profit(100, Exit(96, 0, "target"), 0.001)
    assert win == pytest.approx(5 * (0.04 + 0.001 - 0.0005 - 0.0002 * 0.96))
    assert rules.profit(100, Exit(117.5, 0, "liquidated"), 0) == pytest.approx(-1.0025)
    assert 0.67 < rules.planned_break_even() < 0.70


# ---------- order book ----------
def test_order_book_totals():
    bids = [["99", "10"], ["97", "10"], ["90", "10"]]
    asks = [["101", "10"], ["101.5", "20"], ["104", "50"]]
    book = rules.summarize_book({"bids": bids, "asks": asks})
    assert book["buys"] == [990, 990, 1960, 1960, 1960]
    assert book["sells_to_buys"] == pytest.approx(3040 / 990)
    assert book["biggest_sells"] == (5200, 104)
    assert rules.sell_into([(100, 1), (50, 10)], 200) == pytest.approx(200 / 3)


def test_book_that_ends_early_is_not_reported_as_thin():
    asks = [[str(100 + i / 1000), "1"] for i in range(1, 1001)]   # reaches only 1%
    book = rules.summarize_book({"bids": [["99.999", "1"]], "asks": asks})
    assert book["sells"][1:] == [None] * 4 and book["sells_to_buys"] is None


# ---------- the watcher ----------
def test_a_pump_is_followed_from_start_to_scoreboard(market):
    watcher, said = start_before_pump(market)

    def answer(minute):
        if minute == 3245:
            assert watcher.command("y 1") and watcher.command("n PUMP")
    run(watcher, market, 5000, answer)
    done = trades(watcher)
    assert {AT_ONCE, "1h", MAIN, YES} <= set(done) and NO not in done
    assert done[AT_ONCE]["how"] == "stop" and done[MAIN]["how"] == "target"
    assert done[YES]["profit"] > 0 and done[YES]["entered_ms"] == START + 3245 * MINUTE_MS + 6000
    assert all(t["live"] for t in done.values())
    assert done[MAIN]["sells_to_buys"] == pytest.approx(3, rel=0.05)
    assert done[MAIN]["rise"] == pytest.approx(1, abs=0.02)
    text = "\n".join(said)
    assert "PUMP #1 PUMPUSDT is up 5" in text and "type  y 1" in text.lower()
    assert "already has your answer" in text and "CALM" not in text
    assert "Pumps seen: 1." in scoreboard(watcher.store)


def test_time_switched_off_gives_the_same_signals_from_history(market, tmp_path):
    live, _ = start_before_pump(market)
    run(live, market, 5000)

    late_market = FakeBinance(PUMP=pump_path(), CALM=np.full(8000, 5.0))
    late_market.now_ms = START + 2850 * MINUTE_MS + 6000
    make(late_market, tmp_path / "w.db")[0].scan()
    late_market.now_ms = START + 5000 * MINUTE_MS + 6000      # a day and a half later
    late, said = make(late_market, tmp_path / "w.db")
    late.scan()
    late.settle()
    a, b = trades(live), trades(late)
    assert set(a) == set(b)
    for rule in a:
        assert b[rule]["live"] == 0 and b[rule]["how"] == a[rule]["how"]
        assert a[rule]["entered_ms"] - b[rule]["entered_ms"] == 6000
    assert any("Filled in from history" in s for s in said)


def test_signals_from_before_the_first_start_are_not_counted(market):
    market.now_ms = START + 3600 * MINUTE_MS + 6000
    watcher, said = make(market)
    watcher.scan()
    assert len(watcher.store.all("SELECT * FROM pumps")) == 1
    listed = watcher.watch_list()
    assert "1h turned red" in listed and "not counted" in listed
    assert "waiting" not in listed + "".join(said)
    assert not {AT_ONCE, "1h", MAIN} & set(trades(watcher))


def test_lost_internet_is_retried_and_nothing_is_doubled(market):
    watcher, said = start_before_pump(market)
    run(watcher, market, 3100)
    market.down = True
    market.now_ms += 40 * MINUTE_MS
    result, wait = attempt(watcher, watcher.scan)
    assert result is None and wait == pump_watch.RETRY_S
    assert "no connection" in said[-1]
    assert attempt(watcher, watcher.command, "y 1")[1] and YES not in trades(watcher)
    market.down = False
    run(watcher, market, 5000)
    rows = watcher.store.all("SELECT rule FROM trades")
    assert len(rows) == len(set(r["rule"] for r in rows))
    assert trades(watcher)[MAIN]["profit"] is not None


def test_a_removed_coin_closes_at_its_last_price(market):
    watcher, _ = start_before_pump(market)
    run(watcher, market, 3190, lambda m: m == 3185 and watcher.command("y 1"))
    market.removed.add("PUMPUSDT")
    last = trades(watcher)[YES]["last"]
    market.now_ms += rules.HOLD_MS + 2 * 3_600_000
    watcher.scan()
    watcher.settle()
    mine = trades(watcher)[YES]
    assert mine["how"] == "time" and mine["exit"] == last


def test_your_own_pick_and_unknown_coins(market):
    watcher, said = start_before_pump(market)
    watcher.command("short calm")
    watcher.command("short calm")
    assert "still open" in said[-1]
    watcher.command("short nothing")
    assert "no NOTHING" in said[-1]
    watcher.command("y 99")
    assert "not being watched" in said[-1]
    assert [t["rule"] for t in watcher.store.all("SELECT * FROM trades")] == [OWN]
    assert not watcher.command("quit")


def test_funding_paid_after_the_entry_is_counted(market):
    watcher, _ = start_before_pump(market)
    market.rate = -0.01
    trade = {"entry": 100, "entered_ms": START, "symbol": "PUMPUSDT"}
    # At 08:00 and 16:00, not at the entry itself, though it is stamped 3 ms later.
    assert watcher.funding(trade, START + 16 * 3_600_000) == pytest.approx(-0.02)


def test_requests_stay_inside_the_limit(market):
    watcher, _ = make(market)
    slept = []
    watcher.sleep = lambda s: (slept.append(s), setattr(market, "now_ms", market.now_ms + int(s * 1000)))
    for _ in range(3):
        watcher.spend(500)
    assert len(slept) == 1 and watcher.used == 500


def test_it_never_uses_a_key_or_an_order(market, monkeypatch):
    monkeypatch.setenv("BINANCE_API_KEY", "key")
    client = pump_watch.PublicClient()
    assert not client.api_key and "X-MBX-APIKEY" not in client.session.headers


# ---------- scoreboard ----------
def test_break_even_comes_from_the_trades_once_there_are_enough():
    assert summary([0.2])["needed"] == rules.planned_break_even()
    assert summary([0.2] * 30 + [-0.4] * 10)["needed"] == pytest.approx(2 / 3)
    assert "too few" in verdict([0.2] * 5)
    assert "too rarely" in verdict([0.2] * 30 + [-0.4] * 40)
    assert "more often" in verdict([0.2] * 90 + [-0.4] * 10)
    assert likely_range(5, 10) == pytest.approx((0.237, 0.763), abs=0.001)


def test_export(market, tmp_path):
    watcher, _ = start_before_pump(market)
    run(watcher, market, 3200)
    trades_csv, books_csv = watcher.store.export(tmp_path)
    assert len(trades_csv.read_text(encoding="utf-8-sig").splitlines()) == len(trades(watcher)) + 1
    assert "sells_2pct" in books_csv.read_text(encoding="utf-8-sig").splitlines()[0]
