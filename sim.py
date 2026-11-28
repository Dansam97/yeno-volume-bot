#!/usr/bin/env python3
"""Monte Carlo replay simulator for the YeNo x Builderr Volume Bot Challenge.

The kit ships no replay harness, so this builds one:

- Synthetic BTC paths at 0.25 s resolution with regime switching
  (persistent trends vs chop, per-market volatility jitter).
- A probability/book model: book mids track the fair value implied by the
  reference gap and remaining time, but from a *lagged* price, plus noise;
  books carry a spread, multi-level depth, thin-book episodes and a
  5-share minimum order size.
- Execution at +250 ms against the next book for the same outcome, both
  fee layers (0.07 * shares * p * (1-p) protocol fee rounded to 5 dp, plus
  the 1% overlay), partial fills, entries blocked in the final 15 s, and
  settlement of leftover inventory (which zeroes that cycle's volume).
- Identical pre-generated path data is replayed to every bot, so the
  control (unmodified House Bot v1) and the candidate see the same books.

Usage:
    python3 sim.py --paths 30 --seed 12345 --bot both
    python3 sim.py --paths 16 --seed 777 --bot mine --set stop_loss_usd=0.25
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import random
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
KIT = HERE.parent / "kit"

MARKET_SECONDS = 300
QUARTERS = MARKET_SECONDS * 4 + 1  # price points per market at 0.25 s
MARKETS_PER_PATH = 288
START_CASH = 10.0
MAX_BUY_CASH = 5.0
TARGET_VOLUME = 1000.0
MIN_ORDER_SIZE = 5.0
BASE_SIGMA = 8.5  # USD per sqrt(second), the book/bot fair-value model
ENTRY_BLOCK_SECONDS = 15.0
EPOCH0 = 1_789_880_000.0


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _hash01(*ints: int) -> float:
    """Deterministic pseudo-random in [0, 1) from integer seeds."""
    h = 0x9E3779B97F4A7C15
    for value in ints:
        h ^= (value + 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF
        h = (h * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
        h ^= h >> 27
    return (h & 0xFFFFFFFFFFFF) / float(0x1000000000000)


def _fees(fills: list[tuple[float, float]]) -> float:
    gross = sum(price * shares for price, shares in fills)
    protocol = sum(0.07 * shares * price * (1 - price) for price, shares in fills)
    return round(protocol + 1e-12, 5) + round(gross * 0.01 + 1e-12, 5)


# ---------------------------------------------------------------------------
# Path generation
# ---------------------------------------------------------------------------
_REGIMES = [
    (0.35, 0.20),   # slow trend up (mu USD/s, weight)
    (0.90, 0.10),   # fast trend up
    (-0.35, 0.20),  # slow trend down
    (-0.90, 0.10),  # fast trend down
    (0.0, 0.40),    # chop
]


def _pick_regime(rng: random.Random) -> float:
    r = rng.random()
    acc = 0.0
    for mu, weight in _REGIMES:
        acc += weight
        if r <= acc:
            return mu
    return 0.0


def gen_path(seed: int) -> list[dict]:
    """Pre-generate one 24 h path: 288 markets of book/price data."""
    rng = random.Random(seed)
    price = rng.uniform(60_000.0, 120_000.0)
    markets: list[dict] = []
    regime_mu = 0.0
    regime_left = 0
    for m in range(MARKETS_PER_PATH):
        if regime_left <= 0:
            regime_mu = _pick_regime(rng)
            regime_left = rng.randint(3, 12)
        regime_left -= 1
        sigma = BASE_SIGMA * rng.uniform(0.7, 1.4)
        target = price
        prices = [0.0] * QUARTERS
        prices[0] = price
        sqrt_dt = math.sqrt(0.25)
        for i in range(1, QUARTERS):
            prices[i] = prices[i - 1] + regime_mu * 0.25 + sigma * sqrt_dt * rng.gauss(0.0, 1.0)
        price = prices[-1]

        # Book mids: fair value from a lagged price + noise, per quarter step.
        mid_yes = [0.5] * QUARTERS
        hs_yes = [0.01] * QUARTERS
        hs_no = [0.01] * QUARTERS
        dep_yes = [200.0] * QUARTERS
        dep_no = [200.0] * QUARTERS
        for i in range(QUARTERS):
            seconds_left = MARKET_SECONDS - i * 0.25
            lag = 1 + int(_hash01(seed, m, i, 7) * 5)  # 1..5 quarters stale
            j = max(0, i - lag)
            denom = BASE_SIGMA * math.sqrt(max(seconds_left, 0.25))
            fair = _norm_cdf((prices[j] - target) / denom)
            noise = rng.gauss(0.0, 0.008)
            mid_yes[i] = min(0.99, max(0.01, fair + noise))
            hs_yes[i] = 0.005 + 0.011 * _hash01(seed, m, i, 11)
            hs_no[i] = 0.005 + 0.011 * _hash01(seed, m, i, 13)
            thin_y = 0.12 if _hash01(seed, m, i, 17) < 0.08 else 1.0
            thin_n = 0.12 if _hash01(seed, m, i, 19) < 0.08 else 1.0
            dep_yes[i] = (50.0 + 450.0 * _hash01(seed, m, i, 23)) * thin_y
            dep_no[i] = (50.0 + 450.0 * _hash01(seed, m, i, 29)) * thin_n
        markets.append(
            {
                "id": f"sim-{seed}-{m}",
                "target": target,
                "open_ts": EPOCH0 + m * MARKET_SECONDS,
                "prices": prices,
                "mid_yes": mid_yes,
                "hs_yes": hs_yes,
                "hs_no": hs_no,
                "dep_yes": dep_yes,
                "dep_no": dep_no,
                "mseed": seed * 100003 + m,
            }
        )
    return markets


_LEVEL_OFFSETS = (0.0, 0.01, 0.025, 0.05)
_LEVEL_SCALES = (1.0, 1.6, 2.4, 3.6)


def build_book(market: dict, idx: int, outcome: str) -> dict:
    """L2 book for one outcome at quarter-step `idx` (deterministic)."""
    if outcome == "YES":
        mid = market["mid_yes"][idx]
        hs = market["hs_yes"][idx]
        dep = market["dep_yes"][idx]
    else:
        mid = 1.0 - market["mid_yes"][idx]
        hs = market["hs_no"][idx]
        dep = market["dep_no"][idx]
    mseed = market["mseed"]
    asks = []
    bids = []
    for lvl, (off, scale) in enumerate(zip(_LEVEL_OFFSETS, _LEVEL_SCALES)):
        jitter = 0.7 + 0.6 * _hash01(mseed, idx, lvl, 31 if outcome == "YES" else 37)
        size = round(dep * scale * jitter, 2)
        ask = mid + hs + off
        bid = mid - hs - off
        if ask < 0.999:
            asks.append([round(ask, 4), size])
        if bid > 0.001:
            bids.append([round(bid, 4), size])
    bids.sort(key=lambda row: -row[0])
    return {"bids": bids, "asks": asks, "minOrderSize": MIN_ORDER_SIZE}


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------
def exec_buy(book: dict, max_cash: float, cash: float) -> dict | None:
    """Walk the ask ladder spending at most min(max_cash, $5, cash) incl fees."""
    budget = min(max_cash, MAX_BUY_CASH, cash)
    if budget <= 0:
        return None
    fills: list[tuple[float, float]] = []
    for price, available in sorted(book["asks"], key=lambda row: row[0]):
        lo, hi, best = 0.0, float(available), 0.0
        for _ in range(22):
            mid_q = 0.5 * (lo + hi)
            trial = fills + [(price, mid_q)]
            gross = sum(p * q for p, q in trial)
            if gross + _fees(trial) <= budget + 1e-9:
                best = mid_q
                lo = mid_q
            else:
                hi = mid_q
        if best > 1e-9:
            fills.append((price, best))
        if best < available - 1e-9:
            break
    shares = sum(q for _, q in fills)
    if shares < MIN_ORDER_SIZE - 1e-9 or shares <= 0:
        return None
    gross = sum(p * q for p, q in fills)
    return {"shares": shares, "gross": gross, "fees": _fees(fills)}


def exec_sell(book: dict, shares: float) -> dict:
    """Walk the bid ladder for as many shares as depth allows."""
    fills: list[tuple[float, float]] = []
    remaining = shares
    for price, available in sorted(book["bids"], key=lambda row: -row[0]):
        take = min(remaining, float(available))
        if take > 0:
            fills.append((price, take))
            remaining -= take
        if remaining <= 1e-9:
            break
    filled = sum(q for _, q in fills)
    gross = sum(p * q for p, q in fills)
    return {"shares": filled, "gross": gross, "fees": _fees(fills) if fills else 0.0}


# ---------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------
def run_path(bot: Any, markets: list[dict]) -> dict:
    cash = START_CASH
    volume = 0.0
    cycles = 0
    settled = 0
    position: dict | None = None
    peak = cash
    max_dd = 0.0
    qualified = False
    cash_at_crossing: float | None = None

    for market in markets:
        target = market["target"]
        open_ts = market["open_ts"]
        # Decisions at integer seconds-to-close from 260 down to 1.
        for seconds in range(260, 0, -1):
            idx = (MARKET_SECONDS - seconds) * 4
            now = open_ts + (MARKET_SECONDS - seconds)
            obs = {
                "schemaVersion": 1,
                "timestamp": now,
                "market": {"id": market["id"], "secondsToClose": seconds},
                "account": {
                    "cashUsd": round(cash, 6),
                    "eligibleVolumeUsd": round(volume, 6),
                    "completedCycles": cycles,
                    "position": position,
                },
                "rules": {
                    "maximumBuyCashUsd": MAX_BUY_CASH,
                    "targetVolumeUsd": TARGET_VOLUME,
                    "evaluationWindowHours": 24,
                    "onePositionAtATime": True,
                    "buyFeesIncludedInMaximum": True,
                },
                "reference": {
                    "btcMidUsd": market["prices"][idx],
                    "openingTargetUsd": target,
                    "observedAt": now - 0.3,
                    "targetObservedAt": open_ts,
                    "targetProvisional": seconds > 298,
                },
                "books": {
                    "YES": build_book(market, idx, "YES"),
                    "NO": build_book(market, idx, "NO"),
                },
            }
            decision = bot.decide(obs)
            action = decision.get("action") if isinstance(decision, dict) else None
            exec_idx = min(idx + 1, QUARTERS - 1)  # +250 ms
            if action == "BUY" and position is None and seconds > ENTRY_BLOCK_SECONDS:
                outcome = decision.get("outcome")
                if outcome in ("YES", "NO"):
                    book = build_book(market, exec_idx, outcome)
                    fill = exec_buy(book, float(decision.get("maxCashUsd", 0) or 0), cash)
                    if fill is not None:
                        cash -= fill["gross"] + fill["fees"]
                        position = {
                            "market_id": market["id"],
                            "outcome": outcome,
                            "shares": fill["shares"],
                            "buy_gross_usd": fill["gross"],
                            "buy_fees_usd": fill["fees"],
                            "sell_gross_usd": 0.0,
                            "sell_fees_usd": 0.0,
                        }
            elif action == "SELL" and position is not None:
                book = build_book(market, exec_idx, position["outcome"])
                fill = exec_sell(book, position["shares"])
                if fill["shares"] > 0:
                    cash += fill["gross"] - fill["fees"]
                    position["sell_gross_usd"] += fill["gross"]
                    position["sell_fees_usd"] += fill["fees"]
                    position["shares"] -= fill["shares"]
                    if position["shares"] <= 1e-9:
                        volume += position["buy_gross_usd"] + position["sell_gross_usd"]
                        cycles += 1
                        position = None
                        if volume >= TARGET_VOLUME and not qualified:
                            qualified = True
                            cash_at_crossing = cash
            if cash > peak:
                peak = cash
            if peak - cash > max_dd:
                max_dd = peak - cash
            if qualified:
                break
        # Market close: leftover inventory settles, adding zero volume.
        if position is not None:
            won = market["prices"][-1] > target
            if (position["outcome"] == "YES") == won:
                cash += position["shares"]
            settled += 1
            position = None
        if qualified:
            break

    return {
        "volume": volume,
        "qualified": qualified,
        "cash": cash_at_crossing if qualified else cash,
        "final_cash": cash,
        "cycles": cycles,
        "settled": settled,
        "max_dd": max_dd,
        "terminal_flat": position is None,
    }


# ---------------------------------------------------------------------------
# Bot loading / reporting
# ---------------------------------------------------------------------------
def load_bot(kind: str, params: dict[str, float] | None):
    if kind == "house":
        spec = importlib.util.spec_from_file_location("house_bot", KIT / "yeno-house-bot-v1.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)  # type: ignore[union-attr]
        return module.HouseBot()
    spec = importlib.util.spec_from_file_location("candidate_bot", HERE / "bot.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module.VolumeBot(params)


def summarize(name: str, results: list[dict]) -> dict:
    volumes = [r["volume"] for r in results]
    cashes = [r["cash"] for r in results]
    summary = {
        "bot": name,
        "paths": len(results),
        "median_volume": round(statistics.median(volumes), 2),
        "best_volume": round(max(volumes), 2),
        "worst_volume": round(min(volumes), 2),
        "qualified_pct": round(100.0 * sum(r["qualified"] for r in results) / len(results), 1),
        "median_cash": round(statistics.median(cashes), 2),
        "median_cycles": round(statistics.median([r["cycles"] for r in results]), 1),
        "median_settled": round(statistics.median([r["settled"] for r in results]), 1),
        "median_max_dd": round(statistics.median([r["max_dd"] for r in results]), 2),
        "terminal_flat": sum(r["terminal_flat"] for r in results),
    }
    print(json.dumps(summary, indent=2))
    return summary


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--paths", type=int, default=30)
    parser.add_argument("--seed", type=int, default=12345)
    parser.add_argument("--bot", choices=["house", "mine", "both"], default="both")
    parser.add_argument("--set", action="append", default=[], help="param=value overrides for the candidate bot")
    args = parser.parse_args()

    params: dict[str, float] = {}
    for item in args.set:
        key, _, value = item.partition("=")
        params[key] = float(value)

    kinds = ["house", "mine"] if args.bot == "both" else [args.bot]
    collected: dict[str, list[dict]] = {kind: [] for kind in kinds}
    for i in range(args.paths):
        seed = args.seed + i * 7919
        markets = gen_path(seed)
        for kind in kinds:
            bot = load_bot(kind, params or None)
            collected[kind].append(run_path(bot, markets))
        print(f"path {i + 1}/{args.paths} done", file=sys.stderr)
    for kind in kinds:
        summarize(kind, collected[kind])


if __name__ == "__main__":
    main()
