import math

from bot import report
from bot.backtest import load_csv, main, resample, simulate, synthetic_ticks

M = 60_000


def trade(side, t0, t1, entry, exit_, qty=100, fee=0.001, reason="close"):
    d = 1 if side == "LONG" else -1
    gross, fees = (exit_ - entry) * qty * d, fee * qty * (entry + exit_)
    return {"side": side, "open_ms": t0, "close_ms": t1, "entry": entry,
            "exit": exit_, "qty": qty, "reason": reason, "gross": gross,
            "fees": fees, "pnl": gross - fees}


def sample():
    ticks = [(i * M, p) for i, p in enumerate([1.0, 0.97, 1.05, 1.10, 1.12, 1.08, 1.0])]
    trades = [trade("LONG", 0, 2 * M, 1.0, 1.05),
              trade("SHORT", 3 * M, 6 * M, 1.10, 1.0)]
    return ticks, report.enrich(trades, ticks)


def test_enrich_finds_worst_price():
    _, (long_, short) = sample()
    assert long_["worst"] == 0.97 and math.isclose(long_["adverse_pct"], 0.03)
    assert short["worst"] == 1.12 and math.isclose(short["adverse_pct"], 0.02 / 1.10)
    assert long_["minutes"] == 2


def test_metrics_and_drawdown():
    _, trades = sample()
    trades.append(report.enrich([trade("LONG", 7 * M, 8 * M, 1.0, 0.9)], [])[0])
    m = report.metrics(trades, 10)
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


def test_enrich_uses_highs_and_lows_after_entry_only():
    # The entry candle's own wick (0.5 / 1.5) happened before the entry.
    ticks = [(0, 1.5, 0.5, 1.0), (M, 1.08, 0.94, 1.0), (2 * M, 1.02, 0.99, 1.01)]
    long_, short = report.enrich([trade("LONG", 0, 2 * M, 1.0, 1.01),
                                  trade("SHORT", 0, 2 * M, 1.0, 1.01)], ticks)
    assert long_["worst"] == 0.94 and short["worst"] == 1.08


def test_leverage_row():
    _, trades = sample()
    r = report.leverage_row(trades, 10, mmr=0.005)
    assert r["liquidations"] == 0 and math.isclose(r["liq_move_pct"], 0.095)
    assert math.isclose(r["margin_per_trade"], (1.0 + 1.10) / 2 * 100 / 10)
    assert math.isclose(r["net_pnl"], sum(t["pnl"] for t in trades))
    trades[0]["reason"] = "liquidated"
    assert report.leverage_row(trades, 10)["liquidations"] == 1
    assert report.leverage_row([], 10)["net_pnl"] == 0


def test_margin_uses_each_trades_own_quantity():
    trades = report.enrich([trade("LONG", 0, M, 1.0, 1.1, qty=250),
                            trade("LONG", 0, M, 2.0, 2.1, qty=125)], [])
    assert math.isclose(report.metrics(trades, 5)["margin_per_trade"], 50)


def test_load_csv_formats(tmp_path):
    cache = tmp_path / "cache.csv"
    cache.write_text("1000,1.5\n2000,1.6\n")
    kl = tmp_path / "kl.csv"
    kl.write_text("open_time,open,high,low,close,volume\n"
                  "2000000000000000,1,2,0.5,1.7,10\n1000000000000000,1,2,0.5,1.8,10\n")
    hlc = tmp_path / "hlc.csv"
    hlc.write_text("1000,1.7,1.2,1.5\n")
    assert load_csv(cache) == [(1000, 1.5, 1.5, 1.5), (2000, 1.6, 1.6, 1.6)]
    assert load_csv(hlc) == [(1000, 1.7, 1.2, 1.5)]
    assert load_csv(kl) == [(1_000_000_000_000, 2, 0.5, 1.8), (2_000_000_000_000, 2, 0.5, 1.7)]


def test_resample_builds_candles():
    ticks = [(0, 1.5, 0.8, 1.0), (M, 2.2, 0.9, 2.0), (30 * M, 3.0), (31 * M, 4.0)]
    assert resample(ticks, 30 * M) == [(0, 2.2, 0.8, 2.0), (30 * M, 4.0, 3.0, 4.0)]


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


def test_cli_report_with_breakout_trailing_stop_and_notional(tmp_path, monkeypatch, capsys):
    html_path = tmp_path / "r.html"
    monkeypatch.setattr("sys.argv", [
        "backtest", "--synthetic", "--days", "10", "--strategy", "breakout",
        "--stop", "trail", "--stop-mult", "2", "--notional", "250", "--leverage", "5",
        "--html", str(html_path)])
    main()
    text = capsys.readouterr().out
    assert "margin ~50.00 USDT" in text
    assert "250 USDT per trade" in html_path.read_text()


def test_cli_compare_prints_all_four_runs(monkeypatch, capsys):
    monkeypatch.setattr("sys.argv", ["backtest", "--synthetic", "--days", "10", "--compare"])
    main()
    assert capsys.readouterr().out.count("== Entry filters:") == 4


def test_leverage_table_header_matches_its_row(monkeypatch, capsys):
    """The headline PnL and the row for the chosen leverage are the same replay."""
    monkeypatch.setattr("sys.argv", ["backtest", "--synthetic", "--days", "10",
                                     "--leverage", "50"])
    main()
    lines = capsys.readouterr().out.splitlines()
    headline = next(l for l in lines if "net PnL:" in l).split("net PnL:")[1].split()[0]
    row = next(l for l in lines if l.strip().startswith("50x")).split()
    assert row[4] == headline
