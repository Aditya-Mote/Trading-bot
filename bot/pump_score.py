"""The pump watcher's scoreboard: how often each way of picking wins, and how often it must."""

from .pump_rules import AT_ONCE, MAIN, NEAR, planned_break_even
from .pump_store import NO, OWN, YES, Store

# Share won by the same rule in 2020-24 (research/reversal, coins up 50%).
BACKTEST = {AT_ONCE: 68, "1h": 60, "1h+15m": 61, "2h": 67, "2h+15m": 61, "4h": 69, "4h+15m": 67}
NAMES = {AT_ONCE: "Short the pump at once"} | {
    f"{size}{late}": f"{size} red candle{', then 15m' if late else ''}"
    for size in ("1h", "2h", "4h") for late in ("", "+15m")}
ENOUGH = 10      # wins and losses needed before the break-even rate comes from the trades


def likely_range(won: int, count: int) -> tuple[float, float]:
    """95% (Wilson) range for the true win rate."""
    z, share = 1.96, won / count
    middle = share + z * z / (2 * count)
    spread = z * (share * (1 - share) / count + z * z / (4 * count * count)) ** 0.5
    return tuple((middle + side * spread) / (1 + z * z / count) for side in (-1, 1))


def summary(profits: list[float]) -> dict:
    wins, losses = [p for p in profits if p > 0], [-p for p in profits if p <= 0]
    needed = planned_break_even()
    if min(len(wins), len(losses)) >= ENOUGH:
        win, loss = sum(wins) / len(wins), sum(losses) / len(losses)
        needed = loss / (loss + win)
    low, high = likely_range(len(wins), len(profits)) if profits else (0, 1)
    return {"count": len(profits), "won": len(wins), "needed": needed, "low": low, "high": high,
            "average": sum(profits) / len(profits) if profits else None}


def line(name: str, profits: list[float], extra: str = "") -> str:
    s = summary(profits)
    if not s["count"]:
        return f"  {name:<27}{0:>6}{'-':>7}{s['needed']:>8.0%}{'-':>13}{'-':>10}{extra}"
    likely = f"{s['low']:.0%}-{s['high']:.0%}"
    return (f"  {name:<27}{s['count']:>6}{s['won'] / s['count']:>7.0%}{s['needed']:>8.0%}"
            f"{likely:>13}{s['average']:>+10.1%}{extra}")


def verdict(profits: list[float]) -> str:
    s = summary(profits)
    if s["low"] > s["needed"]:
        return "wins more often than it needs to so far, beyond what luck explains."
    if s["high"] < s["needed"]:
        return "wins too rarely to pay for its losses and costs."
    return "too few trades to tell skill from luck."


def scoreboard(store: Store) -> str:
    ended = store.all("SELECT * FROM trades WHERE profit IS NOT NULL")
    open_count = store.one("SELECT COUNT(*) n FROM trades WHERE profit IS NULL")["n"]
    pumps = store.one("SELECT COUNT(DISTINCT pump_id) n FROM trades")["n"]

    def profits(rule, keep=lambda t: True):
        return [t["profit"] for t in ended if t["rule"] == rule and keep(t)]

    header = f"{'Trades':>6}{'Won':>7}{'Needs':>8}{'Likely range':>13}{'Average':>10}"
    out = [f"PUMP WATCHER SCOREBOARD   Pumps: {pumps}. Pretend trades ended: "
           f"{len(ended)}, open: {open_count}", "",
           f"  {'Fixed rules':<27}{header}   2020-24"]
    for rule, name in NAMES.items():
        out.append(line(name + (" *" if rule == MAIN else ""), profits(rule),
                        f"{BACKTEST[rule]:>9}%"))
    out.append(f"  * the main rule: {verdict(profits(MAIN))}")

    main = {t["pump_id"] for t in ended if t["rule"] == MAIN}
    yours = {t["pump_id"]: t["rule"] for t in ended if t["rule"] in (YES, NO)}
    out += ["", f"  {'Your eye':<27}{header}",
            line("You said yes", profits(YES)),
            line("You said no", profits(NO)),
            line("Your own picks", profits(OWN)),
            line("Main rule, your yes coins",
                 profits(MAIN, lambda t: yours.get(t["pump_id"]) == YES)),
            f"  Your yes trades: {verdict(profits(YES))}"]
    if main:
        out += ["", f"  {'Main rule, split':<27}{header}",
                line(f"More sells than buys ({NEAR}%)",
                     profits(MAIN, lambda t: (t["sells_to_buys"] or 0) > 1)),
                line(f"More buys than sells ({NEAR}%)",
                     profits(MAIN, lambda t: t["sells_to_buys"] and t["sells_to_buys"] <= 1)),
                line("Had risen 100% or more", profits(MAIN, lambda t: t["rise"] >= 1)),
                line("Had risen less than 100%", profits(MAIN, lambda t: t["rise"] < 1))]
    out += ["",
            "  Needs: share of trades that must win to break even after costs.",
            "  Likely range: where the true win rate probably lies. More trades narrow it.",
            "  Average: result per trade as a share of the money put in, at 5x.",
            "  A no is scored as if you had shorted, so you want its win rate to be low."]
    return "\n".join(out)
