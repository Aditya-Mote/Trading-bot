# Fourth strategy: the plan, written before any test

Committed before any of these rules was run. Results go in `README.md`, and this file stays as it is.

## Data split

- **Design:** September 2020 to December 2024. The two position-data ideas start in January 2022, because Binance's
  files begin in December 2021.
- **Held back:** January 2025 to November 2026, opened once, for at most two ideas.

How far the held-back stretch can be trusted: nothing here was fitted to it, but it is not fully blind. Earlier research
in this project used the same years for other strategies. While looking for ideas, a news headline also
said that Binance's 2025 listings fell 71% on average, which favours idea 1 in 2025. For idea 1, 2026 counts for more.

## The ideas

All are weekly (decided at Monday's close) unless noted, hold 50% of capital long and 50% short, and use the bot's
universe of the 50 most traded coins unless noted. Days after a coin stopped trading are removed.

| # | Idea | Rule | Why it might work | Neighbours |
|---|---|---|---|---|
| 1 | Fade new listings | Short every coin whose contract is 30 to 180 days old and in the top 150 by volume, equal money, at most 10% each. Long BTC and ETH for the same amount | Launch hype fades while insiders' locked tokens are released | Age 30-90, 30-365, 90-365; hedge with the older top-50 coins instead |
| 2 | Lottery fade | Short the 10 coins with the highest average of their five best days in the last 30, long the 10 lowest | People overpay for coins that might explode | 1 or 3 best days; 60-day window; plain volatility |
| 3 | Altcoin bleed | Long BTC and ETH, short all other top-50 coins equally | Altcoins keep issuing tokens and few last | Top 30; top 100; BTC only |
| 4 | Fade the crowd | Short the 10 coins with the most accounts long per account short, long the 10 with the fewest | Small accounts tend to be late and wrong | 5 or 15 coins a side; 4-week average |
| 5 | Follow the big accounts | Rank by top traders' position ratio divided by the crowd's account ratio. Long the highest 10, short the lowest | Large accounts may know more | Same as 4 |
| 6 | Crowded leverage | Short the 10 coins whose open positions, in coins, grew most in four weeks, long the 10 with the least growth | Borrowed money that rushed in must come out | 5 or 15 a side; 8-week growth |
| 7 | Weekend fade | At Sunday's close, trade against each coin's move since Friday's close, in the 10 most traded coins. Hold one day | Weekend markets are thin, so moves overshoot | Top 5; top 20; hold two days |
| 8 | Market mood | Long BTC and ETH when the 7-day average funding of the top 50 is low against its last year, short when high, sized by volatility like the trend part | Expensive funding means too many borrowed longs | 3 and 14 days; 180-day comparison |

That is 8 main rules and 27 neighbours, 35 variants. Neighbours show whether a result is a fluke. They are never picked instead of the main rule.

## Passing the design years

All of these, after fees, slippage and funding:

1. Sharpe at least 0.7 at 0.08% cost per side.
2. Added return, meaning what BTC and the bot's three strategies do not explain, with a t-value of at least 2.
3. Still positive at 0.2% cost per side and entering a day late.
4. Positive in at least three quarters of the full calendar years.
5. Middle Sharpe of its neighbours at least 0.5.

If more than two pass, the two with the highest added t-value go on.

## Passing the held-back years

1. Sharpe at least 0.5 at 0.08% cost.
2. Positive at 0.2% cost and a day late.
3. Added return positive with a t-value of at least 1.
4. Positive in both 2025 and 2026.
5. Added t-value over the whole period at least 2.7, the usual 5% bar corrected for eight ideas.
6. Added to the bot's mix at a quarter of capital, it raises the held-back Sharpe without a deeper worst drop.

Anything that misses one is reported as not passed.
