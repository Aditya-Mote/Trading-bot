"""Performance report for backtest trades: metrics, leverage effects, CSV and HTML.

Works on the trade dicts that `backtest.simulate` returns
(side, open_ms, close_ms, entry, exit, reason, pnl). Everything here is derived
from those fields plus the tick prices, so the simulator itself stays untouched.

PnL is in USDT for a fixed quantity, so leverage does not change it. Leverage
changes how much margin each trade ties up (and so the % return on that margin)
and how far price can move against you before Binance liquidates the position.
"""

import csv
import html
import json
from bisect import bisect_left, bisect_right
from datetime import datetime, timezone

DEFAULT_LEVERAGES = (1, 3, 5, 10, 20, 29, 50, 75)
# Binance's lowest maintenance-margin tier is 0.4-1.0% for most USDT-M pairs.
# Check /fapi/v1/leverageBracket for the real number on your symbol.
DEFAULT_MMR = 0.005


def _ts(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def enrich(trades, ticks, qty, fee):
    """Add gross PnL, fees, holding time and worst price seen to each trade.

    The worst price uses the closes in `ticks` between entry and exit, so it
    misses wicks inside a candle: treat liquidation counts as a lower bound.
    """
    times = [t for t, _ in ticks]
    out = []
    for t in trades:
        d = 1 if t["side"] == "LONG" else -1
        gross = (t["exit"] - t["entry"]) * qty * d
        lo = bisect_left(times, t["open_ms"])
        hi = bisect_right(times, t["close_ms"])
        path = [c for _, c in ticks[lo:hi]] or [t["entry"], t["exit"]]
        worst = min(path) if d == 1 else max(path)
        adverse = max(0.0, (t["entry"] - worst) / t["entry"] * d)
        out.append({**t,
                    "gross": gross,
                    "fees": gross - t["pnl"],
                    "minutes": (t["close_ms"] - t["open_ms"]) / 60_000,
                    "worst": worst,
                    "adverse_pct": adverse})
    return out


def equity_curve(trades, start_ms=None):
    """[(time_ms, equity, drawdown)] with one point per closed trade."""
    pts, eq, peak = [], 0.0, 0.0
    if trades:
        pts.append((start_ms if start_ms is not None else trades[0]["open_ms"], 0.0, 0.0))
    for t in trades:
        eq += t["pnl"]
        peak = max(peak, eq)
        pts.append((t["close_ms"], eq, peak - eq))
    return pts


def leverage_table(trades, qty, leverages=DEFAULT_LEVERAGES, mmr=DEFAULT_MMR):
    """What the same trades look like at each leverage.

    A trade is counted as liquidated when its worst adverse move reaches
    1/leverage - mmr; its loss is then the whole margin plus the entry fee.
    """
    rows = []
    for lev in leverages:
        limit = 1 / lev - mmr
        eq = peak = dd = 0.0
        liq = 0
        margins = []
        for t in trades:
            margin = t["entry"] * qty / lev
            margins.append(margin)
            if limit <= 0 or t["adverse_pct"] >= limit:
                liq += 1
                pnl = -margin - t["fees"] / 2
            else:
                pnl = t["pnl"]
            eq += pnl
            peak = max(peak, eq)
            dd = max(dd, peak - eq)
        avg_margin = sum(margins) / len(margins) if margins else 0.0
        rows.append({
            "leverage": lev,
            "margin_per_trade": avg_margin,
            "liq_move_pct": max(limit, 0.0),
            "liquidations": liq,
            "net_pnl": eq,
            "return_on_margin": eq / avg_margin if avg_margin else 0.0,
            "max_drawdown_on_margin": dd / avg_margin if avg_margin else 0.0,
        })
    return rows


def _max_streak(flags):
    best = cur = 0
    for f in flags:
        cur = cur + 1 if f else 0
        best = max(best, cur)
    return best


def metrics(trades, qty, leverage, mmr=DEFAULT_MMR):
    """Headline numbers for enriched trades (see `enrich`)."""
    if not trades:
        return {"trades": 0}
    pnl = [t["pnl"] for t in trades]
    wins = [p for p in pnl if p > 0]
    losses = [p for p in pnl if p <= 0]
    curve = equity_curve(trades)
    max_dd = max(d for _, _, d in curve)
    gross = sum(t["gross"] for t in trades)
    fees = sum(t["fees"] for t in trades)
    margin = sum(t["entry"] for t in trades) / len(trades) * qty / leverage
    reasons = {}
    for t in trades:
        reasons[t["reason"]] = reasons.get(t["reason"], 0) + 1
    by_side = {}
    for side in ("LONG", "SHORT"):
        s = [t["pnl"] for t in trades if t["side"] == side]
        by_side[side] = {"trades": len(s), "net_pnl": sum(s),
                         "win_rate": sum(p > 0 for p in s) / len(s) if s else 0.0}
    lev_row = leverage_table(trades, qty, [leverage], mmr)[0]
    return {
        "trades": len(trades),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": len(wins) / len(trades),
        "gross_pnl": gross,
        "fees": fees,
        "net_pnl": sum(pnl),
        "avg_pnl": sum(pnl) / len(pnl),
        "avg_win": sum(wins) / len(wins) if wins else 0.0,
        "avg_loss": sum(losses) / len(losses) if losses else 0.0,
        "best": max(pnl),
        "worst": min(pnl),
        "profit_factor": (sum(wins) / -sum(losses)) if sum(losses) < 0 else float("inf"),
        "max_drawdown": max_dd,
        "max_losing_streak": _max_streak(p <= 0 for p in pnl),
        "avg_minutes": sum(t["minutes"] for t in trades) / len(trades),
        "fees_share_of_gross": fees / abs(gross) if gross else 0.0,
        "breakeven_without_fees": gross > 0 >= sum(pnl),
        "leverage": leverage,
        "margin_per_trade": margin,
        "return_on_margin": sum(pnl) / margin,
        "max_drawdown_on_margin": max_dd / margin,
        "worst_adverse_pct": max(t["adverse_pct"] for t in trades),
        "liquidations_at_leverage": lev_row["liquidations"],
        "exit_reasons": reasons,
        "by_side": by_side,
        "first_ms": trades[0]["open_ms"],
        "last_ms": trades[-1]["close_ms"],
    }


def format_text(m, lev_rows=None):
    if not m.get("trades"):
        return "No trades."
    pf = "inf" if m["profit_factor"] == float("inf") else f"{m['profit_factor']:.2f}"
    lines = [
        f"Period: {_ts(m['first_ms'])} -> {_ts(m['last_ms'])} UTC",
        f"Trades: {m['trades']}  wins: {m['wins']} ({m['win_rate']:.0%})  "
        f"losing streak: {m['max_losing_streak']}  avg hold: {m['avg_minutes']:.0f} min",
        f"Gross PnL: {m['gross_pnl']:.2f}  fees: {m['fees']:.2f}  "
        f"net PnL: {m['net_pnl']:.2f} USDT  (fees = {m['fees_share_of_gross']:.0%} of gross)",
        f"Avg trade: {m['avg_pnl']:.3f}  avg win: {m['avg_win']:.3f}  "
        f"avg loss: {m['avg_loss']:.3f}  profit factor: {pf}",
        f"Max drawdown: {m['max_drawdown']:.2f} USDT",
        "Exits: " + ", ".join(f"{k} {v}" for k, v in sorted(m["exit_reasons"].items())),
        "By side: " + ", ".join(
            f"{s} {d['trades']} trades / {d['net_pnl']:.2f} USDT / {d['win_rate']:.0%} wins"
            for s, d in m["by_side"].items()),
        f"At {m['leverage']}x, ignoring liquidation: margin ~{m['margin_per_trade']:.2f} USDT, "
        f"return on margin {m['return_on_margin']:.0%}, "
        f"drawdown {m['max_drawdown_on_margin']:.0%} of margin, "
        f"worst move against a trade {m['worst_adverse_pct']:.2%}, "
        f"liquidations {m['liquidations_at_leverage']}",
    ]
    if m["breakeven_without_fees"]:
        lines.append("Note: profitable before fees, losing after fees.")
    if lev_rows:
        lines.append("")
        lines.append("Leverage table (isolated margin: a liquidated trade loses its margin instead of hitting its stop)")
        lines.append("Leverage  margin/trade  liq.move  liquidations  net PnL  return on margin  max DD/margin")
        for r in lev_rows:
            lines.append(f"{r['leverage']:>7}x  {r['margin_per_trade']:>12.2f}  "
                         f"{r['liq_move_pct']:>7.2%}  {r['liquidations']:>12}  "
                         f"{r['net_pnl']:>7.2f}  {r['return_on_margin']:>16.0%}  "
                         f"{r['max_drawdown_on_margin']:>13.0%}")
    return "\n".join(lines)


TRADE_FIELDS = ["side", "open_time", "close_time", "entry", "exit", "reason",
                "gross", "fees", "pnl", "minutes", "worst", "adverse_pct"]


def write_trades_csv(path, trades):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=TRADE_FIELDS + ["open_ms", "close_ms"],
                           extrasaction="ignore")
        w.writeheader()
        for t in trades:
            w.writerow({**t, "open_time": _ts(t["open_ms"]), "close_time": _ts(t["close_ms"])})


