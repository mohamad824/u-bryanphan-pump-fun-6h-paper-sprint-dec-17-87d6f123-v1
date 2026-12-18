[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/mohamad824/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123-v1/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/mohamad824/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123-v1/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)

# Graduation Ladder — Healthy Curve Momentum

A deterministic paper-trading bot for the pump.fun bonding-curve replay
(`agent-fun/replay/v2`, entrypoint `main.py`, Python 3 standard library only).

## Strategy

Most fresh curves die quietly, and curves that graduate in one bundled slot
cannot be caught after execution latency. This bot trades the organic middle:

- **Healthy-curve screen.** A mint only qualifies with real SOL reserves in a
  mid band on the way to graduation, at least 45 distinct buyers, contained
  lifetime and recent sell pressure, no single wallet dominating the buy
  side, and enough age to rule out atomic bundle launches.
- **Fresh demand.** Recent flow must show several SOL of net buying from at
  least ten distinct buyers, reserves must actually be climbing, and price
  momentum must be positive without being vertical.
- **Staged entry.** A first tranche is sized under the per-order reserve cap;
  a second, smaller tranche is added only if the position is in profit, the
  curve has pulled in materially more real SOL, and fresh buying continues.
- **Exposure limits.** At most five open positions (the harness cap), a
  per-mint cost ceiling, and a total open-cost ceiling well under the
  10 SOL paper capital.
- **Exits.** Half is sold at the first take-profit, the rest at the second;
  a trailing stop arms after a solid peak; a hard stop-loss, a reserve-break
  exit, a stale-position exit, a maximum hold, and immediate exit on curve
  completion bound the downside.

## Determinism

Every decision is a pure function of the `hello`/`batch` messages received:
no clock, no randomness, no network, no files. Candidates are ranked by a
fixed score with the mint address breaking ties, so two runs over the same
replay produce identical `orders` for every `slot`.
