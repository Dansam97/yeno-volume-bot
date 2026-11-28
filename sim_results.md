# YeNo × Builderr Volume Bot Challenge — Simulator & Results

## Deliverables

- `bot.py` — the competition bot: single-file, Python standard library only,
  serves `POST /decide` on `127.0.0.1:8080`.
- `sim.py` — the Monte Carlo replay simulator used to tune it (the kit ships
  no simulator).

## Simulator design (`sim.py`)

Each simulated "path" is one full evaluator run: 288 consecutive 5-minute
BTC Up/Down markets, starting cash $10, identical pre-generated path data
replayed to both bots (control = unmodified House Bot v1 from the kit;
candidate = `bot.py`), so comparisons are paired on identical conditions.

- **Price process.** BTC mid sampled every 0.25 s. Per-market volatility
  σ = 8.5 USD/√s × U(0.7, 1.4). Market drift comes in regime blocks of 3–12
  markets: persistent trend ±0.35 or ±0.9 USD/s, or chop (drift 0), so both
  trending and choppy days occur.
- **Fair value & books.** Fair YES probability = Φ(gap / (σ√seconds-to-close))
  where gap = current mid − opening target. The book mid is the fair value of
  a *lagged* price (lag 0.25–1.25 s, deterministic per market-second) plus
  Gaussian noise (σ = 0.008), clamped to [0.01, 0.99]; NO book is the
  complement. Half-spread U(0.005, 0.016); 4 levels per side at offsets
  0 / 0.01 / 0.025 / 0.05 with depth scale 1 / 1.6 / 2.4 / 3.6 over a base of
  U(50, 500) shares; 8% of seconds are "thin" episodes (depth × 0.12).
  `minOrderSize` = 5 shares.
- **Execution.** Decisions every 1 s from 260 s before close. A decision
  executes 0.25 s later against the freshly generated book for the same
  outcome (250 ms latency). BUY walks the ask ladder under
  min(bot `maxCashUsd`, $5 cap, cash) including both fee layers; fills below
  `minOrderSize` are rejected; SELL walks bids with partial fills allowed.
  Entries are blocked in the final 15 s. Reference data is always fresh in
  the simulator (age 0.25 s), matching a healthy feed.
- **Fees.** Per side: protocol fee round(0.07 × shares × p × (1−p), 5) plus
  round(1% × gross, 5) — the exact contract formulas.
- **Accounting.** Eligible volume counts gross BUY + gross SELL of *fully
  closed* cycles only; leftover inventory settles at close for $0 volume.
  The run stops the moment a completed cycle crosses $1,000 while flat
  (qualification), recording cash at the crossing. Tracks volume, cash,
  cycles, settlements, max cash drawdown, terminal-flat.

**Calibration caveat.** This simulator is *harder* than the organizers'
replay: the unmodified House Bot v1 medians $273–296 volume here versus the
published benchmark median of $559 (best $943). Absolute numbers are
therefore not comparable to the official benchmark; the valid signal is the
paired comparison of both bots on identical paths.

## Results — 30 paths × 288 markets, both bots on identical paths

### Tuning seed set (base seed 12345)

| Metric | House Bot v1 (control) | Candidate (`bot.py`) |
|---|---|---|
| Median eligible volume | $272.84 | **$374.04** (+37%) |
| Best volume | $522.72 | **$967.35** (+85%) |
| Worst volume | $175.69 | $50.37 |
| Paths qualified (≥ $1,000 flat) | 0% | 0% |
| Median final cash | $3.48 | $3.08 |
| Median completed cycles | 33.5 | **38.5** |
| Terminal flat | 30/30 | 30/30 |

### Fresh seed set (base seed 987654, never used for tuning)

| Metric | House Bot v1 (control) | Candidate (`bot.py`) |
|---|---|---|
| Median eligible volume | $295.99 | **$344.47** (+16%) |
| Best volume | $575.68 | **$1,000.10** (+74%) |
| Worst volume | $139.21 | $39.99 |
| Paths qualified (≥ $1,000 flat) | 0% | **3.3% (1/30)** |
| Median final cash | $3.47 | **$4.17** |
| Median completed cycles | 35.5 | **36.0** |
| Terminal flat | 30/30 | 30/30 |

The candidate beats the control on median volume, best volume and cycles on
both seed sets, and on median cash on the fresh set (slightly lower cash on
the tuning set is the accepted trade for volume). It is the only bot to
qualify on any simulated path. Qualification is still rare (1/60 paths):
the strategy's edge is real but modest, and the $1,000 target inside one
24-hour path set is demanding under this simulator's friction.

## Strategy summary (`bot.py`)

- **Sizing.** Full-ceiling dynamic sizing: every BUY spends as close to
  min($5, cash) as the ask ladder allows (bisected largest affordable share
  count including fees), versus the house bot's fixed 5 shares (~$2.50).
  `maxCashUsd` returned is the exact computed gross+fees.
- **Entry regimes** (flat only, 18 < seconds-to-close ≤ 120, ≤ 6 cycles per
  market, 0.75 s cooldown):
  - *Edge*: |z| ≥ 0.45, fair in [0.55, 0.90], fair − best ask ≥ 0.015
    (≥ 0.03 when cash < $2).
  - *Churn*: seconds ≤ 90, best ask ≥ 0.93, |z| ≥ 1.2, fair ≥ ask − 0.01.
  - Guards: ask ≤ 0.97, spread ≤ 0.06, fill ≥ minOrderSize, buy gross ≥ $2,
    full immediate exit depth with round-trip loss ≤ $0.45, and an EV gate —
    convergence value at a 25 s horizon net of exit fees must not be worse
    than −$0.02.
  - *Persistence filter*: over the last 12 s of reference gaps, the gap kept
    its sign ≥ 65% of samples and did not shrink below 50% of its
    window-start size. (Ablation: stricter versions of this filter, the EV
    gate and the fair band each cost 55–75% of volume for little cash gain;
    the shipped values are the measured optimum.)
- **Exits** (executable PnL from current bids, incl. partial sells):
  take-profit ≥ +$0.30; catastrophic stop ≤ −$0.85; forced exit at ≤ 22 s to
  close; convergence exit when the average bid reaches fair − 0.005 with
  PnL ≥ +$0.02; hold-value exit when estimated hold value ≤ sell-now +
  $0.03; recycle after 90 s at PnL ≥ −$0.05. If full exit depth vanishes
  near the forced-exit window, dump partially — unless fair ≥ 0.85, where
  keeping the position for a possible $1 settlement is worth more.
- **Endgame.** When ≤ $30 of volume remains to the $1,000 target, only
  near-locked entries (ask ≥ 0.96 and fair ≥ ask) with budget sized to the
  remaining need, protecting cash at the crossing (the ranking key).
- **Robustness.** Any malformed/partial observation, bad book row, stale or
  provisional or future-stamped reference → `{"action": "HOLD"}`; `decide()`
  never raises; the HTTP handler answers 200 with HOLD even on unparseable
  JSON. Reference validity: not provisional, observedAt age ≤ 1.5 s and not
  in the future, targetObservedAt not in the future.

## Verification

- Official smoke test (`yeno-smoke-test.py` against the running bot):
  `contractSmokePassed: true`.
- Fuzz pass: 25 malformed-input cases (missing/null sections, malformed
  book rows, out-of-range prices, string numbers, negative cash, stale /
  provisional / future references, positions present/absent/partial) — all
  returned valid contract-shaped decisions; average `decide()` latency
  0.044 ms against the 200 ms limit.
