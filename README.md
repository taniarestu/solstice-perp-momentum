# Solstice Perp Momentum

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/taniarestu/solstice-perp-momentum/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/taniarestu/solstice-perp-momentum/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

A live multi-symbol momentum bot for the make.fun bounty
[predicted-perps-week-01](https://make.fun/bounty/predicted-perps-week-01):
long/short Hyperliquid perps (BTC, ETH, SOL, DOGE, HYPE, NEAR, UNI, XRP, ZEC)
traded through predicted.gg during the seven-day race window.

## Strategy

- **Signal, seeded from history.** Each symbol gets a volatility-normalised
  momentum score blending 4h and 24h log returns from Hyperliquid public
  hourly candles, so the bot can trade from its first cycle instead of
  waiting to accumulate prices. Mids and hourly funding also come from
  Hyperliquid's public API; predicted.gg sends no market prices.
- **Concentrated gross.** The 4-5 strongest trends are held in the direction
  of their score, sized by relative strength to a gross target of 250% of
  equity. Per-symbol exposure is capped at 90% of equity and each order at
  a 25% tranche, pyramiding toward target over successive polls, far from
  the 5x leverage cap and liquidation.
- **Daily profit lock (UTC).** The score punishes big down days, so the bot
  banks good ones: +3% on the day flattens everything and stops until the
  next UTC day; a peak of +2% that gives back 0.8 points also flattens
  (trailing lock); -2.5% is a hard stop for the day.
- **Rotation discipline.** Targets rotate every 4 hours, earlier only when a
  held symbol's signal clearly flips. Extreme hourly funding against a
  position cuts its size hard. Everything is flattened before the window
  closes.

Orders are market, `asset_class=crypto`, `time_in_force=gtc`, buys by
notional and sells by exact quantity, each tagged
`client_order_id=mf1.<commit8>.<n>` with a persistent monotonic counter and
idempotent retries (same id, `Retry-After` honoured on 429).

## Run

Python 3, standard library only. The API key is read from `CT_API_KEY` /
`PREDICTED_API_KEY`, or from a JSON key file (`PREDICTED_KEY_FILE`, default
`~/.private/predicted-perps-week01.json`, field `api_key`); it is never
printed or logged, and never committed.

```sh
python3 bot.py --selftest   # offline checks: score, sizing, locks
python3 bot.py --dry-run    # public data only: prints signals and plan
COMMIT8=<first 8 hex of this commit> python3 bot.py
```

Optional env: `GROSS_PCT` (default 250), `POLL_SEC` (default 60).
State lives in `~/.private/solstice-state.json`, logs in
`~/.private/solstice.log`; creating `~/.private/solstice.kill` flattens all
positions and stops the bot.

`main.py` is the deterministic entrypoint: it copies `PREDICTED.json` (the
predicted.gg agent binding receipt) to the output directory, byte-identical
on every run. MIT licensed.
