# Looking for a fourth strategy

**Result: none of the 12 ideas is good enough. Nothing should be added to the bot.**

The rules and pass bars were written down before testing, in [PLAN.md](PLAN.md) and [PLAN_2.md](PLAN_2.md). All 12
failed on September 2020 to December 2024, so 2025 and 2026 were never opened for them and can still be used to test
a new idea.

    python research/download.py
    python research/fourth/download_positions.py --until 2025-01-01   # 3 minutes
    python research/fourth/test_ideas.py                              # 20 seconds

## Results, 2020 to 2024

After 0.08% cost per side and funding. "Adds" is the yearly return that BTC and the bot's three strategies do not explain.
Passing needed a Sharpe of 0.7 and a t-value of 2 for what it adds, plus three more checks.

| # | Idea | Sharpe | Return/yr | Worst drop | Adds/yr | t-value | Checks passed |
|---|---|---|---|---|---|---|---|
| 1 | Short newly listed coins, hold BTC and ETH | 0.08 | 2% | -63% | -3% | -0.2 | 1 of 5 |
| 2 | Short "lottery" coins, buy calm ones | -0.25 | -8% | -58% | -1% | -0.1 | 0 of 5 |
| 3 | Short all altcoins, hold BTC and ETH | 0.19 | 4% | -45% | 0% | 0.0 | 1 of 5 |
| 4 | Bet against the crowd's positions | 0.30 | 6% | -31% | 7% | 0.6 | 1 of 5 |
| 5 | Follow the big accounts | -0.32 | -5% | -31% | -4% | -0.4 | 0 of 5 |
| 6 | Short coins where borrowed bets grew fastest | -0.12 | -2% | -30% | -4% | -0.3 | 0 of 5 |
| 7 | Bet against weekend moves | -0.23 | -7% | -56% | -6% | -0.4 | 0 of 5 |
| 8 | Buy BTC and ETH when funding is low, short when high | -0.07 | -1% | -35% | 3% | 0.5 | 0 of 5 |
| 9 | Trend on altcoins, long and short | 0.31 | 2% | -10% | 0% | 0.2 | 2 of 5 |
| 10 | Switch between altcoins and BTC by trend | 0.01 | 0% | -25% | -2% | -0.4 | 0 of 5 |
| 11 | Trend in each altcoin's price against BTC | 0.42 | 3% | -7% | 0% | 0.1 | 1 of 5 |
| 12 | Collect funding from panicked short sellers | 0.32 | 7% | -32% | 5% | 0.5 | 3 of 5 |

Ideas 4 to 6 start in January 2022, when the position data begins.

## What we learned

- **Shorting new or weak altcoins works until it ruins you.** Shorting new listings made 27% in 2022
  and 31% in 2024, then lost 82% in 2021, when almost every altcoin soared. Skipping 2021 would make ideas 1 and 3 look
  good, and it would be cheating.
- **Trying to dodge that year did not work.** The trend switch (idea 10) still lost 16% in 2021.
- **Altcoin trends add nothing** that BTC and ETH trend does not already give.
- **Copying big accounts or fading the crowd** gave no reliable edge from Binance's own position data.
- **Closest was number 12**, buying coins whose short sellers pay extreme fees. It made money in four of five years, but
  lost 11% in 2024 and adds too little to tell from luck.

## Checks on the work

- Each rule gives the same past positions when later days are removed, on real and made-up data.
- Binance's monthly files lack 26-28 February 2022 for 48 coins and 1-3 April 2022 for 49. Its daily files have
  most of those days. Filling 291 of them changed no conclusion: the best t-value is still 0.6.

## Limits

- Failing does not prove an idea is worthless. With four years of data, only a strong edge can clear a t-value of 2, so a
  weak one could be missed.
- 50 variants were run: 12 main rules and 38 neighbours. (`PLAN.md` miscounts its first round as 27 neighbours and 35
  variants; it is 26 and 34.)
- Big-account data is missing for most of 2022, so idea 5 mostly covers 2023 and 2024.
- Positions are reset to their target size daily without extra cost, as in the project's other backtests.

## Published evidence

Only abstracts and one news report were read, not the full papers.

- Lottery coins: one [study](https://ideas.repec.org/a/spr/fininn/v7y2021i1d10.1186_s40854-021-00291-9.html) finds that they
  do better afterwards, and [another](https://ideas.repec.org/a/eme/sefpps/sef-07-2024-0461.html), over hours rather
  than weeks, finds that they do worse.
- New listings: a [report](https://cryptoslate.com/tokens-display-up-to-negative-70-median-returns-after-cex-listing-animoca-research/)
  on 773 listings from January to September 2024 found large falls. It covers one good period for this idea, not 2021.
