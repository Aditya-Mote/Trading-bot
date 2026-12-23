# Can we profit from sudden pumps?

Tested on five-minute candles for every Binance USDT perpetual, including delisted coins,
January 2020 to November 2026. Stock and commodity perps are excluded.

**Result: no version is good enough to trade yet.** Riding a pump and spotting one early
both lose. Shorting a sudden spike in a normally quiet coin made money, but on data kept
aside it fell short of the bar set beforehand. No bot was built.

    pip install -r requirements.txt numba
    python research/pumps/download.py          # about 5 minutes, no API key needed
    python research/pumps/fade_spikes.py --until 2026-01-01
    python research/pumps/fade_spikes.py --since 2026-01-01
    python research/pumps/other_versions.py --until 2026-01-01

## The three versions

Average per trade, after fees, slippage and funding. Ideas were explored on 2020-2025.

| Idea | Best simple rule | 2020-2025 | 2026 |
|---|---|---|---|
| Ride it | Up 20% in 4 hours on 5x volume, 10% trailing stop | -0.1% | -0.7% |
| Short after the top | Up 70% in a day, then 15% off the peak, hold a day | +1.7% | +0.4% |
| Spot it early | Volume 10x normal while the price is flat, buy | -0.6% | -0.6% |
| **Short the spike** | See below | **+2.1%** | **+1.0%** |

- **Riding** wins about a third of the time, and the wins do not cover the losses.
- **Spotting early** does find pumps. After 20 times normal volume, a 50% jump within three
  days is about seven times as likely (4.7% against 0.7%). But 20% falls also become more
  likely (9.9% against 5.8%), and the average trade still loses.
- **Open interest** was checked on a sample. A sharp rise in open positions also makes a
  pump more likely without making the average trade profitable.

## Shorting the spike

Short when a coin jumps 10% in 15 minutes, 20% in an hour or 30% in four hours, if it is at
a seven-day high, had stayed within a 40% range the week before, and has been listed for over
180 days. Buy back after 24 hours, or if the price rises 50% above entry. The exact numbers are
in `spike_rule.py`.

They were committed before 2026 was opened, together with three conditions for passing:

| Condition | 2020-2025 | 2026 | 2026 passes? |
|---|---|---|---|
| Average trade above 0 with harsh costs | +1.5% | +0.5% | Yes |
| t-value at least 2 with measured costs | 3.8 | 1.6 | **No** |
| Portfolio Sharpe above 0.5 | 1.37 | 1.16 | Yes |

The Sharpe condition did not say which costs to use. The table shows measured costs; with
harsh costs the 2026 Sharpe is 0.36, which would fail.

About 70% of trades win, with a middle result of +7.6% in 2026, but the worst lose 50 to 60%.
At 5% of capital per trade the worst portfolio drop in 2026 was 28%. The average trade lost
money in 2024, and most of the earlier profit came from 2025.

## Costs

- **Measured:** 5% of the recent five-minute candle size per side, at least 0.1%, plus a 0.05%
  fee. `measure_costs.py` checked 200 real spikes second by second: selling $2,000 a few
  seconds after the signal cost 0.2% on average, and 0.7 to 0.9% in the worst tenth.
- **Harsh:** three times that share, for larger orders or slower execution.

Stops pay double slippage. Funding uses Binance's real history.

## Limits

- Several hundred combinations were tried on 2020-2025, so those numbers flatter the rule.
- 2026 has now been used. Changing the rule to do better on 2026 would prove nothing. Data
  from December 2026 on is the next fair test: run `download.py` again in an empty
  `data/` folder, then `fade_spikes.py --since 2026-12-01`.
- Binance reuses symbols. The first run treated some relisted coins as one coin, with
  "gains" of up to 1,500 times. This was found after opening 2026 and fixed by splitting such
  histories. The rule did not change, and the 2026 average moved from 1.1% to 1.0%.
- That split also restarts a coin's age after long gaps in Binance's files, which drops
  46 trades from 2022.
- A real account could be liquidated before the 50% stop if it used high leverage.
