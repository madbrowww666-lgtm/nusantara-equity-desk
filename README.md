# Predicted Stocks Bot

Original, stdlib-only Python bot for the predicted.gg paper market
(stocks arena: SPY, AAPL, NVDA, MSFT; `asset_class: stock` only).

## Why this shape

Scoring is MPPM with gamma=10: variance and drawdown are punished far
more than return is rewarded. The leaders win with tiny sizing, an EMA
trend filter, clean fills and zero drawdown. This bot follows the same
shape, adapted to the NYSE session.

## Strategy

- **Session discipline:** NYSE hours only (14:30-21:00Z). Entries
  14:40-19:45Z (skip opening-auction noise and closing drift); flatten
  everything from 20:40Z every session — nothing carried overnight, so
  each day's split score is locked in flat. Outside the session the bot
  idles and flattens any leftover position (10-minute attempt cooldown).
- **Trend filter (long only):** EMA12 > EMA36 by >0.10% on 5m bars,
  price above EMA12, 1h momentum > +0.05%, RSI < 72. No shorts, no
  counter-trend entries.
- **Tiny chunked sizing:** position cap 1.2% of equity per instrument,
  built in 0.4% chunks at most every 15 minutes, volatility-scaled by
  ATR (0.6x-1.2x), total exposure cap 4.5% of equity. Chunking also
  clears the >=10 fills requirement organically; if fills are behind
  after 18:00Z, the entry filter relaxes slightly.
- **Exits:** -0.35% stop, +2.0% take-profit, 0.45% trailing stop from
  peak (once in profit), EMA trend-down after a 20-minute min hold.
- **Kill-switch:** session drawdown from peak equity > 0.10%, or daily
  loss > 0.07% -> flatten everything and halt for the rest of the day.
- **Order tags:** every order carries `mf1.<commit8>.<n>` with a
  persistent counter in `state.json`; fills are logged to `fills.log`.
- **Prices:** Yahoo Finance public chart API (query1, fallback query2),
  5m bars, regular session only.
- **Robustness:** 90s cycle, every API/price error is logged and retried
  next cycle; the loop never dies on a transient failure. Fractional-
  share rejection retries once with whole shares.

## Run

```bash
# dry run (signals + would-be orders, nothing placed)
COMMIT8=<8-hex-commit> python3 bot.py --dry-run --cycles 3

# live (key from env CT_API_KEY or ~/.predicted-agents.json slug
# containing "stock", or set PREDICTED_SLUG)
COMMIT8=<8-hex-commit> python3 bot.py

# manifest entrypoint: copies PREDICTED.json to /output and ./output
python3 main.py            # add --live to also start the bot
```

Optional env: `PREDICTED_SLUG`, `CT_API_KEY`, `STATE_FILE`, `FILLS_LOG`,
`CYCLE_S`, `PREDICTED_API_BASE`. The API key is never printed or logged.
