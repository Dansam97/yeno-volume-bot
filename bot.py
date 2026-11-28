#!/usr/bin/env python3
"""YeNo x Builderr Volume Bot Challenge entry.

Strategy: full-ceiling dynamic sizing (spend close to min($5, cash) per BUY
by walking the ask ladder, instead of the house bot's fixed 5 shares),
fair-value entries driven by the BTC reference gap, fast recycling exits,
and a cash-protecting endgame once eligible volume nears the $1,000 target.

Standard library only. Exposes POST /decide on 127.0.0.1:8080.
Every malformed or partial observation returns {"action": "HOLD"}.
"""

from __future__ import annotations

import json
import math
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

# ---------------------------------------------------------------------------
# Parameters (tuned against the local Monte Carlo replay simulator, sim.py)
# ---------------------------------------------------------------------------
PARAMS: dict[str, float] = {
    "sigma_frac": 0.000106,        # BTC vol per sqrt(second), fraction of price
    "entry_max_seconds": 120.0,    # earliest entry (seconds to close)
    "entry_min_seconds": 18.0,     # latest entry (hard block is 15 s)
    "z_min_edge": 0.45,            # min |z| for a fair-value edge entry
    "min_edge": 0.015,             # min fair - ask for an edge entry
    "min_fair": 0.55,              # edge entries only on a real favourite
    "max_fair_edge": 0.90,         # ... but not at extreme prices (churn's job)
    "max_ask": 0.97,               # never pay more than this
    "max_spread": 0.06,            # skip books wider than this on entry side
    "churn_seconds": 90.0,         # late-market churn regime window
    "churn_min_ask": 0.93,         # churn only near lock-in prices ...
    "churn_z": 1.2,                # ... with a strong gap ...
    "churn_fair_slack": 0.01,      # ... and fair >= ask - slack
    "max_roundtrip_loss": 0.45,    # entry needs an immediate exit this cheap
    "max_cycles_per_market": 6,
    "cooldown_seconds": 0.75,
    "min_buy_gross": 2.0,          # skip dust cycles
    "ev_exit_seconds": 25.0,       # convergence horizon for the entry EV gate
    "ev_min_usd": -0.02,           # block only clearly negative-EV entries
    "profit_take_usd": 0.30,       # exit at this cycle profit
    "catastrophic_stop_usd": 0.85, # hard PnL stop, backstop only
    "hold_margin_usd": 0.03,       # exit when holding is worth <= this extra
    "persist_window": 12.0,        # gap-history window for the entry filter
    "persist_sign_frac": 0.65,     # gap must keep its sign this consistently
    "persist_gap_ratio": 0.5,      # ... and not shrink below this fraction
    "converge_slack": 0.005,       # exit when the bid reaches fair - slack
    "converge_min_pnl": 0.02,
    "min_hold_seconds": 2.0,       # no value exit before this
    "forced_exit_seconds": 22.0,   # always exit by here (margin before close)
    "recycle_seconds": 90.0,       # recycle stale positions near breakeven
    "recycle_max_loss": 0.05,
    "max_ref_age": 1.5,
    "endgame_remaining": 30.0,     # below this volume left, protect cash
    "endgame_min_ask": 0.96,
    "low_cash": 2.0,               # below this cash, demand a bigger edge
    "low_cash_min_edge": 0.03,
}


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _levels(rows: Any, *, reverse: bool) -> list[tuple[float, float]]:
    output: list[tuple[float, float]] = []
    for row in rows if isinstance(rows, list) else []:
        try:
            price, size = float(row[0]), float(row[1])
        except (IndexError, TypeError, ValueError):
            continue
        if 0 < price < 1 and size > 0:
            output.append((price, size))
    return sorted(output, reverse=reverse)


def _fees(fills: list[tuple[float, float]]) -> float:
    """Protocol fee (5-dp rounding) + 1% overlay, same shape as the kit."""
    gross = sum(price * shares for price, shares in fills)
    protocol = sum(0.07 * shares * price * (1 - price) for price, shares in fills)
    return round(protocol + 1e-12, 5) + round(gross * 0.01 + 1e-12, 5)


def _sell_proceeds(bids: Any, shares: float) -> tuple[float, float] | None:
    """(gross, fees) to sell exactly `shares`, or None if depth is short."""
    remaining = shares
    fills: list[tuple[float, float]] = []
    for price, available in _levels(bids, reverse=True):
        quantity = min(remaining, available)
        fills.append((price, quantity))
        remaining -= quantity
        if remaining <= 1e-9:
            break
    if remaining > 1e-9:
        return None
    return sum(p * q for p, q in fills), _fees(fills)


