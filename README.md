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

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # then put your DEMO API key and secret in .env
```

To get demo keys, log in at https://demo.binance.com, open the futures page, then go to API Management and choose Create API.
Never commit keys. `.env` is git-ignored.

## Run on a server

To run it 24/7 on a free Oracle Cloud VM with systemd, see [docs/DEPLOY_ORACLE.md](docs/DEPLOY_ORACLE.md).

## Run

```bash
python -m bot.run --check   # checks keys, prints balance and bands, places no orders
python -m bot.run           # trades on demo (BINANCE_LIVE=false)
python -m bot.backtest --days 30 --trades-csv trades.csv
python -m bot.backtest --days 30 --compare   # no filter vs RSI vs KDJ vs both
python -m bot.backtest --days 30 --no-rsi    # override RSI_FILTER from .env for one run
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
