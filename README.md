# Crowd Ladder — Pump.fun 6H Paper Sprint

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/shincanx/pump6h-crowd-ladder-0358/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/shincanx/pump6h-crowd-ladder-0358/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)

Deterministic paper-trading bot for make.fun's `pumpfun-replay/v2`
(`pumpfun-forward-6h`, ranked by net PnL). Entry for the
[make.fun bounty](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911).

## Strategy

Four books, in priority order. All signals use recorded reserves from the
event stream, never the bot's own shifted marks, so its own impact cannot
fake momentum; marks are used only for the legal buy cap and liquidation
value.

- **Elite fair-launch crowd** — at least 20 distinct buyers, at least 25 SOL
  real reserves and mostly track-volume buys within the first two slots.
  Adds at the size cap every batch while the recorded reserve holds up,
  banks 33% tranches at 2.0x cost, leaves stalled climbers early.
- **Crowd launch** — at least 15 buyers and 18 SOL in the first slots.
  Ladder adds only on recorded-reserve growth, banks at 1.6x.
- **Graduation climber** — at least 55 SOL reserves with 40+ buyers and
  non-negative recent flow; small adds, banks at 1.4x.
- **Fresh-ignition probe** — small sampler for new coins; also satisfies
  the 20-coin round-trip guardrail, with a breadth filler late in the
  window if that bar is at risk.

Exits are mechanical: tranche harvests, a trailing stop on the recorded
price, a hard stop, a recorded-reserve collapse exit, a stall exit for
climbers that stop climbing, and dust cleanup so a slot is never blocked
by a worthless remainder. Sells are chunked so a single sell's curve
output stays inside the real reserve.

## Run

`main.py` speaks the replay protocol on stdin/stdout (hello, batches,
one reply per batch). Python 3.13, standard library only.