def write_equity_csv(path, curve):
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["time", "time_ms", "equity", "drawdown"])
        for t, eq, dd in curve:
            w.writerow([_ts(t), t, f"{eq:.6f}", f"{dd:.6f}"])


def write_html(path, title, m, curve, lev_rows, trades, note=""):
    data = json.dumps([[t, round(e, 6), round(d, 6)] for t, e, d in curve])
    e = html.escape

    def tile(label, value, sub=""):
        return (f'<div class="tile"><div class="lbl">{e(label)}</div>'
                f'<div class="val">{e(value)}</div><div class="sub">{e(sub)}</div></div>')

    if m.get("trades"):
        pf = "∞" if m["profit_factor"] == float("inf") else f"{m['profit_factor']:.2f}"
        tiles = "".join([
            tile("Net PnL", f"{m['net_pnl']:,.2f} USDT", f"gross {m['gross_pnl']:,.2f}, fees {m['fees']:,.2f}"),
            tile("Win rate", f"{m['win_rate']:.0%}", f"{m['wins']} of {m['trades']} trades"),
            tile("Avg trade", f"{m['avg_pnl']:,.3f} USDT", f"win {m['avg_win']:,.3f} / loss {m['avg_loss']:,.3f}"),
            tile("Max drawdown", f"{m['max_drawdown']:,.2f} USDT", f"{m['max_drawdown_on_margin']:.0%} of margin at {m['leverage']}x"),
            tile("Profit factor", pf, f"losing streak {m['max_losing_streak']}"),
            tile(f"Return on margin ({m['leverage']}x)", f"{m['return_on_margin']:.0%}",
                 f"margin ~{m['margin_per_trade']:,.2f} USDT, {m['liquidations_at_leverage']} liquidations"),
        ])
        period = f"{_ts(m['first_ms'])} to {_ts(m['last_ms'])} UTC"
    else:
        tiles, period = "<p>No trades.</p>", ""

    lev_html = "".join(
        f"<tr{' class=cur' if m.get('leverage') == r['leverage'] else ''}>"
        f"<td>{r['leverage']}x</td><td>{r['margin_per_trade']:,.2f}</td>"
        f"<td>{r['liq_move_pct']:.2%}</td><td>{r['liquidations']}</td>"
        f"<td>{r['net_pnl']:,.2f}</td><td>{r['return_on_margin']:.0%}</td>"
        f"<td>{r['max_drawdown_on_margin']:.0%}</td></tr>" for r in lev_rows)
    trade_html = "".join(
        f"<tr><td>{_ts(t['open_ms'])}</td><td>{_ts(t['close_ms'])}</td><td>{t['side']}</td>"
        f"<td>{t['entry']:.6g}</td><td>{t['exit']:.6g}</td><td>{e(t['reason'])}</td>"
        f"<td>{t['fees']:,.3f}</td><td>{t['pnl']:,.3f}</td><td>{t['adverse_pct']:.2%}</td></tr>"
        for t in trades)

    page = _HTML.format(title=e(title), period=e(period), note=e(note), tiles=tiles,
                        lev=lev_html, trades=trade_html, data=data, n=len(trades))
    with open(path, "w", encoding="utf-8") as f:
        f.write(page)


