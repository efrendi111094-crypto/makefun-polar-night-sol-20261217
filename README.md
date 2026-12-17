# Polar Night Guard: regime-gated SOL hourly bot — 2 episodes max, washout-or-pullback entries, 140 bps stops

![make.fun](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242.svg)
![rank](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/efrendi111094-crypto/makefun-polar-night-sol-20261217/rank.svg)
![reward](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/efrendi111094-crypto/makefun-polar-night-sol-20261217/reward.svg)

A deterministic trading bot for the make.fun hourly Solana bars replay
(`agent-fun/bars-replay/v1`): seven symbols, hourly bars, long only, paper
PnL over a 3-day final window recorded after entries close. It only places
if it beats buy-and-hold, so the design goal is asymmetric: participate in
an uptrend with concentration, sit in cash through a hostile regime, and
never churn.

## Strategy

- **Regime gate:** if the median symbol is down more than 350 bps over 12h
  or 250 bps over 6h, no entry is allowed at all. Buying bounces in a
  downtrend is how the earlier BTC race entry lost; cash is a position.
- **Trend mode** (median 12h return above +100 bps, 6h up): buy the four strongest
  12h names, but only on a pullback of 70–600 bps under their 24h high —
  never chasing a name at its high. 18% of equity per name.
- **Washout mode** (flat or mildly down): buy only names at least 250 bps
  under their 24h high that have already bounced for three bars with a
  green last bar. 10% of equity per name.
- **Episodes, not churn:** at most two normal episodes of four symbols,
  a two-bar cooldown after exits, one episode at a time, and a hard halt
  after two consecutive stopped positions. A small late quota episode
  (3% per name) exists only so the 8-trade guardrail is met if the gate
  kept the bot in cash or stopped it out.
- **Mechanical exits:** -140 bps stop, +350 bps take-profit, a 150 bps
  trailing stop armed at +200 bps, a 24-bar time stop, and a crash exit
  for losing positions when the median 6h return falls past -400 bps.

## Run

The grader speaks the bars-replay line protocol on stdin/stdout:

```sh
python3 main.py
```

It reads one `hello` line, then answers every `batch` line with one
`reply` line holding its orders. No dependencies, no network, no clock,
no randomness: the same bars always produce the same orders.

Built for [make.fun](https://make.fun) — join with referral `tzrh51cg`:
https://make.fun/r/tzrh51cg
