# Trading-bot

A Binance USDⓈ-M futures bot that trades bounces inside the Bollinger Bands.
It is a rebuild of the 2022-23 bot (kept for reference in `legacy/`). By default it runs on
**Binance Demo Trading** with play money.

## Strategy

The bands are 20 periods at 2 standard deviations on 30m closes. The bot checks them on every closed 1m candle.
`gap` is a quarter of the band width.

- **Long:** price enters the bottom quarter of the band, the bot follows it down, and buys when it bounces up by one `gap`.
  It exits after price reaches the top quarter and then pulls back by 1.25 `gap`. Stop loss is 2 `gap`.
- **Short:** the mirror image. The exit uses tighter steps of an eighth of the band.
- Only one side is active at a time. Orders are market orders, and closing orders are `reduceOnly`.

The exact rules are in `bot/strategy.py`.

### Optional RSI / KDJ confirmation

The 2022-23 bot also used RSI and KDJ, but that code was lost. They are back as optional filters on entries,
scored on the same 30m candles as the bands, with the still-open candle included. Both are **off by default**, so the bot trades exactly as above until you switch one on in `.env`.

- `RSI_FILTER=true`: RSI(14). A long opens only if RSI is at most `RSI_LONG_MAX` (45), and a short only if RSI is at least `RSI_SHORT_MIN` (55).
- `KDJ_FILTER=true`: KDJ(9,3,3). A long opens only if K is above D (momentum turned up), and a short only if K is below D.

With both on, both must agree. If a filter rejects a bounce, that setup is dropped and the side re-arms from scratch.
Filters never block an exit or a stop loss. If there isn't enough history for a value, entries are blocked.
The math is in `bot/indicators.py` (no TA library needed) and the rules are in `bot/filters.py`.

### Breakout strategy (experimental)

`STRATEGY=breakout` in `.env` (or `--strategy breakout` / `--strategies breakout` in the backtest) makes the opposite bet to the bounce.
It goes long when price closes above the upper band and short when it closes below the lower band. It exits when price closes back across the middle band, or at the stop.
After a trade ends, that side waits until price is back inside the band before it can trade again. Leave RSI/KDJ off with it: their thresholds were chosen for bounces.
The code is in `bot/breakout.py`. A year of backtests showed the bounce strategy losing money even before fees, which is why this exists.

### Stop-loss options

`STOP_MODE` in `.env` (default `band`) picks the stop. The backtest takes the same thing as `--stop` / `--stop-mult`.

- `band`: the original stop. `STOP_MULT` scales its distance (1 = original, 1.5 = 50% wider).
- `atr`: fixed at entry minus (long) or plus (short) `STOP_MULT` x ATR(`ATR_PERIOD`) of the band candles.
- `pct`: fixed at entry -/+ `STOP_MULT` percent.
- `trail` (breakout only): a trailing stop `STOP_MULT` x ATR behind the best close since entry.

## Finding settings: the sweep

```bash
python -m bot.backtest --sweep
```

This downloads 90 days of TRX, XRP, DOGE, ETH and BTC and runs every combination of band interval (15m, 30m, 1h, 4h),
entry filter (off, RSI), stop (band x1/1.5/2, ATR x1.5/2/3, 1%/2%) and leverage (29x, 10x, 5x). That is 960 runs and takes a few minutes.
Every list can be changed (`--symbols`, `--band-intervals`, `--filters`, `--stops`, `--leverages`, `--days`).

The days are split: combos are ranked on the first two thirds (train) and then shown on the last third (test), which played no part in picking them.
**Only trust a combo that is profitable in both, with a decent number of trades.** With hundreds of combos, some will look great in train by luck alone.
Every result is written to `sweep.csv`.

