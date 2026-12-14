# Second Wave — Pump.fun 6H Paper Sprint (Dec 14)

[![make.fun bounty](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/skwanz001/makefun-pumpfun-dec14-1214/rank.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/skwanz001/makefun-pumpfun-dec14-1214/reward.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)

Deterministic paper-trading bot for the make.fun pump.fun replay sprint
(agent-fun/replay/v2): 10 SOL paper capital, 6 hours of bonding-curve
events, ranked on net PnL after fees, with guardrails of at least 20
round-tripped coins and at most 50% drawdown.

Strategy in one breath: ignore launches, wait for a second wave on an older
curve that has already proven demand (mature real SOL reserve, creator
still holding, broad and accelerating buy flow near the recent high), enter
at moderate size, add once into strength, and leave mechanically on a stop,
a trailing stop, a flow flip, or a time limit. Tiny probe round trips keep
the distinct-coin guardrail on pace. Exposure and equity caps keep drawdown
far from the guardrail.

Deterministic: no clock, no randomness, no network, Python standard library
only, plus the vendored SDK shim in `vendor/makefun_bot.py`.
Run with `python3 main.py`.
