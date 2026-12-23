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

- **Stop on every short:** closes it at 50% above the entry price. Binance holds the stop, so it works with the computer off, and the bot
  also checks it itself. The coin then sits out until the next weekly rebalance.
- **Daily loss limit:** down 8% since the start of the UTC day (or since the bot first started that day), it closes everything and starts again with the next daily run.
- **Drop limit:** down 30% from the best balance, it closes everything and stays stopped until `--resume`.
- **Emergency stop:** run `--close` in any window. A bot running in another window closes and exits too.
- **Crashes and lost internet:** network errors are retried without ending the bot. After a restart it picks up its positions from
  Binance and `portfolio_state.json`. It does not start itself after a reboot.
- Only one copy can run at a time.

The two loss limits need the bot to be running. Longs have no stop of their own, because stops on longs lost money in the backtest.
Taking money out of the account looks like a loss to the limits, so run `--resume` after a withdrawal. The limits are in `bot/safety.py`.

The backtest results and their limits are in [research/README.md](research/README.md).

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # then put your DEMO API key and secret in .env
```

To get demo keys, log in at https://demo.binance.com, open the futures page, then go to API Management and choose Create API.
Never commit keys. `.env` is git-ignored.

## Run

```bash
python -m bot.run --check   # checks keys, prints balance and bands, places no orders
python -m bot.run           # trades on demo (BINANCE_LIVE=false)
python -m bot.backtest --days 30 --trades-csv trades.csv
python -m pytest -q
```

On startup the bot checks that `LEVERAGE` is within Binance's maximum for the symbol, and it stops if a position is already open. It also stops if Binance's position
ever differs from what the bot expects. Logs go to `bot.log`.

To trade with real money, set `BINANCE_LIVE=true` and use a live key. Give that key Futures permission only,
with withdrawals off and IP-restricted to the server.

## API notes (checked against Binance docs, Dec 2026)

- Market data comes over `wss://<host>/market/ws/<symbol>@kline_1m`. The old `/ws/...` path was retired on 2026-04-23.
  If `/market` sends nothing for 60 seconds, the bot switches to the other path (the demo docs don't say which one demo uses).
- Balance and position calls use `/fapi/v3/...`. The `v2` versions are deprecated.
