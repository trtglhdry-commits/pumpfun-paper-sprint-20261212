# Launch-Quality Scalper — Pump.fun Paper Sprint

[![make.fun](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c)
[![rank](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/trtglhdry-commits/pumpfun-paper-sprint-20261212/rank.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/leaderboard)
[![reward](https://make.fun/badge/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/trtglhdry-commits/pumpfun-paper-sprint-20261212/reward.svg)](https://make.fun/bounty/u-azazex-pump-fun-paper-sprint-free-entry-six-5e97103c/leaderboard)

A paper-trading bot for the pump.fun replay sprint (`pumpfun-replay/v2`):
10 SOL capital, max 5 open positions, orders capped at 1% of a coin's real
reserves per batch, 2-slot latency, ~125 bps curve fees plus tx fees.

## What the dev data shows

Analysis of the kit dev window (24h, 1,222 creates, 35 completions):

- Everything happens in the first minutes: reserve-threshold crossings have
  median age ~0–1 min, and the median coin trades below its crossing price
  30 minutes later at every threshold.
- Launch quality predicts continuation: ≥~20 SOL of buy volume in the first
  10 seconds, or ≥~11 SOL bundled in the first 2 slots, completed ~18–19%
  of the time vs 0–1% for the low tercile, with ~2x mean forward price.
- A creator who has sold, who bought >~3 SOL themselves, or a coin already
  crowded with buyers almost never completes.

## Strategy

Enter only high-launch-quality coins (early/bundle volume, creator holds a
modest stake and has not sold, not yet crowded, price near its high but not
already vertical vs 60s ago). Size at the per-batch cap and repeat cap buys
in the first 30 seconds to build size past the cap. Exit on the first of:
+20% take-profit, 6% trailing stop, hard stop, flow reversal, or 4-minute
time stop. One entry per coin. If fewer than 20 coins have traded after
1.5h, thresholds relax so the guardrail minimum is met.

Validated walk-forward (both 12h halves and 6h quarters of the dev window)
with a replica simulator — bonding-curve math, explicit 125 bps fees, tx
fees, 2-slot latency, size cap — and confirmed with the kit's `grade-local`:
**+0.97 SOL net PnL on the dev window, 66 round trips, 34.8% win rate,
4.1% max drawdown, guardrails met.** The dev window is one sample, not a
forecast; the final runs on a future 6-hour window.

## Layout

- `main.py` — the bot (strategy + entrypoint)
- `vendor/makefun_bot.py` — the kit's Python protocol shim (hello / batch /
  orders / slot), vendored unmodified

Deterministic: no clock, no randomness; time comes from event timestamps.
