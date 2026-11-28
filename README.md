# FullCeiling — YeNo × Builderr Volume Bot Challenge entry

A paper-trading bot for YeNo BTC 5-minute Up/Down markets, built for the
[YeNo × Builderr Volume Bot Challenge](https://www.builderr.ai/challenges/yeno-volume-bots).
Entrant: Dani Murofiq Salim. Bot name: **FullCeiling**.

## Run it

```bash
python3 bot.py
```

Single file, Python standard library only. Serves `POST /decide` on
`127.0.0.1:8080` and answers exactly `{"action":"HOLD"}`,
`{"action":"BUY","outcome":"YES"|"NO","maxCashUsd":n}` or `{"action":"SELL"}`
per the evaluator contract in `yeno-evaluator-contract.md`. Any malformed
observation returns HOLD — the bot never raises.

## Strategy

- **Full-ceiling dynamic sizing.** Every BUY spends as close to
  min($5, cash) as the ask ladder allows (bisected largest affordable share
  count including both fee layers), instead of the house bot's fixed
  5 shares — roughly doubling gross notional per completed cycle.
- **Two entry regimes** (18 < seconds-to-close ≤ 120, ≤ 6 cycles/market):
  an *edge* regime (drift signal |z| ≥ 0.45, fair 0.55–0.90, fair − ask ≥ 0.015)
  and a *churn* regime (≤ 90 s, ask ≥ 0.93, |z| ≥ 1.2). Guards: spread ≤ 0.06,
  full immediate-exit depth with round-trip ≤ $0.45, an EV gate, and a
  persistence filter on the BTC gap (sign ≥ 65% over 12 s, shrink ≤ 50%).
- **Exit discipline.** Take-profit +$0.30, catastrophic stop −$0.85, forced
  exit ≤ 22 s to close, convergence and hold-value exits, 90 s recycle,
  partial-dump fallback when exit depth vanishes. Never holds unfinished
  inventory into settlement by choice.
- **Endgame.** Within $30 of the $1,000 target, only near-locked entries
  (ask ≥ 0.96, fair ≥ ask), sized to the remaining need — ranking is cash
  at the crossing.

## Validation

- Official smoke test: `contractSmokePassed: true` (re-verified against the
  frozen build).
- Fuzz: 25/25 malformed-input cases returned contract-shaped decisions;
  average `decide()` latency 0.044 ms against the 200 ms limit.
- Monte Carlo replay (`sim.py`, regime-switching BTC paths, L2 book model,
  250 ms execution latency, both fee layers, partial fills, final-15 s entry
  block) against the unmodified House Bot v1 on identical paired paths —
  see `sim_results.md`. Headline (30 fresh unseen paths × 288 markets):
  median eligible volume $344 vs house $296 (+16%), best path $1,000.10 —
  the only qualification on any path — and higher median terminal cash.
