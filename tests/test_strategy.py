import math

from bot.backtest import simulate
from bot.binance_client import FuturesClient
from bot.strategy import BandBounceStrategy, bollinger

# Fixed band 0.90 .. 1.10 -> gap 0.05, lgap 0.025
UB, LB = 1.10, 0.90


def run(prices):
    s = BandBounceStrategy()
    out = []
    for p in prices:
        out += [(o.reason, p) for o in s.step(p, UB, LB)]
    return s, out


def test_bollinger_matches_pandas_sample_std():
    lb, mid, ub = bollinger([1, 2, 3, 4, 5])
    sd = math.sqrt(2.5)
    assert mid == 3
    assert math.isclose(ub, 3 + 2 * sd) and math.isclose(lb, 3 - 2 * sd)


def test_long_cycle_bounce_entry_and_trailing_exit():
    # arm at 0.94 (< 0.95), bounce >0.99 opens long,
    # arm exit at 1.06 (> 1.05), climb to 1.12 moves ref to 1.135, drop < 1.06 closes
    s, out = run([1.0, 0.94, 0.995, 1.0, 1.06, 1.12, 1.10, 1.05])
    assert [r for r, _ in out] == ["open_long", "close_long"]
    assert out[0][1] == 0.995 and out[1][1] == 1.05
    assert s.position == "FLAT" and s.buy == 0 and s.sell == 0


def test_long_stop_loss():
    s, out = run([0.94, 0.995, 0.89])
    assert [r for r, _ in out] == ["open_long", "stop_long"]
    assert s.position == "FLAT" and s.cur_level == 0 and s.pre_level == -1


def test_short_cycle():
    # arm at 1.06, drop < 1.01 opens short, arm close < 0.925, bounce > ref+0.025 closes
    s, out = run([1.0, 1.06, 1.005, 1.0, 0.92, 0.95])
    assert [r for r, _ in out] == ["open_short", "close_short"]
    assert s.position == "FLAT"


def test_short_stop_loss():
    s, out = run([1.06, 1.005, 1.08])
    assert [r for r, _ in out] == ["open_short", "stop_short"]


def test_only_one_side_armed_at_a_time():
    s, _ = run([0.94])
    assert s.triggerl == 1 and s.sell == 2
    s.step(1.06, UB, LB)  # top of band must not arm a short while long is armed
    assert s.triggers == 0


def test_orders_alternate_and_close_with_reduce_only():
    s = BandBounceStrategy()
    pos = 0
    for i in range(5000):
        p = 1 + 0.12 * math.sin(i / 15) + 0.03 * math.sin(i / 2.3)
        for o in s.step(p, UB, LB):
            if o.reduce_only:
                assert pos != 0
                pos = 0
            else:
                assert pos == 0
                pos = 1 if o.side == "BUY" else -1
    assert {"LONG": 1, "SHORT": -1, "FLAT": 0}[s.position] == pos


def test_simulate_runs_on_synthetic_history():
    ticks = [(i * 60_000, 1 + 0.1 * math.sin(i / 400)) for i in range(60 * 24 * 10)]
    bands = [(t, c) for t, c in ticks if t % 1_800_000 == 0]
    trades, _ = simulate(ticks, bands, 1_800_000, qty=100)
    assert trades, "expected some trades on a clean wave"
    assert all(t["close_ms"] >= t["open_ms"] for t in trades)


def test_signed_request_has_signature(monkeypatch):
    c = FuturesClient("https://example.invalid", "key", "secret")
    seen = {}

    class R:
        status_code = 200
        def json(self):
            return {}

    def fake(method, url, timeout):
        seen["url"] = url
        return R()

    monkeypatch.setattr(c.session, "request", fake)
    c.market_order("TRXUSDT", "BUY", 740, reduce_only=True)
    assert "signature=" in seen["url"] and "reduceOnly=true" in seen["url"]
    assert c.session.headers["X-MBX-APIKEY"] == "key"


def test_stream_urls_try_market_path_first():
    from bot.run import stream_urls
    assert stream_urls("wss://fstream.binance.com", "trxusdt@kline_1m") == [
        "wss://fstream.binance.com/market/ws/trxusdt@kline_1m",
        "wss://fstream.binance.com/ws/trxusdt@kline_1m",
    ]


def _fake_client(monkeypatch, payload):
    c = FuturesClient("https://example.invalid", "key", "secret")
    seen = {}

    class R:
        status_code = 200
        def json(self):
            return payload

    def fake(method, url, timeout):
        seen["url"] = url
        return R()

    monkeypatch.setattr(c.session, "request", fake)
    return c, seen


def test_v3_position_endpoint_and_empty_means_flat(monkeypatch):
    c, seen = _fake_client(monkeypatch, [])
    assert c.position_amount("TRXUSDT") == 0
    assert "/fapi/v3/positionRisk" in seen["url"]


def test_max_leverage_reads_brackets(monkeypatch):
    payload = [{"symbol": "TRXUSDT", "brackets": [
        {"bracket": 1, "initialLeverage": 75}, {"bracket": 2, "initialLeverage": 50}]}]
    c, seen = _fake_client(monkeypatch, payload)
    assert c.max_leverage("TRXUSDT") == 75
    assert "/fapi/v1/leverageBracket" in seen["url"]
    c, _ = _fake_client(monkeypatch, payload[0])  # single-object form
    assert c.max_leverage("TRXUSDT") == 75
