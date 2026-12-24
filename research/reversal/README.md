# Shorting a pumped coin once it turns

A coin roughly doubles in a day, prints a clear red candle, and is shorted at 5x for a quick 2 to 4% fall with a stop
loss. Tested on every Binance USDT perpetual, including delisted coins, January 2020 to November 2026. The rules were
written in `PLAN.md` before any run.

**Result: it wins often, but not often enough, and loses money after costs.** No bot was built.

    pip install -r requirements.txt numba
    python research/pumps/download.py             # about 6 minutes, no API key needed
    python research/reversal/reversal.py --design
    python research/reversal/reversal.py --check "100% 1h clear 15m target 4% stop 8%" "70% 4h big now target 4% stop 8%"
    python research/reversal/order_book.py

## Win rate against the rate needed

With a 4% target and an 8% stop, a win makes about 19% of the money put in and a loss costs about 43%. That needs 69%
wins to break even. A price moving at random would reach the target first 67% of the time.

| Rule (4% target, 8% stop) | Years | Trades | Won | Needed | Average per trade, % of money put in |
|---|---|---|---|---|---|
| Main: up 100%, 1h red candle, 15-minute entry | 2020-24 | 94 | 48% | 68% | -12.8% |
| Same | 2025-26 | 418 | 42% | 69% | -16.8% (t -2.2) |
| Best of 324: up 70%, 4h red candle falling 5% or more, enter at once | 2020-24 | 204 | 75% | 68% | +4.3% (t 1.2) |
| Same | 2025-26 | 329 | 63% | 69% | -3.6% (t -2.2) |

Neither rule passes. In the design years 36 of the 216 combinations with a stop and at least 200 trades made money,
and the best t-value was 1.2.

136 of the main rule's 418 later trades come from one day, 12 October 2025, when the whole market bounced back from a
crash and looked like hundreds of pumps. Without 10 to 12 October the main rule won 61% (-5.6% per trade) and the best
one 64% (-3.1%). They still lose. That exclusion was made after seeing the results.

## What each step adds

Share of trades won on 2020-24 with a 4% target and 8% stop, for coins up 50%, the largest sample. About 68% is needed.

| Entry | At the red candle's close | After the 15-minute signal |
|---|---|---|
| No red candle, short as soon as the coin is up 50% | 68% | |
| 1h red candle | 60% | 61% |
| 2h red candle | 67% | 61% |
| 4h red candle | 69% | 67% |

- **Waiting does not help.** By the time a 1h candle is clearly red, the price has often dropped already and bounces.
- **The 4h candle is the best of the three**, but no better than not waiting, except for coins up 70%, which failed the
  later check.
- **Smaller targets win more often but need more.** With an 8% stop, a 2% target needs about 81% wins and a 3% target 74%.
  With a 4% stop, 2%, 3% and 4% targets need about 70%, 60% and 53%.

## Order book

Binance publishes the total orders within 1 to 5% of the price from 2023. For coins up 50% with the main rule, trades
where sell orders were piled up and buyers sat low won no more often than the rest:

| Period | Signal present | Signal absent | Needed |
|---|---|---|---|
| 2023-24 | 57% of 63 | 62% of 226 | 69% |
| 2025-26 | 59% of 466 | 48% of 983 | 69% |
| 2025-26 without 12 October 2025 | 60% of 456 | 66% of 702 | 69% |

The planned test gives t = 0.7 against a bar of 2. The last row was added after seeing the results. These are totals per
1% step, so single large orders, and orders pulled within seconds, cannot be tested on this history. That would need
live recording.

## Limits

- 2025-26 was already used for close relatives of this rule, so even a pass would not have been clean. December 2026
  is still unopened.
- Liquidation uses traded prices. Binance uses its smoother mark price, so a few liquidations would not have happened.
- The red candle and the 15-minute signal are one fixed reading of a pattern a person judges by eye.
