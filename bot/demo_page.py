"""The HTML page of the demo report. One file, no internet needed to view it."""

import html
import json
from pathlib import Path

from .demo_report import Report, caution, compound, headline, percent
from .safety import MAX_DROP

ICONS = {"ok": ("✓", "OK"), "warn": ("!", "Look at this"), "bad": ("✕", "Act on this"),
         "info": ("i", "Note")}
DAY_NAMES = {"on time": "On time", "late": "Late", "missed": "Missed", "started": "Started",
             "due": "Due soon"}


def money(x: float) -> str:
    return f"{x:+,.2f}".replace("-", "\N{MINUS SIGN}") if abs(x) >= 0.005 else "0.00"


def _tile(label: str, value: str, sub: str) -> str:
    return (f'<div class="tile"><div class="lbl">{html.escape(label)}</div><div class="val">'
            f'{html.escape(value)}</div><div class="sub">{html.escape(sub)}</div></div>')


def _row(cells, tag="td", css="") -> str:
    return (f'<tr{css}>' + "".join(f"<{tag}>{html.escape(str(c))}</{tag}>" for c in cells)
            + "</tr>")


def write_page(path: Path, r: Report) -> None:
    n = len(r.days)
    demo = compound(r.days["demo"]) if n else 0.0
    expected = compound(r.days["backtest"]) if n else 0.0
    c = r.costs
    due = len(r.runs) - 1 - (r.runs == "due").sum()
    done = r.runs.isin(["on time", "late"]).sum()
    tiles = "".join([
        _tile("Demo result", percent(demo) if n else "Not yet",
              f"over {n} full days" if n else "needs one full day"),
        _tile("Backtest, same days", percent(expected) if n else "Not yet",
              f"demo is {percent(demo - expected)} apart" if n else ""),
        _tile("Balance", f"{r.equity:,.2f} USDT", f"{percent(r.today)} so far today"),
        _tile("Below its best", percent(r.drop, 1),
              f"lowest {percent(r.worst_drop, 1)}, bot stops at \N{MINUS SIGN}{MAX_DROP:.0%}"),
        _tile("Shorts with a stop", f"{r.stops['shorts'] - len(r.stops['missing'] + r.stops['wrong'])}"
              f" of {r.stops['shorts']}", "checked on Binance just now"),
        _tile("Daily runs done", f"{done} of {due}", "since the day after the start"),
    ])
    checks = "".join(
        f'<li class="{k.level}"><span class="icon" aria-hidden="true">{ICONS[k.level][0]}</span>'
        f'<div><b>{html.escape(k.title)}</b> <span class="state">{ICONS[k.level][1]}</span>'
        f'<br>{html.escape(k.text)}</div></li>' for k in r.checks)

    strategies = "".join(_row([s["name"], money(s["demo"]), money(s["backtest"]),
                               money(s["demo"] - s["backtest"])]) for s in r.strategies)
    totals = [sum(s[k] for s in r.strategies) for k in ("demo", "backtest")]
    strategies += _row(["Total", money(totals[0]), money(totals[1]),
                        money(totals[0] - totals[1])], css=' class="total"')

    def share(x):
        return "no data" if x is None else percent(x, 3)

    costs = "".join([
        _row(["Fees, per trade", f"{c['fee_rate']:.3%}", "0.050%"]),
        _row(["Slippage: fills worse than the mark price, per trade", share(c["slippage"]),
              "+0.030%"]),
        _row(["Price move between midnight UTC and the fill, per trade", share(c["drift"]),
              "0.000%"]),
        _row(["Funding received (+) or paid (\N{MINUS SIGN}), of the account",
              percent(c["funding_demo"]), percent(c["funding_backtest"])]),
    ])
    if c["odd"]:
        costs += _row(["Fills over 1% from the mark price, total effect in USDT",
                       money(sum(c["odd"].values())), "none"])
    daily = "".join(_row([
        f"{d:%d %b %Y}", DAY_NAMES[r.runs[d]], f"{row['balance']:,.2f}", percent(row["demo"]),
        percent(row["backtest"]), percent(row["demo"] - row["backtest"])])
        for d, row in r.days[::-1].iterrows())
    css = {k: k.replace(" ", "-") for k in DAY_NAMES}
    strip = "".join(f'<span class="day {css[s]}" tabindex="0" title="{d:%d %b}: '
                    f'{DAY_NAMES[s]}"></span>' for d, s in r.runs.items())
    kinds = [k for k in ("started", "on time", "late", "missed", "due") if (r.runs == k).any()]
    strip_key = "".join(f'<span><i class="day {css[k]}"></i>{DAY_NAMES[k]} '
                        f'({(r.runs == k).sum()})</span>' for k in kinds)
    problems = ("<ul class='log'>" + "".join(f"<li>{html.escape(p)}</li>" for p in r.problems[-10:])
                + "</ul>") if r.problems else "<p>None since the start.</p>"

    lines = {"demo": (1 + r.days["demo"]).cumprod() - 1,
             "backtest": (1 + r.days["backtest"]).cumprod() - 1}
    growth = 1 + lines["demo"]
    points = [["Start", 0, 0, 0]] + [
        [f"{d:%d %b}", round(100 * lines["demo"][d], 3), round(100 * lines["backtest"][d], 3),
         round(100 * (growth[d] / max(1, growth[:d].max()) - 1), 3)] for d in r.days.index]

    page = _PAGE
    for key, value in {
        "banner": '<div class="banner">MADE-UP DATA. This is an example of the report, not your '
                  'account.</div>' if r.sample else "",
        "headline": html.escape(headline(r)), "caution": html.escape(caution(r)),
        "period": f"Started {r.start:%d %b %Y}. Read {r.now:%d %b %Y, %H:%M} UTC. All days are UTC "
                  f"days. The start day ({percent(r.start_day)}) is not compared.",
        "tiles": tiles, "checks": checks, "strategies": strategies, "costs": costs,
        "traded": f"{c['value']:,.0f}", "fees": f"{c['fees']:,.2f}", "daily": daily,
        "strip": strip, "strip_key": strip_key, "problems": problems,
        "problem_count": str(len(r.problems)), "data": json.dumps(points),
    }.items():
        page = page.replace("{{" + key + "}}", value)
    path.write_text(page, encoding="utf-8")


