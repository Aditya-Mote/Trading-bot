"""Compare strategy ideas on daily data, after fees, slippage and funding.

    python research/download.py
    python research/ideas.py

Signals use data up to a day's close and the position earns the following day's
return. Results are split into 2020-2023 and 2024 onward.
"""
import pathlib
import sys

import pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
from bot.signals import Market, blend, carry, momentum, trend  # noqa: E402

PANEL = pathlib.Path(__file__).parent / "data" / "panel.pkl"
NOT_COINS = ["USDCUSDT", "BUSDUSDT", "TUSDUSDT", "FDUSDUSDT", "USDEUSDT",
             "BTCDOMUSDT", "DEFIUSDT", "FOOTBALLUSDT", "BLUEBIRDUSDT", "ALLUSDT"]
COST = 0.0008            # per side: 0.05% taker fee + 0.03% slippage
START = "2020-09"


def load_market():
    panel = pd.read_pickle(PANEL)
    drop = set(NOT_COINS) | set(panel["non_crypto"])
    close = panel["close"].drop(columns=drop, errors="ignore")
    return Market(close, panel["volume"][close.columns], panel["funding"][close.columns])


def run(market, weights, cost=COST, delay=0):
    """Daily strategy returns after costs. Weights are fractions of capital."""
    weights = weights.shift(delay).reindex_like(market.close).fillna(0)
    weights = weights.where(market.close.notna(), 0)
    held = weights.shift(1).fillna(0)
    traded = (weights - held).abs().sum(axis=1).shift(1).fillna(0)
    price = (held * market.returns.fillna(0)).sum(axis=1)
    funding = (held * market.funding).sum(axis=1)   # longs pay positive funding
    return (price - funding - traded * cost)[START:]


def sharpe(returns):
    return returns.mean() / returns.std() * 365 ** 0.5


def summarise(returns):
    recent = returns["2024":]
    equity = (1 + returns).cumprod()
    return {"sharpe 20-23": sharpe(returns[:"2023"]), "sharpe 24+": sharpe(recent),
            "%/yr 24+": recent.mean() * 36500,
            "worst drop %": (equity / equity.cummax() - 1).min() * 100}


def main():
    market = load_market()
    hold = market.close[["BTCUSDT"]].notna().astype(float)
    t, c, m = trend(market), carry(market), momentum(market)
    everything = blend(market)
    results = {
        "Hold BTC": run(market, hold),
        "Trend BTC+ETH": run(market, t),
        "Funding carry": run(market, c),
        "Funding carry, stressed": run(market, c, cost=0.002, delay=1),
        "Momentum ranking": run(market, m),
        "Momentum, stressed": run(market, m, cost=0.002, delay=1),
        "Blend of three": run(market, everything),
        "Blend, stressed": run(market, everything, cost=0.002, delay=1),
    }
    table = pd.DataFrame({k: summarise(v) for k, v in results.items()}).T
    print("Stressed = 0.2% cost per side and entering a day late\n")
    print(table.round(2).to_string())
    yearly = pd.DataFrame({k: v.groupby(v.index.year).sum() * 100
                           for k, v in results.items()}).T
    print("\nReturn by year, % of capital, not compounded\n")
    print(yearly.round(0).astype(int).to_string())


if __name__ == "__main__":
    main()
