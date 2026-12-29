# Second and last round: the plan, written before testing it

All eight ideas in `PLAN.md` failed on 2020 to 2024, so 2025 and 2026 were not opened. This round was written after
seeing those failures but before running anything below. The data split and pass bars are the same, with one
change: 12 ideas have now been tried, so the whole-period t-value must reach 2.9 instead of 2.7.

**If none passes the design years, the search stops there and nothing is added to the bot.**

| # | Idea | Rule | Why it might work | Neighbours |
|---|---|---|---|---|
| 9 | Two-sided altcoin trend | The bot's BTC and ETH trend rule, long and short, on the 20 most traded altcoins, 1/20 of the risk each | Trend has the best evidence of any crypto idea. Only the long-only version was dropped before | Top 10; top 30; only lookbacks of 50 days or more |
| 10 | Altcoin season switch | Apply the trend rule to the ratio of an equal basket of top-50 altcoins to BTC and ETH. Hold the leading side, short the other, 50% each | Idea 3 lost everything in 2021's altcoin season, and seasons last for months | Top 20; top 100; BTC only |
| 11 | Trend against BTC | Trend rule on each top-20 altcoin's price in BTC, sized by the ratio's volatility, hedged with BTC | Same, coin by coin, without betting on the whole market | As 9 |
| 12 | Paid by panicked shorts | In the top 150 coins older than 30 days, buy when a day's funding is -0.3% or lower. Sell when the 3-day average rises above -0.1%. 5% each, at most 50% in total, hedged with BTC. Checked daily | Traders desperate to be short pay holders a large fee | Entry at -0.15%; entry at -0.6%; top 50 only |

That adds 4 main rules and 12 neighbours.
