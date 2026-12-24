# Short the pump after it turns: the plan, written before any test

Committed before any rule here was run. Results go in `README.md`, and this file stays as it is. It was changed once,
still before any run, when the user narrowed the target to 2 to 4% and said a stop loss is always used.

## The idea

A coin has roughly doubled in a day. Wait until it stops rising and prints a clear red candle on the 1h, 2h or 4h
chart, then use the 15-minute chart to enter a small 5x short and take a quick profit of 10 to 20% of the money put
in, which is a 2 to 4% fall in price. Sell orders piled up near the price, with buy orders only far below, should
make a fall more likely.

## The rules

- **Pump:** the price is up at least X against 24 hours earlier. One trade per pump, and a new pump counts after 3 days.
- **Red candle:** a 1h, 2h or 4h candle that closes below its open and below the previous candle's low, within 48 hours
  of the pump, while the price still holds at least half of the pump's rise. "Big" also needs a fall of 5% from open to
  close.
- **15-minute entry:** within 4 hours of that candle, the first red 15-minute candle closing below the previous one's
  low. Cancelled if the price makes a new high first. Compared with entering as soon as the red candle closes.
- **Exit:** at the profit target, the stop, liquidation, or after 24 hours.
- **5x leverage:** liquidated once the price is 17.5% above entry, losing all the money put in.

Main rule: X = 100%, 1h red candle, 15-minute entry, 4% target, stop 8% above entry.

| Setting | Values |
|---|---|
| Pump X | 50%, 70%, 100% |
| Red candle | 1h, 2h, 4h; clear or big |
| Entry | at once, or 15-minute |
| Target | 2%, 3%, 4% |
| Stop | 4% or 8% above entry, 1% above the pump's high; none (liquidation only) as a comparison that cannot be chosen |

That is 432 combinations, 324 of them with a stop. The same pumps are also shorted the moment they reach X, with the same exits, to see
whether waiting helps.

## The main question

How often does the price fall 2, 3 or 4% before it rises to the stop, and how often must it to break even after costs?
The break-even rate is the average loss divided by the average loss plus the average win. A price that moves at random
reaches a target of T before a stop of S in S / (S + T) of cases, so a high win rate alone proves nothing.

## Costs

As in `research/pumps`: a 0.05% fee and slippage of 5% of the recent candle size (at least 0.1%) per side, double on
stops, plus real funding. "Harsh" is three times that share. The target is a resting order: no slippage and a 0.02%
fee, but the price must go 0.1% beyond it. If one candle touches both stop and target, the stop counts.

## Data split

- **Design:** 2020 to 2024. The best combination is the one with the highest t-value among those with a stop and
  200 trades or more.
- **Check:** January 2025 to November 2026, opened once, for the main rule and the best combination only.
- The check is not clean. `research/pumps` used both years for close relatives, including shorting 15% below the top
  after a 70% day (+1.7% per trade in 2020-25, +0.4% in 2026). A pass would only earn a trial on the demo account.
- December 2026 stays unopened.

## Passing

On the check years: average trade above zero with harsh costs, t-value of at least 2 with normal costs, and both 2025
and 2026 positive.

## Order book

Binance publishes the total buy and sell orders within 1 to 5% of the price, every 30 seconds, from January 2023.
For the trades of the main rule at X = 50% (to have enough of them), taking the median of the 15 minutes before entry:

- **Sell pile:** sell orders within 5% divided by buy orders within 5%.
- **Low buyers:** the share of buy orders within 5% that sits more than 2% below the price.

The user's signal is both above their 2023-24 median. It helps if those trades beat the others in 2023-24 and again in
2025-26, with a t-value of at least 2 for the difference over the whole period.