def _max_affordable(asks: Any, budget: float) -> tuple[float, float, float]:
    """Largest share count whose gross+fees fit `budget`.

    Returns (shares, gross, fees); shares is 0.0 when nothing is affordable.
    """
    levels = _levels(asks, reverse=False)
    fills: list[tuple[float, float]] = []
    shares = 0.0
    for price, available in levels:
        # Try the whole level, then bisect down to what fits.
        lo, hi = 0.0, available
        best = 0.0
        for _ in range(24):
            mid = 0.5 * (lo + hi)
            trial = fills + [(price, mid)]
            gross = sum(p * q for p, q in trial)
            if gross + _fees(trial) <= budget + 1e-9:
                best = mid
                lo = mid
            else:
                hi = mid
        if best > 1e-9:
            fills.append((price, best))
            shares += best
        if best < available - 1e-9:
            break
    gross = sum(p * q for p, q in fills)
    return shares, gross, _fees(fills)


class VolumeBot:
    def __init__(self, params: dict[str, float] | None = None) -> None:
        self.p = dict(PARAMS)
        if params:
            self.p.update(params)
        self.market_id: str | None = None
        self.position_was_open = False
        self.completed_cycles = 0
        self.last_flat_at = -math.inf
        self.last_buy_attempt_at = -math.inf
        self.position_since = -math.inf
        self.position_key: tuple[Any, ...] | None = None
        self.gap_hist: list[tuple[float, float]] = []
        self.last_exit_reason: str | None = None  # diagnostics only

    def _sell(self, reason: str) -> dict[str, Any]:
        self.last_exit_reason = reason
        return {"action": "SELL"}

    # -- public entry point -------------------------------------------------
    def decide(self, observation: dict[str, Any]) -> dict[str, Any]:
        try:
            if not isinstance(observation, dict):
                return {"action": "HOLD"}
            return self._decide(observation)
        except Exception:
            return {"action": "HOLD"}

    # -- helpers ------------------------------------------------------------
    def _reference(self, observation: dict[str, Any], now: float) -> tuple[float, float] | None:
        """Return (gap_usd, sigma_usd) from a trustworthy reference, else None."""
        reference = observation.get("reference")
        if not isinstance(reference, dict):
            return None
        if bool(reference.get("targetProvisional", True)):
            return None
        observed_at = float(reference.get("observedAt", -math.inf))
        if now - observed_at > self.p["max_ref_age"] or observed_at > now + 1e-9:
            return None
        if float(reference.get("targetObservedAt", math.inf)) > now + 1e-9:
            return None
        mid = float(reference["btcMidUsd"])
        target = float(reference["openingTargetUsd"])
        if mid <= 0 or target <= 0:
            return None
        return mid - target, self.p["sigma_frac"] * mid

    def _persistent(self, now: float, gap: float) -> bool:
        """True when the reference gap has held its sign and size recently.

        The benchmark's first improvement hint: only trade a signal that is
        persistent rather than choppy. Uses the gap history this bot has
        observed during the current market.
        """
        p = self.p
        window = p["persist_window"]
        samples = [(t, g) for (t, g) in self.gap_hist if now - t <= window + 1e-9]
        if not samples or samples[0][0] > now - window + 2.0:
            return False  # not enough history in this market yet
        if gap == 0:
            return False
        sign = 1.0 if gap > 0 else -1.0
        same = sum(1 for _, g in samples if g * sign > 0)
        if same / len(samples) < p["persist_sign_frac"]:
            return False
        gap_then = samples[0][1]
        if gap_then * sign <= 0:
            return False
        return abs(gap) >= p["persist_gap_ratio"] * abs(gap_then)

    # -- main logic ---------------------------------------------------------
    def _decide(self, observation: dict[str, Any]) -> dict[str, Any]:
        p = self.p
        market = observation["market"]
        account = observation["account"]
        books = observation["books"]
        now = float(observation["timestamp"])
        seconds = float(market["secondsToClose"])
        market_id = str(market["id"])
        position = account.get("position")

        if market_id != self.market_id:
            self.market_id = market_id
            self.position_was_open = False
            self.completed_cycles = 0
            self.last_flat_at = -math.inf
            self.last_buy_attempt_at = -math.inf
            self.position_key = None
            self.gap_hist = []

        # Track the reference gap through the market: the entry filter
        # needs to know whether the signal is persistent or just chop.
        ref_now = self._reference(observation, now)
        if ref_now is not None:
            self.gap_hist.append((now, ref_now[0]))
            if len(self.gap_hist) > 400:
                self.gap_hist = self.gap_hist[-400:]

        if position is None and self.position_was_open:
            self.completed_cycles += 1
            self.last_flat_at = now
        self.position_was_open = position is not None

        if position is not None:
            return self._manage_position(observation, position, books, now, seconds)
        return self._maybe_enter(observation, account, books, now, seconds)

    def _manage_position(
        self,
        observation: dict[str, Any],
        position: dict[str, Any],
        books: Any,
        now: float,
        seconds: float,
    ) -> dict[str, Any]:
        p = self.p
        side = str(position["outcome"])
        shares = float(position["shares"])
        key = (str(position.get("market_id")), side, float(position.get("buy_gross_usd", 0.0)))
        if key != self.position_key:
            self.position_key = key
            self.position_since = now

        book = books.get(side, {}) if isinstance(books, dict) else {}
        executable = _sell_proceeds(book.get("bids", []), shares)
        paid = float(position["buy_gross_usd"]) + float(position["buy_fees_usd"])
        received = float(position.get("sell_gross_usd", 0.0)) - float(position.get("sell_fees_usd", 0.0))

        # Reference state for thesis / convergence exits.
        signed_z: float | None = None
        fair_own: float | None = None
        ref = self._reference(observation, now)
        if ref is not None:
            gap, sigma = ref
            z = gap / max(sigma * math.sqrt(max(seconds, 1.0)), 1e-9)
            fair_yes = _norm_cdf(z)
            fair_own = fair_yes if side == "YES" else 1.0 - fair_yes
            signed_z = z if side == "YES" else -z

        if executable is not None:
            sell_gross, sell_fees = executable
            pnl = received + sell_gross - sell_fees - paid
            if pnl >= p["profit_take_usd"] - 1e-9:
                return self._sell("take_profit")
            if pnl <= -p["catastrophic_stop_usd"] + 1e-9:
                return self._sell("stop")
            if seconds <= p["forced_exit_seconds"] + 1e-9:
                return self._sell("forced")
            # Convergence exit: the bid has caught up with fair value, so
            # the remaining upside is settlement risk, not edge.
            if (
                fair_own is not None
                and shares > 0
                and sell_gross / shares >= fair_own - p["converge_slack"]
                and pnl >= p["converge_min_pnl"]
            ):
                return self._sell("converge")
            # Hold-value exit: if the gap simply persists, fair value at
            # the exit horizon is what holding can still earn. When that is
            # no better than selling into the current bid (plus a margin),
            # the thesis is spent -- recycle the capital instead of riding
            # noise down. (PnL-based stops cannot work here: round-trip
            # friction is larger than the fair moves they must tolerate.)
            if (
                ref is not None
                and now - self.position_since >= p["min_hold_seconds"]
            ):
                gap_v, sigma_v = ref
                horizon = min(seconds, p["ev_exit_seconds"])
                fair_exit = _norm_cdf(
                    gap_v / max(sigma_v * math.sqrt(max(horizon, 1.0)), 1e-9)
                )
                if side == "NO":
                    fair_exit = 1.0 - fair_exit
                asks_l = _levels(book.get("asks", []), reverse=False)
                bids_l = _levels(book.get("bids", []), reverse=True)
                if asks_l and bids_l:
                    half_spread = max((asks_l[0][0] - bids_l[0][0]) / 2.0, 0.0)
                    exit_price = max(fair_exit - half_spread, 0.01)
                    est_hold = shares * exit_price - (
                        shares * 0.07 * exit_price * (1.0 - exit_price)
                        + shares * exit_price * 0.01
                    )
                    if est_hold <= (sell_gross - sell_fees) + p["hold_margin_usd"]:
                        return self._sell("value")
            if now - self.position_since >= p["recycle_seconds"] and pnl >= -p["recycle_max_loss"]:
                return self._sell("recycle")
        else:
            # No full exit depth. Near the close, dump what we can rather
            # than ride a likely loser into settlement (which zeroes the
            # cycle's volume anyway); keep winners for the $1 settlement.
            if seconds <= p["forced_exit_seconds"] + 8.0:
                bids = _levels(book.get("bids", []), reverse=True)
                if bids:
                    ref = self._reference(observation, now)
                    fair_own = None
                    if ref is not None:
                        gap, sigma = ref
                        z = gap / max(sigma * math.sqrt(max(seconds, 1.0)), 1e-9)
                        fair_yes = _norm_cdf(z)
                        fair_own = fair_yes if side == "YES" else 1.0 - fair_yes
                    if fair_own is None or fair_own < 0.85:
                        return self._sell("dump")
            return {"action": "HOLD"}

        return {"action": "HOLD"}

    def _maybe_enter(
        self,
        observation: dict[str, Any],
        account: dict[str, Any],
        books: Any,
        now: float,
        seconds: float,
    ) -> dict[str, Any]:
        p = self.p
        if self.completed_cycles >= p["max_cycles_per_market"]:
            return {"action": "HOLD"}
        if now - self.last_flat_at < p["cooldown_seconds"] - 1e-9:
            return {"action": "HOLD"}
        if now - self.last_buy_attempt_at < p["cooldown_seconds"] - 1e-9:
            return {"action": "HOLD"}
        if not (p["entry_min_seconds"] < seconds <= p["entry_max_seconds"]):
            return {"action": "HOLD"}

        ref = self._reference(observation, now)
        if ref is None:
            return {"action": "HOLD"}
        gap, sigma = ref
        z = gap / max(sigma * math.sqrt(max(seconds, 1.0)), 1e-9)
        fair_yes = _norm_cdf(z)
        side = "YES" if gap >= 0 else "NO"
        fair = fair_yes if side == "YES" else 1.0 - fair_yes

        if not self._persistent(now, gap):
            return {"action": "HOLD"}

        book = books.get(side, {}) if isinstance(books, dict) else {}
        asks = _levels(book.get("asks", []), reverse=False)
        bids = _levels(book.get("bids", []), reverse=True)
        if not asks or not bids:
            return {"action": "HOLD"}
        best_ask = asks[0][0]
        if best_ask > p["max_ask"] + 1e-9:
            return {"action": "HOLD"}
        if best_ask - bids[0][0] > p["max_spread"] + 1e-9:
            return {"action": "HOLD"}

        cash = float(account["cashUsd"])
        ceiling = min(cash, float(observation["rules"]["maximumBuyCashUsd"]))
        if ceiling <= 0:
            return {"action": "HOLD"}

        # Endgame: once little volume remains, only near-locked cycles and
        # only enough size to cover what is left.
        target = float(observation["rules"].get("targetVolumeUsd", 1000.0))
        eligible = float(account.get("eligibleVolumeUsd", 0.0))
        remaining = target - eligible
        endgame = remaining <= p["endgame_remaining"]
        budget = ceiling
        if endgame:
            if best_ask < p["endgame_min_ask"] or fair < best_ask - 1e-9:
                return {"action": "HOLD"}
            budget = min(ceiling, remaining / max(2.0 * best_ask, 1e-9) * best_ask + 1.0)

        # Entry regimes.
        edge_needed = p["min_edge"] if cash >= p["low_cash"] else p["low_cash_min_edge"]
        edge_ok = (
            abs(z) >= p["z_min_edge"]
            and fair - best_ask >= edge_needed
            and p["min_fair"] <= fair <= p["max_fair_edge"]
        )
        churn_ok = (
            seconds <= p["churn_seconds"]
            and best_ask >= p["churn_min_ask"]
            and abs(z) >= p["churn_z"]
            and fair >= best_ask - p["churn_fair_slack"]
        )
        if not (edge_ok or churn_ok):
            return {"action": "HOLD"}

        # Full-ceiling dynamic sizing from the ask ladder.
        shares, gross, fees = _max_affordable(book.get("asks", []), budget)
        min_order = float(book.get("minOrderSize", 0.0) or 0.0)
        if shares < max(min_order, 1e-9) - 1e-9 or shares <= 0:
            return {"action": "HOLD"}
        if not endgame and gross < p["min_buy_gross"]:
            return {"action": "HOLD"}

        # The exit must exist right now and be cheap (house-bot style guard,
        # but evaluated at our dynamic size).
        immediate_exit = _sell_proceeds(book.get("bids", []), shares)
        if immediate_exit is None:
            return {"action": "HOLD"}
        sell_gross, sell_fees = immediate_exit
        roundtrip_loss = (gross + fees) - (sell_gross - sell_fees)
        if roundtrip_loss > p["max_roundtrip_loss"] + 1e-9:
            return {"action": "HOLD"}

        # EV gate: if the gap simply persists, fair value converges toward
        # 0/1 as the clock decays. The position must be worth more at the
        # exit horizon, net of estimated exit fees, than the round trip in.
        horizon = min(seconds, p["ev_exit_seconds"])
        fair_exit = _norm_cdf(gap / max(sigma * math.sqrt(max(horizon, 1.0)), 1e-9))
        if side == "NO":
            fair_exit = 1.0 - fair_exit
        half_spread = max((best_ask - bids[0][0]) / 2.0, 0.0)
        exit_price = max(fair_exit - half_spread, 0.01)
        est_sell_fees = (
            shares * 0.07 * exit_price * (1.0 - exit_price)
            + shares * exit_price * 0.01
        )
        if shares * exit_price - est_sell_fees - (gross + fees) < p["ev_min_usd"]:
            return {"action": "HOLD"}

        self.last_buy_attempt_at = now
        return {
            "action": "BUY",
            "outcome": side,
            "maxCashUsd": round(gross + fees, 6),
        }


BOT = VolumeBot()


def decide(observation: dict[str, Any]) -> dict[str, Any]:
    return BOT.decide(observation)


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/decide":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            response = BOT.decide(json.loads(self.rfile.read(length)))
            body = json.dumps(response, separators=(",", ":")).encode()
        except Exception:
            body = json.dumps({"action": "HOLD"}, separators=(",", ":")).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format: str, *_args: Any) -> None:
        return


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 8080), Handler).serve_forever()