Trades are sized in USDT (`--notional`, default 250, about the bot's TRX size), so coins at different prices compare fairly.
Add `--strategies bounce,breakout` to compare both strategies. Downloaded candles are cached in `data/`, and a later run only fetches what's new.
The backtest also models liquidation: if a 1m candle's high/low reaches the liquidation price for that leverage (maintenance margin rate `--mmr`, default 1%), the trade loses its whole margin.

Leverage on its own doesn't change the PnL in USDT for the same position size. It changes how much margin is tied up, and how close the liquidation price is.
At 29x a move of about 2.5% against the position liquidates it.

## Portfolio bot (three strategies, demo only)

A second, separate bot that trades about 40 coins once a day. It runs three strategies side by side:

- **Funding carry:** each week, buy the coins that pay the lowest funding and short those that pay the highest.
- **Trend:** buy BTC and ETH on new highs, short them on new lows, with a trailing stop.
- **Momentum:** each week, buy the strongest coins and short the weakest.

```bash
pip install -r requirements.txt
python -m bot.portfolio --check   # show today's plan, place no orders
python -m bot.portfolio           # trade now, then daily at 00:05 UTC while it is running
python -m bot.portfolio --close   # emergency stop: close everything and stay stopped
python -m bot.portfolio --resume  # allow trading again after a stop
```

- Total positions average about 0.6 times the account and peaked just under 1 in the backtest. The `LEVERAGE` setting is not used.
- Signals use Binance's real market data. Orders go to the demo account, and the bot refuses to start with `BINANCE_LIVE=true`.
- It needs an account to itself, in one-way position mode. It stops if it finds a position it did not open.
- If the computer is off, positions stay as they are. The next run works out the current plan and catches up.
- `portfolio_history.csv` gets one line per run with the equity, and `portfolio.log` has every order.

**Safety.** Between daily runs the bot checks its positions every minute.

- **Cap per coin:** no altcoin gets more than 5% of the account at a daily run.
- **Stop on every short:** closes it at 50% above the entry price. Binance holds the stop, so it works with the computer off, and the bot
  also checks it itself. The coin then sits out until the next weekly rebalance.
- **Daily loss limit:** down 8% since the start of the UTC day (or since the bot first started that day), it closes everything and starts again with the next daily run.
- **Drop limit:** down 30% from the best balance, it closes everything and stays stopped until `--resume`.
- **Emergency stop:** run `--close` in any window. A bot running in another window closes and exits too.
  If something can't be closed after several tries, it says `NOT everything is closed` and names the coins.
- **Crashes and lost internet:** network errors are retried without ending the bot, and a daily run that Binance's overload or a lost
  connection cut short is tried again every 5 minutes. After a restart it picks up its positions from Binance and
  `portfolio_state.json`. On a PC it does not start itself after a reboot; on a server it does.
- Only one copy can run at a time.

The two loss limits need the bot to be running. Longs have no stop of their own, because stops on longs lost money in the backtest.
Taking money out of the account looks like a loss to the limits, so run `--resume` after a withdrawal. The limits are in `bot/safety.py`.

`tests/test_rehearsal.py` runs the whole bot against a simulated Binance (`tests/simulated_binance.py`) that follows the rules in
Binance's documentation. Run it after any change to the bot: `python -m pytest tests/test_rehearsal.py` (about 3 minutes).

### Daily demo report

```bash
python -m bot.demo_report            # write demo_report.html and open it
python -m bot.demo_report --sample   # see what it looks like, with made-up data
```

The report puts the demo account next to what the backtest gives for the same days. It only reads, so it can run while
the bot is running. Run it any time after 00:30 UTC, at least once every two months, because Binance deletes account
history after three months. What it has read is kept in `demo_report_data.json`.

- **Checks:** whether every short has its stop, missed or late days, costs, funding, and whether the bot follows the strategy.
- **Result:** balance, drop from the best balance, and demo against backtest per day. The day the bot started is left out.
- **By strategy:** an estimate, because the strategies share positions. Each one is credited with the position it asked for.
- **Slippage:** each fill against the mark price at the start of its minute. Fills more than 1% away come from the demo's own thin
  order book. They are listed separately and left out of the average.

Four to eight weeks can show whether the bot trades as designed. They can't show whether the strategies make money.

To get it every morning on Windows, run this once in the bot's folder (pick a time after 00:30 UTC):

```bat
schtasks /create /tn "Demo report" /sc daily /st 09:00 /tr "\"%CD%\deploy\daily_report.bat\""
```

The backtest results and their limits are in [research/README.md](research/README.md).

## Pump watcher (pretend trades only)

Watches every coin on Binance futures for one that is up 50% in a day, then for it to turn, and records pretend 5x shorts with
a 4% target and an 8% stop. It places no orders and needs no API key, so it can run beside a trading bot.

```bash
python -m bot.pump_watch --check    # test the connection and stop
python -m bot.pump_watch            # watch; leave the window open
python -m bot.pump_watch --score    # the scoreboard
python -m bot.pump_watch --export   # pump_trades.csv and pump_books.csv for Excel
```

**The backtest of this setup lost money** (`research/reversal`, PR #13): it needs about 69% wins, got 60 to 69% in 2020-24 and did worse since. A flagged coin is not a tip to trade.
The watcher is there to collect new evidence, above all on whether your eye picks better than the fixed rule.

- **Setup:** after the pump, a red 1h, 2h or 4h candle that closes below the previous one's low, then the same on a 15-minute candle.
  Each combination is recorded separately. The main rule, chosen in advance, is the 1h candle and then 15 minutes.
- **Your eye:** when a coin is flagged, type `y 12` if you would short coin number 12 now, or `n 12` if not. Both start a pretend short at that
  moment, so the scoreboard can compare the coins you picked with those you turned down. `short PEPE` records a pick of your own.
- **Order book:** saved for each pumped coin every five minutes, and in full whenever a pretend trade starts.
- **Prices:** the entry is what the order book would have paid for 500 USDT. Fees, funding and slippage on stops are counted.
- **Computer off:** up to about four days are filled in from price history when it starts again, without order books. Your picks need it running.
- **Scoreboard:** shows the win rate beside the rate needed to break even, and the range the true rate probably lies in. Expect months, not
  days, before that range is narrow enough to decide anything.

Everything is kept in `pump_watch.db`. The rules are in `bot/pump_rules.py` and are fixed, because changing them along the way would spoil the test.

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # then put your DEMO API key and secret in .env
```

To get demo keys, log in at https://demo.binance.com, open the futures page, then go to API Management and choose Create API.
Never commit keys. `.env` is git-ignored.

## Run on a server

To run the portfolio bot 24/7 without your laptop, `python -m bot.move_to_server <server IP>` moves it to an Ubuntu server
with its open positions. For the whole process, with a free Oracle Cloud VM, see [docs/DEPLOY_ORACLE.md](docs/DEPLOY_ORACLE.md).

## Run

```bash
python -m bot.run --check   # checks keys, prints balance and bands, places no orders
python -m bot.run           # trades on demo (BINANCE_LIVE=false)
python -m bot.backtest --days 30 --trades-csv trades.csv
python -m bot.backtest --days 30 --compare   # no filter vs RSI vs KDJ vs both
python -m bot.backtest --days 30 --no-rsi    # override RSI_FILTER from .env for one run
python -m bot.backtest --days 30 --stop atr --stop-mult 2 --leverage 5 --band-interval 1h
python -m bot.backtest --sweep               # many combos with a train/test split
python -m pytest -q
```

On startup the bot checks that `LEVERAGE` is within Binance's maximum for the symbol, and it stops if a position is already open. It also stops if Binance's position
ever differs from what the bot expects. Logs go to `bot.log`.

To trade with real money, set `BINANCE_LIVE=true` and use a live key. Give that key Futures permission only,
with withdrawals off and IP-restricted to the server.

## Backtest reports

```bash
python -m bot.backtest --days 30 --html report.html --trades-csv trades.csv --equity-csv equity.csv
python -m bot.backtest --ticks-csv TRXUSDT-1m-2024-01.csv --html report.html   # offline, from a CSV
python -m bot.backtest --synthetic --days 30 --html report.html                # random data, no network
```

The console summary and the HTML report show trade count, win rate, gross PnL, fees, net PnL, average win and loss,
profit factor, max drawdown, losing streak, and results by side and exit reason. The HTML report adds an equity curve,
a drawdown chart and every trade.

The leverage table replays the strategy at 1x to 75x (`--leverages-table 5,10,29`) with the same position size. Leverage changes
the margin each trade needs, the return on that margin, and how far price can move against a trade before it is liquidated
(1/leverage minus `--mmr`, default 1%). Liquidations are checked against each 1m candle's high and low. Funding fees are not included.

The report works with every strategy, stop and filter option above. With `--compare`, the files cover the last of the four runs.

`--ticks-csv` reads Binance kline CSVs such as the monthly files from data.binance.vision, the `data/` cache files, or plain
`open_ms,close` rows. Bands are built from the ticks unless you also pass `--bands-csv`.

## API notes (checked against Binance docs, Dec 2026)

- Market data comes over `wss://<host>/market/ws/<symbol>@kline_1m`. The old `/ws/...` path was retired on 2026-04-23.
  If `/market` sends nothing for 60 seconds, the bot switches to the other path (the demo docs don't say which one demo uses).
- Balance and position calls use `/fapi/v3/...`. The `v2` versions are deprecated.
