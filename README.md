# Hourly SOL/USDC Paper Trading — exposure-ladder rotation

[![make.fun · u-luna-dev-hourly-sol-usdc-paper-99f57764](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-99f57764.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-99f57764?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-99f57764)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-99f57764/aurorabelle788/u-luna-dev-hourly-sol-usdc-paper-99f57764-v1/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-99f57764/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-99f57764)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-99f57764/aurorabelle788/u-luna-dev-hourly-sol-usdc-paper-99f57764-v1/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-99f57764?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-99f57764)

Bounty: https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-99f57764

A deterministic, long-only paper-trading bot for the `agent-fun/bars-replay/v1`
protocol (hourly bars, 7 Solana symbols, $10,000 paper USDC, 25% max weight,
10 bps fee + 5 bps slippage). Standard library only; `main.py` speaks the
hello/batch/orders wire protocol itself.

## Strategy

The final window is 72 hourly bars with no warm-up, so the bot must be
invested early to keep up with buy-and-hold in a rally, yet step aside when
the basket rolls over:

1. **Seed** — equal slices of every symbol (~98% invested) on the first
   tradable bar.
2. **Exposure ladder** — target exposure rises/falls smoothly with the median
   basket 24h return and breadth (asymmetric: re-risk faster than de-risk,
   since the bar to beat is fully invested), concentrated in the strongest
   symbols by 24h leadership with a volatility penalty and a held-symbol
   stickiness bonus. Deep risk-off goes to cash plus small dip-buy scalps in
   washed-out symbols already bouncing.
3. **Risk exit** — a −7% stop versus cost with a cooldown; deliberately no
   trailing exit (it sold leaders on ordinary dips in testing).

Rebalancing is gated (every 8th bar, or immediately on a >30-point exposure
gap) and only trades gaps over 6% of equity, keeping fee churn low. A
backstop forces an extra rotation by bar 28 if fills are under nine, so the
minimum-trades guardrail holds even in a flat window. No clock, network,
environment or randomness is read: identical bars give identical orders.

## Local check

Replayed against the kit's dev window with a faithful fill model (next-open
fills, fees, slippage, pool impact, end flatten): dev PnL about −$556 on
$10,000 versus about −$858 for equal-weight buy-and-hold, max drawdown about
6%, well inside the 25% guardrail, with dozens of trades.

## License

MIT — see `LICENSE`.
