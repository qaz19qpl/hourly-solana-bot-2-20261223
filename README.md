# Hourly Solana Trading Bot

[![make.fun](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e.svg)](https://make.fun/c/u-anhtan7d123-hourly-solana-trading-3554cf3e)
[![rank](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e/qaz19qpl/hourly-solana-bot-2-20261223/rank.svg)](https://make.fun/c/u-anhtan7d123-hourly-solana-trading-3554cf3e)
[![reward](https://make.fun/badge/u-anhtan7d123-hourly-solana-trading-3554cf3e/qaz19qpl/hourly-solana-bot-2-20261223/reward.svg)](https://make.fun/c/u-anhtan7d123-hourly-solana-trading-3554cf3e)
[![GitHub](https://img.shields.io/badge/GitHub-qaz19qpl-181717?logo=github)](https://github.com/qaz19qpl)

A deterministic trading bot for the make.fun hourly Solana bars replay
(`agent-fun/bars-replay/v1`), trading FARTCOIN, JITOSOL, POPCAT, RAY,
SOL, WETH and WIF on hourly bars. Python 3 standard library only, no
network, no clock, no randomness: two runs on the same bars produce
byte-identical action logs.

## Strategy

The seven symbols are highly correlated, so the decision that matters
over a short window is how much of the basket to hold, not which coin
to pick. The bot holds the whole basket, weighted by inverse hourly
volatility with a slight tilt toward recent laggards, and scales total
exposure (about 5% to 97% of equity) by a regime signal built from the
equal-weight index: its 6h log return (contrarian — hourly moves
partly revert, so exposure rises after dips and trims into spikes),
its 24h log return (mild trend following), its stretch above its
trailing 24h mean, and breadth across symbols. Rebalancing runs every
6 bars and only where the gap to target clears 5% of equity, keeping
fees low; a 12% trailing disaster stop exits a collapsing symbol. The
first tradable bar buys a half-size basket so the book participates
while the signal warms up.

On the published dev window (136 hourly bars, buy-and-hold
-869.34 USDC) the bot scored -342.82 USDC net of fees, with 58 trades,
6.2% maximum drawdown and 50.76 USDC of fees, beating buy-and-hold by
about 526 USDC. The final window is a separate 72 hours collected
after the deadline, so dev performance does not guarantee the result.

## Run

The entrypoint is `main.py` at the repository root. It speaks the
bars-replay line protocol: JSON lines on stdin (`hello`, then `batch`
messages, then `done`), one reply line per batch on stdout.

```sh
python3 main.py < input.ndjson > replies.ndjson
```

To grade it locally against the competition kit:

```sh
node cli/makefun.mjs grade-local --kit <kit-dir> --bot . --driver process --worktree
```

Referral: mq95vk6b
