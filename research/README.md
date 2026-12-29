# Strategy ideas, tested on 7 years of Binance futures

Data: daily candles and funding for every USDT perpetual, including delisted coins,
January 2020 to November 2026. Stock and commodity perps are excluded. Results start in
September 2020. Costs are 0.08% per side (fee plus slippage), and funding is included.

    python research/download.py   # several minutes, no API key needed
    python research/ideas.py
    python research/stress.py     # about two minutes

## Worth testing further

| Idea | Rule | Sharpe 2020-23 | Sharpe 2024-26 | Return/yr 2024-26 | Worst drop |
|---|---|---|---|---|---|
| Funding carry | Weekly, among the 50 most traded coins, buy the 10 with the lowest funding and short the 10 with the highest | 1.89 | 0.86 | 20% | -24% |
| Trend on BTC and ETH | Long on a new high, short on a new low, trailing stop, averaged over nine lookbacks | 0.63 | 0.63 | 9% | -24% |
| Momentum ranking | Weekly, buy the 10 strongest of the top 50 and short the 10 weakest | 0.43 | 0.44 | 11% | -40% |
| Blend of all three | Run them side by side, with no altcoin above 5% of the account | 1.54 | 1.10 | 16% | -20% |
| Holding BTC, for comparison | | 0.70 | 0.34 | 16% | -79% |

Sharpe is return divided by risk; higher is better. Returns are simple yearly averages
on capital, without extra leverage. With 0.2% cost per side and entries a day late, the
blend's 2024-26 Sharpe falls to 0.82 and momentum's to 0.22.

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

Twelve more ideas were tested as a possible fourth strategy, and none passed: see [fourth/](fourth/README.md).

## Do stops help?

Blend, with stops checked against each day's high and low, 1% extra slippage on every stop, and the
coin left out until the next weekly rebalance. This was also an exploratory run, made before the 5% cap per
altcoin was added.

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

## Stress tests

`python research/stress.py` tries to break the portfolio. It follows the bot's own trading rules day by day on a
5,000 USDT account: whole order steps, smallest order sizes, the 20% drift band and the stop on shorts. No setting was
changed to improve a result.

| Test | Result |
|---|---|
| Bot rules on 5,000 USDT, compared with the plain backtest | Sharpe since 2024 1.29 against 1.13, worst drop -19% against -20% |
| Costs of 0.2% a side instead of 0.08% | Sharpe since 2024 1.02, worst drop -22%, 2023 loses money |
| Costs of 0.3% a side, plain backtest | Sharpe since 2024 0.66; momentum earns nothing |
| Entering one or two days late | Almost no change for the blend (1.10 and 1.17); trend falls from 0.63 to 0.39 |
| A random quarter of all coins missing, 40 tries | Sharpe since 2024: middle 0.91, nine in ten between about 0.6 and 1.2, worst 0.36 |
| Worst month / longest wait for a new high | -6.0% / 618 days; 44% of months lose |
| 5,000 shuffled years built from 2024-26 | 13% lose money. If the true return is half of the backtest's, 32% do |
| Most violent 12 days, in 5-minute steps | Lowest point -6.2%, so the 8% daily limit never fired |

**Jumps in shorted coins.** Since 2024, shorted coins rose 50% or more within a day 91 times and doubled 19 times. The
worst day was still about -4%, because the typical largest short is 2.9% of the account. The danger is a price that
skips past the stop: if stops fill 30% worse than their trigger, the Sharpe since 2024 falls from 1.29 to 0.41.

**Order sizes.** About 34 of 44 positions fit on 5,000 USDT if the smallest order is 20 USDT, and 42 if it is 5. The
results are the same either way. Below about 2,000 USDT too many positions are dropped. These minimums are assumptions,
because Binance's rule list was not reachable; order steps were read from the volume data.

**Funding carry depends on the choice of 50 coins.** Its Sharpe since 2024 is 0.88 with 20, 30 or 50 coins, 0.20 with 80 and
-0.18 with 120. Across 17 neighbouring rules the middle is 0.73, so expect less than the published 0.88.

**Does each strategy earn its place?** "Adds" is the yearly return that the other two do not explain. A t-value
under 2 can easily be luck.

| Strategy | Adds a year, 2020-26 | t-value | Adds with 0.2% cost and a day late | t-value |
|---|---|---|---|---|
| Funding carry | 9.5% | 3.3 | 7.0% | 2.5 |
| Trend on BTC and ETH | 6.9% | 1.5 | 5.0% | 1.1 |
| Momentum ranking | 1.7% | 0.75 | 0.7% | 0.3 |

Momentum ranking has not earned its place. Without it the Sharpe since 2024 goes from 1.29 to 1.17 and the worst drop
from -18.7% to -19.4%, which is well within luck, and the account holds 29 coins instead of 39. The suggested mix is
carry and trend at their present shares, with momentum's share left in cash. Trend is not proven either, and it
makes up 54% of the risk, but it is the only part that does not rank altcoins.

**Two faults in the ranking code.** A coin whose price is frozen has zero volatility, which wiped out one side of the ranking
in December 2022 and left carry 17.5% of the account net long for two weeks. Many coins also share exactly the
same default funding rate, and such ties can leave only one or two coins to short: BIGTIME reached 11% of the account in
January 2024. Leaving out frozen coins and capping each altcoin at 5% changes the results very little.
Both are now in the bot. The stress results on this page were measured before that.

**Coins that stopped trading.** Binance's files repeat the last price after a coin stops, and sometimes reuse its symbol
for a new contract. No held coin booked a fake jump from this, but the ranking kept some dead coins. Removing those days
raises the Sharpe since 2024 from 1.29 to 1.44 for all three, and from 1.17 to 1.30 without momentum. The tables above keep
the dead days, so they are slightly low. Momentum still adds only 1.8% a year, with a t-value of 0.83.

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
