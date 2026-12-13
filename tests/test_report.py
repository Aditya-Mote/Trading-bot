import math

from bot import report
from bot.backtest import load_csv, main, resample, simulate, synthetic_ticks

M = 60_000


def trade(side, t0, t1, entry, exit_, qty=100, fee=0.001, reason="close"):
    d = 1 if side == "LONG" else -1
    pnl = (exit_ - entry) * qty * d - fee * qty * (entry + exit_)
    return {"side": side, "open_ms": t0, "close_ms": t1, "entry": entry,
            "exit": exit_, "reason": reason, "pnl": pnl}


def sample():
    ticks = [(i * M, p) for i, p in enumerate([1.0, 0.97, 1.05, 1.10, 1.12, 1.08, 1.0])]
    trades = [trade("LONG", 0, 2 * M, 1.0, 1.05),
              trade("SHORT", 3 * M, 6 * M, 1.10, 1.0)]
    return ticks, report.enrich(trades, ticks, 100, 0.001)


def test_enrich_splits_gross_and_fees_and_finds_worst_price():
    _, (long_, short) = sample()
    assert math.isclose(long_["gross"], 5.0)
    assert math.isclose(long_["fees"], 0.001 * 100 * 2.05)
    assert long_["worst"] == 0.97 and math.isclose(long_["adverse_pct"], 0.03)
    assert short["worst"] == 1.12 and math.isclose(short["adverse_pct"], 0.02 / 1.10)
    assert long_["minutes"] == 2


def test_metrics_and_drawdown():
    _, trades = sample()
    trades.append(report.enrich([trade("LONG", 7 * M, 8 * M, 1.0, 0.9)], [], 100, 0.001)[0])
    m = report.metrics(trades, 100, 10)
    assert m["trades"] == 3 and m["wins"] == 2
    assert math.isclose(m["net_pnl"], sum(t["pnl"] for t in trades))
    assert math.isclose(m["max_drawdown"], -trades[2]["pnl"])
    assert math.isclose(m["fees"], sum(t["fees"] for t in trades))
    assert m["by_side"]["SHORT"]["trades"] == 1
    assert "net PnL" in report.format_text(m)


def test_equity_curve_starts_at_zero():
    _, trades = sample()
    curve = report.equity_curve(trades, start_ms=0)
    assert curve[0] == (0, 0.0, 0.0)
    assert math.isclose(curve[-1][1], sum(t["pnl"] for t in trades))


def test_leverage_liquidation_threshold():
    _, trades = sample()  # worst adverse moves: 3% (long), ~1.8% (short)
    rows = {r["leverage"]: r for r in report.leverage_table(trades, 100, [10, 30, 50], mmr=0.005)}
    assert rows[10]["liquidations"] == 0
    assert rows[30]["liquidations"] == 1   # limit 2.83%: only the long
    assert rows[50]["liquidations"] == 2   # limit 1.5%
    assert math.isclose(rows[10]["margin_per_trade"], (1.0 + 1.10) / 2 * 100 / 10)
    assert math.isclose(rows[10]["net_pnl"], sum(t["pnl"] for t in trades))


def test_load_csv_formats(tmp_path):
    cache = tmp_path / "cache.csv"
    cache.write_text("1000,1.5\n2000,1.6\n")
    kl = tmp_path / "kl.csv"
    kl.write_text("open_time,open,high,low,close,volume\n"
                  "2000000000000000,1,2,0.5,1.7,10\n1000000000000000,1,2,0.5,1.8,10\n")
    assert load_csv(cache) == [(1000, 1.5), (2000, 1.6)]
    assert load_csv(kl) == [(1_000_000_000_000, 1.8), (2_000_000_000_000, 1.7)]


def test_resample_keeps_last_close_per_bucket():
    ticks = [(0, 1.0), (M, 2.0), (30 * M, 3.0), (31 * M, 4.0)]
    assert resample(ticks, 30 * M) == [(0, 2.0), (30 * M, 4.0)]


def test_synthetic_run_produces_trades():
    ticks = synthetic_ticks(10, seed=3)
    trades, _ = simulate(ticks, resample(ticks, 30 * M), 30 * M, qty=740)
    assert trades


def test_cli_writes_reports(tmp_path, monkeypatch, capsys):
    out = {k: tmp_path / f"{k}.{ext}" for k, ext in
           [("trades", "csv"), ("equity", "csv"), ("report", "html")]}
    monkeypatch.setattr("sys.argv", [
        "backtest", "--synthetic", "--days", "10",
        "--trades-csv", str(out["trades"]), "--equity-csv", str(out["equity"]),
        "--html", str(out["report"])])
    main()
    text = capsys.readouterr().out
    assert "Leverage table" in text and "Max drawdown" in text
    assert out["trades"].read_text().startswith("side,open_time")
    assert out["equity"].read_text().startswith("time,time_ms,equity,drawdown")
    page = out["report"].read_text()
    assert "Equity curve" in page and "synthetic data" in page
