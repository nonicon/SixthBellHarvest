# Sixth Bell Harvest

[![make.fun competition](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a/nonicon/SixthBellHarvest/rank.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a/nonicon/SixthBellHarvest/reward.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-21-e01d521a)

A deterministic paper-trading bot for the make.fun Pump.fun 6H Paper Sprint.
It trades 10 SOL of paper money on a replay of pump.fun bonding-curve events;
no real funds are ever moved.

## Strategy

Sixth Bell Harvest snipes a newborn curve while it still holds only its
creator's opening money: first few slots of life, a small real reserve, at
most one other buyer beside the creator, a barely-risen price, and a creator
who has not sold. The opening order is bounded by the one-percent-of-reserve
cap, so a launch that goes nowhere costs about a hundredth of a SOL.

The money is made by pyramiding: a held coin that turns comfortably green
while its reserve grows and flow keeps arriving earns repeated adds sized by
the now-bigger reserve cap. Losers are never averaged. Exits are a wide
take-profit, a trailing stop guarding a proven gain, a hard stop loss, a
creator sell, a stale tape, or a maximum holding time. A pacing probe
round-trips a small amount on a liquid curve whenever the count of distinct
coins traded lags the pace the breadth guardrail requires.

The bot is a pure function of the batch stream — no clock, no randomness, no
network, Python standard library only — so both graded executions produce
byte-identical action logs.

## Layout

- `main.py` — the strategy and entrypoint.
- `vendor/makefun_bot.py` — the replay protocol shim from the competition kit.
- `.makefun/owner.json` — the entrant wallet claim file.

## License

MIT. See `LICENSE`.
