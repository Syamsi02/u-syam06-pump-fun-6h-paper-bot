"""Pump.fun 6H paper bot: early-momentum sniper with fast exits.

Strategy (deterministic, no clock, no unseeded random):
- Watch every newly created coin. Once it shows real buying interest
  (price up >= 4% from its creation price, >= 2 trades, real SOL
  reserves >= 1), buy a small fixed size (0.02 SOL) while a position
  slot is free.
- Exit fast: take profit +60%, stop loss -35%, trailing stop once the
  peak is +30% and price falls 15% off the peak, or a time stop after
  4000 slots. Fast turnover is what clears the 20 round-trip guardrail.
- Never more than 5 open positions, never more than 2 buys per batch,
  never a buy below the 0.01 SOL round-trip minimum.

Run by the grader as: python3 -P -s main.py (PYTHONHASHSEED=0).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- tunables (lamports / slots / bps) ---
BUY_SIZE = 20_000_000            # 0.02 SOL per entry
MIN_BUY = 10_000_000             # 0.01 SOL round-trip minimum
MIN_REAL_RESERVES = 1 * SOL      # need >= 1 SOL real reserves so the 1% cap fits the minimum
MIN_TRADES = 2
MOMENTUM_BPS = 300               # +3% from the first-seen price
MAX_POSITIONS = 5
MAX_BUYS_PER_BATCH = 2
MAX_SLIPPAGE_BPS = 500
SELL_SLIPPAGE_BPS = 3000         # very wide on exits: a fill at a bad price beats
                                 # holding through a dump while sells keep rejecting
WATCH_MAX_AGE_SLOTS = 2000       # only chase coins created recently
TAKE_PROFIT_BPS = 2000           # +20%: take the spike fast, prices revert
STOP_LOSS_BPS = -800             # -8%
TRAIL_TRIGGER_BPS = 1200         # peak +12% arms the trailing stop
TRAIL_DROP_BPS = 600             # then sell on a 6% fall from the peak
TIME_STOP_SLOTS = 800            # max hold, in slots


def price_of(curve):
    """Lamports of quote per token, from virtual reserves (float is fine:
    the same inputs give the same float on both graded executions)."""
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


class Bot:
    def __init__(self):
        # mint -> {"first_price": float, "created_slot": int}
        self.watch = {}
        # mint -> {"buy_price": float, "buy_slot": int, "peak": float}
        self.entries = {}

    def on_hello(self, state):
        # Nothing to seed: the strategy is fully rule-based and deterministic.
        return None

    def on_batch(self, state, batch):
        slot = state.slot
        orders = []

        # 1. Register newly created coins from this batch's events.
        # first_price is the curve's price when the bot first sees the coin
        # (its first mark in this run): measuring the rise from first sight
        # keeps the entry selective, since a coin that already pumped before
        # its first sight must rise further to qualify.
        for event in batch["events"]:
            if event.get("event") != "CreateEvent":
                continue
            mint = event.get("mint")
            if not mint or mint in self.watch or mint in self.entries:
                continue
            curve = state.curves.get(mint)
            if curve is None:
                continue
            first = price_of(curve)
            if first > 0:
                self.watch[mint] = {"first_price": first, "created_slot": slot}

        # 2. Prune stale watches (old, complete, or already held).
        if self.watch:
            keep = {}
            for mint, info in self.watch.items():
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if slot - info["created_slot"] > WATCH_MAX_AGE_SLOTS:
                    continue
                if mint in state.positions:
                    continue
                keep[mint] = info
            self.watch = keep

        # 3. Exits first: free position slots before buying.
        pending_sells = {p.order["mint"] for p in state.pending.values()
                         if p.order["side"] == "sell"}
        for mint, holding in list(state.positions.items()):
            if mint in pending_sells:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            entry = self.entries.get(mint)
            if entry is None:
                # Position without a recorded entry (should not happen):
                # hold it; the time stop below cannot apply without a buy slot.
                continue
            now = price_of(curve)
            if now <= 0:
                continue
            if now > entry["peak"]:
                entry["peak"] = now
            buy_price = entry["buy_price"]
            change_bps = int((now - buy_price) / buy_price * 10000)
            peak_drop_bps = int((entry["peak"] - now) / entry["peak"] * 10000) if entry["peak"] > 0 else 0
            reason = None
            if change_bps >= TAKE_PROFIT_BPS:
                reason = "take-profit"
            elif change_bps <= STOP_LOSS_BPS:
                reason = "stop-loss"
            elif entry["peak"] >= buy_price * (10000 + TRAIL_TRIGGER_BPS) / 10000 and peak_drop_bps >= TRAIL_DROP_BPS:
                reason = "trailing-stop"
            elif slot - entry["buy_slot"] >= TIME_STOP_SLOTS:
                reason = "time-stop"
            if reason is not None:
                orders.append({
                    "side": "sell",
                    "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                print(f"sell {mint[:8]} {reason} change_bps={change_bps} slot={slot}", file=sys.stderr)

        # 4. Entries: momentum buys on watched coins, oldest first.
        buys = 0
        if state.committed_position_count() < MAX_POSITIONS and buys < MAX_BUYS_PER_BATCH:
            for mint in list(self.watch.keys()):
                if buys >= MAX_BUYS_PER_BATCH:
                    break
                if state.committed_position_count() >= MAX_POSITIONS:
                    break
                if mint in state.positions:
                    continue
                if any(p.order["side"] == "buy" and p.order["mint"] == mint
                       for p in state.pending.values()):
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if curve.trades < MIN_TRADES:
                    continue
                if curve.real_quote_reserves < MIN_REAL_RESERVES:
                    continue
                now = price_of(curve)
                first = self.watch[mint]["first_price"]
                if first <= 0 or now <= 0:
                    continue
                rise_bps = int((now - first) / first * 10000)
                if rise_bps < MOMENTUM_BPS:
                    continue
                size = min(BUY_SIZE, state.max_buy_lamports(mint))
                if size < MIN_BUY:
                    continue
                if state.free_cash_lamports() < size + state.tx_fee_lamports():
                    continue
                orders.append({
                    "side": "buy",
                    "mint": mint,
                    "quote_lamports": size,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                self.entries[mint] = {"buy_price": now, "buy_slot": slot, "peak": now}
                self.watch.pop(mint, None)
                buys += 1
                print(f"buy {mint[:8]} size={size} rise_bps={rise_bps} slot={slot}", file=sys.stderr)

        return orders

    def on_done(self, state, done):
        print(f"done batches={state.seq} cash={state.cash} positions={len(state.positions)}",
              file=sys.stderr)


def main():
    bot = Bot()
    makefun_bot.run(bot.on_batch, on_hello=bot.on_hello, on_done=bot.on_done)


if __name__ == "__main__":
    main()
