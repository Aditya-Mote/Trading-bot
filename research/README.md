# Strategy ideas, tested on 7 years of Binance futures

Data: daily candles and funding for every USDT perpetual, including delisted coins,
January 2020 to November 2026. Stock and commodity perps are excluded. Results start in
September 2020. Costs are 0.08% per side (fee plus slippage), and funding is included.

    python research/download.py   # several minutes, no API key needed
    python research/ideas.py

## Worth testing further

| Idea | Rule | Sharpe 2020-23 | Sharpe 2024-26 | Return/yr 2024-26 | Worst drop |
|---|---|---|---|---|---|
| Funding carry | Weekly, among the 50 most traded coins, buy the 10 with the lowest funding and short the 10 with the highest | 1.85 | 0.88 | 20% | -24% |
| Trend on BTC and ETH | Long on a new high, short on a new low, trailing stop, averaged over nine lookbacks | 0.63 | 0.63 | 9% | -24% |
| Momentum ranking | Weekly, buy the 10 strongest of the top 50 and short the 10 weakest | 0.41 | 0.43 | 10% | -40% |
| Blend of all three | Run them side by side | 1.54 | 1.13 | 17% | -20% |
| Holding BTC, for comparison | | 0.70 | 0.34 | 16% | -79% |

Sharpe is return divided by risk; higher is better. Returns are simple yearly averages
on capital, without extra leverage. With 0.2% cost per side and entries a day late, the
blend's 2024-26 Sharpe falls to 0.85 and momentum's to 0.22.

The blend is built as a demo bot: see `bot/portfolio.py` and the main README. The bot and
this backtest share the same signal code, `bot/signals.py`. The first version of these
numbers let a few delisted coins keep an old position; fixing that moved momentum's worst
drop from -35% to -40% and changed the blend very little.

## Tested and dropped

These came from exploratory runs that `ideas.py` does not reproduce.

| Idea | Result |
|---|---|
| Buy BTC at 22:00 UTC, sell two hours later | At most 0.07% a trade before costs in any year, against about 0.16% of costs |
| Buy yesterday's losers, short the winners | Sharpe -0.78, and traded far too often |
| Pairs trading against BTC (8 coins) | Lost 2020-23, small gain since; -0.28 overall |
| Hold spot and short the perp to collect funding | BTC paid 30.6% in 2021, 5.1% in 2025 and 3.4% in 2026, before costs |
| Long-only trend on the top 20 coins | Sharpe 0.92 to 2023, 0.15 since |
| Buy sharp dips in an uptrend (top 20) | Sharpe about 0.5, but it earned under 2% a year at the size tested |

## Do stops help?

Blend, with stops checked against each day's high and low, 1% extra slippage on every stop, and the
coin left out until the next weekly rebalance. This was also an exploratory run.

| Stop | Sharpe 2020-23 | Sharpe 2024-26 | Return/yr 2024-26 | Worst drop |
|---|---|---|---|---|
| None | 1.54 | 1.13 | 17% | -20% |
| 10% on every coin | 0.23 | -0.03 | -1% | -49% |
| 20% on every coin | 0.66 | 0.52 | 8% | -31% |
| 50% on every coin | 1.20 | 1.05 | 16% | -20% |
| 50% on shorts only (used by the bot) | 1.42 | 1.13 | 17% | -20% |

Tight stops sell coins that then recover, so they made both the return and the worst drop worse. The stop on shorts
is insurance against a coin that multiplies in price, since a short has no upper limit on its loss. If stops fill 10%
worse than their trigger, it costs about 3 points of return a year.

## Limits

- About 50 variants were tried, so the best numbers are partly luck. The lookbacks were
  averaged rather than picked, but the choice of ideas was made after seeing both periods.
- The carry Sharpe's 90% range is roughly 0.6 to 1.9.
- Since 2024 all of the carry profit came from funding. Without it the trades lost money.
- Funding carry holds about 20 coins at once. A sudden jump in one shorted coin hurts:
  the worst single day was -5.4%.
- Fills are assumed at the daily close. Intraday liquidation and the bot's loss limits are not modelled, so this
  says nothing about high leverage.

## Published evidence

- [Alpha Research, paper 2](https://bryanvine.github.io/alpha-research/paper2.html):
  funding ranking on 30 Binance perps, out-of-sample Sharpe about 0.4 after costs. The
  spot-against-perp version no longer pays.
- [Catching Crypto Trends](https://abarbon.com/papers/catching-crypto-trends): the
  multi-lookback trend method, Sharpe above 1.5 after fees on the top 20 coins since
  2015. The long-only version did much worse here after 2023.
- [Time-series and cross-sectional momentum](https://acfr.aut.ac.nz/__data/assets/pdf_file/0009/918729/Time_Series_and_Cross_Sectional_Momentum_in_the_Cryptocurrency_Market_with_IA.pdf):
  strong evidence for trend, weak evidence for ranking coins.
- [Intraday seasonality in Bitcoin](https://quantpedia.com/strategies/intraday-seasonality-in-bitcoin):
  source of the 22:00 UTC idea; its backtest ends in 2021 and reports no costs.