_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Demo run report</title>
<style>
:root { color-scheme: light; --bg:#f9f9f9; --surface:#fff; --ink:#191919; --ink2:#666;
  --grid:#e7e7e7; --axis:#c2c2c2; --demo:#257de0; --backtest:#f47230;
  --good:#0aac23; --warn:#fbb315; --bad:#dc3c3d; --idle:#c2c2c2; }
@media (prefers-color-scheme: dark) { :root { color-scheme: dark; --bg:#0b0b0b; --surface:#191919;
  --ink:#efefef; --ink2:#9c9c9c; --grid:#303030; --axis:#474747; --demo:#338ced;
  --backtest:#e76624; --idle:#5a5a5a; } }
* { box-sizing: border-box; }
body { margin:0 auto; max-width:1000px; padding:24px 16px 48px; background:var(--bg);
  color:var(--ink); font:15px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
h1 { font-size:22px; line-height:1.3; margin:4px 0; text-wrap:balance; }
h2 { font-size:16px; margin:32px 0 8px; }
p { margin:8px 0; max-width:75ch; } .muted { color:var(--ink2); font-size:13px; }
.banner { background:var(--warn); color:#191919; font-weight:600; padding:10px 14px;
  border-radius:8px; margin-bottom:16px; }
.tiles { display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:12px;
  margin-top:16px; }
.tile, .card { background:var(--surface); border:1px solid var(--grid); border-radius:8px;
  padding:12px 14px; }
.lbl, .sub { color:var(--ink2); font-size:13px; } .val { font-size:21px; font-weight:600; }
.checks { list-style:none; margin:0; padding:0; display:grid; gap:8px; }
.checks li { display:flex; gap:12px; background:var(--surface); border:1px solid var(--grid);
  border-radius:8px; padding:10px 14px; }
.icon { flex:none; width:22px; height:22px; border-radius:50%; text-align:center; font-weight:700;
  font-size:13px; line-height:22px; background:var(--idle); color:#191919; }
.ok .icon { background:var(--good); } .warn .icon { background:var(--warn); }
.bad .icon { background:var(--bad); color:#fff; }
.state { color:var(--ink2); font-size:13px; margin-left:6px; }
.key { display:flex; flex-wrap:wrap; gap:6px 18px; font-size:13px; color:var(--ink2);
  margin-bottom:8px; }
.key span { display:inline-flex; align-items:center; gap:6px; }
.key .line { width:18px; height:0; border-top:2px solid; }
.chart { position:relative; } svg { display:block; width:100%; height:auto; }
svg text { font-size:12px; fill:var(--ink2); }
.tip { position:absolute; pointer-events:none; background:var(--surface); border:1px solid
  var(--axis); border-radius:6px; padding:6px 10px; font-size:13px; display:none;
  white-space:nowrap; }
.strip { display:flex; flex-wrap:wrap; gap:3px; margin-bottom:10px; }
.day { width:16px; height:16px; border-radius:3px; background:var(--idle);
  display:inline-block; }
.day.on-time { background:var(--good); } .day.late { background:var(--warn); }
.day.missed { background:var(--bad); }
.scroll { overflow:auto; max-height:460px; }
table { border-collapse:collapse; width:100%; font-variant-numeric:tabular-nums; font-size:14px; }
th, td { text-align:right; padding:6px 8px; border-bottom:1px solid var(--grid);
  white-space:nowrap; }
th:first-child, td:first-child { text-align:left; white-space:normal; }
th { color:var(--ink2); font-weight:500; } tr.total td { font-weight:600; }
.days td:first-child { white-space:nowrap; }
.log { font:12px/1.5 ui-monospace, Consolas, monospace; padding-left:18px; margin:8px 0;
  overflow-wrap:anywhere; }
</style></head><body>
{{banner}}
<h1>{{headline}}</h1>
<div class="muted">{{period}}</div>
<p>{{caution}}</p>
<div class="tiles">{{tiles}}</div>

<h2>Is the bot working as designed?</h2>
<ul class="checks">{{checks}}</ul>

<h2>Result since the start, demo and backtest</h2>
<div class="card"><div class="key"><span><i class="line" style="border-color:var(--demo)"></i>Demo
account</span><span><i class="line" style="border-color:var(--backtest)"></i>Backtest</span></div>
<div class="chart" id="result"></div></div>

<h2>Demo account: how far below its best</h2>
<div class="card"><div class="chart" id="drop"></div></div>

<h2>Where the result came from (USDT)</h2>
<div class="card scroll"><table><thead><tr><th>Part</th><th>Demo</th><th>Backtest</th>
<th>Difference</th></tr></thead><tbody>{{strategies}}</tbody></table></div>
<p class="muted">The strategies can hold the same coin, and Binance only sees the sum. So the split
is an estimate: each strategy is credited with the position it asked for, before fees. "Everything
else" is what that leaves over, such as slippage, rounding, the 5% cap per coin, stopped shorts and
missed days. It covers full days only, and the totals are exact.</p>

<h2>Costs against the backtest's assumptions</h2>
<div class="card scroll"><table><thead><tr><th></th><th>Demo</th><th>Backtest</th></tr></thead>
<tbody>{{costs}}</tbody></table></div>
<p class="muted">{{traded}} USDT traded since the start, {{fees}} USDT paid in fees. Demo fills and
demo funding can differ from the real market, so real costs may be higher.</p>

<h2>Daily runs</h2>
<div class="card"><div class="strip">{{strip}}</div><div class="key">{{strip_key}}</div></div>

<h2>Warnings the bot logged ({{problem_count}})</h2>
<div class="card">{{problems}}<div class="muted">The latest 10, in this PC's own time. All of them
are in portfolio.log.</div></div>

<h2>Day by day</h2>
<div class="card scroll"><table class="days"><thead><tr><th>Day</th><th>Run</th><th>Balance</th><th>Demo</th>
<th>Backtest</th><th>Difference</th></tr></thead><tbody>{{daily}}</tbody></table></div>

<script>
const DATA = {{data}};
const show = v => (v < 0 ? "\\u2212" : v > 0 ? "+" : "") + Math.abs(v).toFixed(2) + "%";
function ticks(lo, hi) {
  const raw = (hi - lo || 1) / 4, mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 5, 10].map(s => s * mag).find(s => s >= raw), out = [];
  for (let v = Math.floor(lo / step + 1e-9) * step; v < hi + step - 1e-9; v += step)
    out.push(+v.toFixed(6));
  return out;
}
function chart(id, series) {
  const el = document.getElementById(id);
  if (DATA.length < 3) { el.textContent = "The chart appears after two full days."; return; }
  const W = Math.max(320, el.clientWidth), H = 260, L = 52, R = 14, T = 10, B = 26;
  const all = series.flatMap(s => DATA.map(d => d[s.column]));
  const ys = ticks(Math.min(0, ...all), Math.max(0, ...all)), y0 = ys[0], y1 = ys.at(-1);
  const X = i => L + i / (DATA.length - 1) * (W - L - R);
  const Y = v => T + (y1 - v) / (y1 - y0) * (H - T - B);
  let s = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="${series.map(x => x.name).join(" and ")}, percent by day">`;
  for (const v of ys) s += `<line x1="${L}" x2="${W - R}" y1="${Y(v)}" y2="${Y(v)}" stroke="var(--${v ? "grid" : "axis"})"/>` +
    `<text x="${L - 8}" y="${Y(v) + 4}" text-anchor="end">${v < 0 ? "\\u2212" : ""}${Math.abs(v)}%</text>`;
  const labels = Math.min(W < 500 ? 3 : 6, DATA.length);
  for (let k = 0; k < labels; k++) {
    const i = Math.round(k * (DATA.length - 1) / (labels - 1));
    s += `<text x="${X(i)}" y="${H - 6}" text-anchor="${k === 0 ? "start" : k === labels - 1 ? "end" : "middle"}">${DATA[i][0]}</text>`;
  }
  s += `<line class="cross" y1="${T}" y2="${H - B}" stroke="var(--axis)" visibility="hidden"/>`;
  for (const x of series) {
    const line = DATA.map((d, i) => `${X(i).toFixed(1)},${Y(d[x.column]).toFixed(1)}`).join(" ");
    if (x.area) s += `<polygon points="${X(0)},${Y(0)} ${line} ${X(DATA.length - 1)},${Y(0)}" fill="${x.color}" opacity="0.1"/>`;
    s += `<polyline points="${line}" fill="none" stroke="${x.color}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`;
  }
  for (const x of series) s += `<circle r="4" fill="${x.color}" stroke="var(--surface)" stroke-width="2" visibility="hidden"/>`;
  el.innerHTML = s + `</svg><div class="tip"></div>`;
  const svg = el.querySelector("svg"), tip = el.querySelector(".tip"), cross = el.querySelector(".cross");
  const dots = [...el.querySelectorAll("circle")];
  svg.addEventListener("pointermove", e => {
    const box = svg.getBoundingClientRect(), px = (e.clientX - box.left) / box.width * W;
    const i = Math.max(0, Math.min(DATA.length - 1, Math.round((px - L) / (W - L - R) * (DATA.length - 1))));
    cross.setAttribute("x1", X(i)); cross.setAttribute("x2", X(i)); cross.setAttribute("visibility", "visible");
    dots.forEach((dot, k) => { dot.setAttribute("cx", X(i)); dot.setAttribute("cy", Y(DATA[i][series[k].column]));
      dot.setAttribute("visibility", "visible"); });
    tip.innerHTML = DATA[i][0] + series.map(x => `<br><b>${show(DATA[i][x.column])}</b> ${x.name}`).join("");
    tip.style.display = "block"; tip.style.top = "8px";
    const left = X(i) / W * box.width;
    tip.style.left = (left > box.width / 2 ? left - tip.offsetWidth - 12 : left + 12) + "px";
  });
  svg.addEventListener("pointerleave", () => { tip.style.display = "none";
    [cross, ...dots].forEach(x => x.setAttribute("visibility", "hidden")); });
}
function draw() {
  chart("result", [{ name: "backtest", column: 2, color: "var(--backtest)" },
                   { name: "demo", column: 1, color: "var(--demo)" }]);
  chart("drop", [{ name: "below its best", column: 3, color: "var(--demo)", area: true }]);
}
draw();
addEventListener("resize", draw);
</script>
</body></html>
"""