_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
:root {{ --bg:#f9f9f9; --surface:#fff; --ink:#191919; --ink2:#666; --grid:#e7e7e7;
  --axis:#c2c2c2; --line:#257de0; --dd:#ec4647; --good:#006c10; }}
@media (prefers-color-scheme: dark) {{
  :root {{ --bg:#0b0b0b; --surface:#191919; --ink:#efefef; --ink2:#9c9c9c; --grid:#303030;
    --axis:#474747; --line:#338ced; --dd:#eb6263; --good:#53c556; }} }}
body {{ margin:0; padding:24px; background:var(--bg); color:var(--ink);
  font:14px/1.45 system-ui, -apple-system, Segoe UI, sans-serif; }}
h1 {{ font-size:20px; margin:0 0 4px; }} h2 {{ font-size:15px; margin:28px 0 8px; }}
.muted {{ color:var(--ink2); }}
.tiles {{ display:grid; grid-template-columns:repeat(auto-fill,minmax(160px,1fr)); gap:12px; margin-top:16px; }}
.tile, .card {{ background:var(--surface); border:1px solid var(--grid); border-radius:8px; padding:12px 14px; }}
.lbl {{ color:var(--ink2); font-size:12px; }} .val {{ font-size:22px; font-weight:600; margin:2px 0; }}
.sub {{ color:var(--ink2); font-size:12px; }}
.chart {{ position:relative; }} svg {{ display:block; width:100%; height:auto; }}
.tip {{ position:absolute; pointer-events:none; background:var(--surface); border:1px solid var(--axis);
  border-radius:6px; padding:6px 8px; font-size:12px; display:none; white-space:nowrap; }}
table {{ border-collapse:collapse; width:100%; font-variant-numeric:tabular-nums; }}
th, td {{ text-align:right; padding:4px 8px; border-bottom:1px solid var(--grid); }}
th:first-child, td:first-child {{ text-align:left; }} th {{ color:var(--ink2); font-weight:500; }}
tr.cur td {{ font-weight:600; }}
.scroll {{ max-height:420px; overflow:auto; }}
</style></head><body>
<h1>{title}</h1>
<div class="muted">{period}</div>
<div class="muted">{note}</div>
<div class="tiles">{tiles}</div>

<h2>Equity curve (net PnL, USDT)</h2>
<div class="card chart" id="eq"></div>
<h2>Drawdown from peak (USDT)</h2>
<div class="card chart" id="dd"></div>

<h2>Leverage effects</h2>
<p class="muted">Same trades, same quantity. Leverage only changes the margin each trade ties up and how far price can
move against it before liquidation (1/leverage minus maintenance margin). Liquidations use 1m closes, so wicks are
missed: treat them as a minimum. "Net PnL if liquidated" assumes isolated margin, where a liquidated trade loses its margin
instead of running to its stop, so it can look better than the unliquidated result. Max drawdown as a share of margin
shows how much spare balance you would need to survive the worst losing run.</p>
<div class="card"><table><thead><tr><th>Leverage</th><th>Margin / trade</th><th>Liquidation move</th>
<th>Liquidations</th><th>Net PnL if liquidated</th><th>Return on margin</th><th>Max DD / margin</th></tr></thead>
<tbody>{lev}</tbody></table></div>

<h2>Trades ({n})</h2>
<div class="card scroll"><table><thead><tr><th>Open (UTC)</th><th>Close (UTC)</th><th>Side</th><th>Entry</th>
<th>Exit</th><th>Reason</th><th>Fees</th><th>Net PnL</th><th>Worst move</th></tr></thead>
<tbody>{trades}</tbody></table></div>

<script>
const DATA = {data};
const fmtT = ms => new Date(ms).toISOString().slice(0, 16).replace("T", " ");
function nice(lo, hi, n) {{
  const span = hi - lo || 1, step0 = span / n, mag = Math.pow(10, Math.floor(Math.log10(step0)));
  const step = [1, 2, 2.5, 5, 10].map(s => s * mag).find(s => s >= step0);
  const a = Math.floor(lo / step) * step, b = Math.ceil(hi / step) * step, out = [];
  for (let v = a; v <= b + step / 2; v += step) out.push(+v.toFixed(10));
  return out;
}}
function chart(id, idx, color, area, invert) {{
  const el = document.getElementById(id);
  if (DATA.length < 2) {{ el.textContent = "Not enough trades to plot."; return; }}
  const W = 900, H = 260, L = 64, R = 16, T = 12, B = 28;
  const xs = DATA.map(d => d[0]), ys = DATA.map(d => invert ? -d[idx] : d[idx]);
  const x0 = xs[0], x1 = xs[xs.length - 1] || x0 + 1;
  const ticks = nice(Math.min(0, ...ys), Math.max(0, ...ys), 5);
  const y0 = ticks[0], y1 = ticks[ticks.length - 1];
  const X = t => L + (t - x0) / (x1 - x0 || 1) * (W - L - R);
  const Y = v => T + (y1 - v) / (y1 - y0 || 1) * (H - T - B);
  let s = `<svg viewBox="0 0 ${{W}} ${{H}}" role="img" aria-label="${{id === "eq" ? "Equity curve" : "Drawdown"}}">`;
  for (const v of ticks) s += `<line x1="${{L}}" x2="${{W - R}}" y1="${{Y(v)}}" y2="${{Y(v)}}" stroke="var(--${{v === 0 ? "axis" : "grid"}})"/>` +
    `<text x="${{L - 8}}" y="${{Y(v) + 4}}" text-anchor="end" font-size="11" fill="var(--ink2)">${{v.toLocaleString()}}</text>`;
  for (let i = 0; i <= 4; i++) {{ const t = x0 + (x1 - x0) * i / 4;
    s += `<text x="${{X(t)}}" y="${{H - 8}}" text-anchor="${{i === 0 ? "start" : i === 4 ? "end" : "middle"}}" font-size="11" fill="var(--ink2)">${{fmtT(t).slice(0, 10)}}</text>`; }}
  const pts = DATA.map((d, i) => `${{X(xs[i]).toFixed(1)}},${{Y(ys[i]).toFixed(1)}}`);
  if (area) s += `<polygon points="${{X(x0)}},${{Y(0)}} ${{pts.join(" ")}} ${{X(x1)}},${{Y(0)}}" fill="${{color}}" opacity="0.15"/>`;
  s += `<polyline points="${{pts.join(" ")}}" fill="none" stroke="${{color}}" stroke-width="2" stroke-linejoin="round"/>`;
  s += `<line class="xh" y1="${{T}}" y2="${{H - B}}" stroke="var(--axis)" visibility="hidden"/>`;
  s += `<circle class="dot" r="4" fill="${{color}}" stroke="var(--surface)" stroke-width="2" visibility="hidden"/>`;
  s += `<rect x="${{L}}" y="0" width="${{W - L - R}}" height="${{H}}" fill="transparent"/></svg><div class="tip"></div>`;
  el.innerHTML = s;
  const svg = el.querySelector("svg"), tip = el.querySelector(".tip"), xh = el.querySelector(".xh"), dot = el.querySelector(".dot");
  svg.addEventListener("mousemove", ev => {{
    const r = svg.getBoundingClientRect(), px = (ev.clientX - r.left) / r.width * W;
    let best = 0; for (let i = 1; i < xs.length; i++) if (Math.abs(X(xs[i]) - px) < Math.abs(X(xs[best]) - px)) best = i;
    const cx = X(xs[best]), cy = Y(ys[best]);
    xh.setAttribute("x1", cx); xh.setAttribute("x2", cx); xh.setAttribute("visibility", "visible");
    dot.setAttribute("cx", cx); dot.setAttribute("cy", cy); dot.setAttribute("visibility", "visible");
    const d = DATA[best];
    tip.innerHTML = `${{fmtT(d[0])}} UTC<br>trade #${{best}}<br>equity <b>${{d[1].toFixed(2)}}</b><br>drawdown ${{d[2].toFixed(2)}}`;
    tip.style.display = "block";
    const left = cx / W * r.width;
    tip.style.left = (left > r.width * 0.7 ? left - tip.offsetWidth - 12 : left + 12) + "px";
    const top = cy / H * r.height - tip.offsetHeight - 12;
    tip.style.top = (top < 0 ? cy / H * r.height + 12 : top) + "px";
  }});
  svg.addEventListener("mouseleave", () => {{ tip.style.display = "none"; xh.setAttribute("visibility", "hidden"); dot.setAttribute("visibility", "hidden"); }});
}}
chart("eq", 1, "var(--line)", false, false);
chart("dd", 2, "var(--dd)", true, true);
</script>
</body></html>
"""
