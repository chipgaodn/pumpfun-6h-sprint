# Pump.fun 6H Paper Sprint — Reserve-Band Rider

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e/chipgaodn/pumpfun-6h-sprint/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e/chipgaodn/pumpfun-6h-sprint/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e)

A deterministic paper-trading bot for the [Pump.fun 6H Paper Sprint](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-free-entry-e67b209e) on make.fun, scored by net PnL on a 6-hour pump.fun bonding-curve replay.

## Strategy

A reserve-band rider: it only buys coins at the moment their real SOL first crosses 5 — the point where my analysis of the kit's dev dataset shows real demand has arrived — then scales in as the curve keeps growing and rides them with a trailing stop, banking half at +50%. No launch sniping, no dip buying, no buyer-count filter: my analysis showed all three lose after fees or only shrink the sample.

See [THINKING.md](THINKING.md) for the full reasoning, dataset findings, and risks.

## Layout

- `main.py` — the strategy (Python, stdlib only); the grader runs `python3 -P -s main.py`
- `vendor/makefun_bot.py` — the kit's Python SDK shim, unchanged
- `THINKING.md` — reasoning behind the strategy
- `LICENSE` — MIT
