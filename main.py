"""Pump.fun paper-trading bot: early-curve lottery tickets, pyramided.

Hello, batch, orders, slot: the harness sends one batch per slot and this
bot answers with orders.  Dev-window study showed the only reliably
positive pocket is very young coins in their first minutes, right as the
real SOL reserve first reaches a few SOL on mostly buy flow: most die
quickly, a minority run hard.  The order cap (1% of real reserve) makes
the first tranche tiny, so the bot adds a fresh tranche every few dozen
slots while price and buy flow hold up, letting position size grow with
the reserve itself.  Exits: take-profit, trailing stop, hard stop,
creator dump, staleness, time stop.  Paper money only.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

SOL = 1_000_000_000

P = {
    "cross_real": 2 * SOL,      # first reach of this real reserve = entry trigger
    "max_age": 1200,            # slots since creation for a fresh entry
    "min_buy_share": 0.80,      # buy share of volume since creation
    "max_creator_buy": 10 * SOL,
    "candidate_ttl": 700,       # slots a queued candidate stays enterable
    "max_chase": 0.45,          # price run since crossing that voids a candidate
    "size_frac": 0.95,          # fraction of the 1%-of-reserve cap per tranche
    "max_tranche": 60 * SOL // 100,
    "min_tranche": 11 * SOL // 1000,
    "max_position_cost": 140 * SOL // 100,
    "add_every": 35,            # slots between pyramid tranches
    "add_min_gain": -0.08,      # price vs avg cost needed to keep adding
    "add_buy_share": 0.55,      # recent-window buy share needed to add
    "recent": 600,              # recent flow window, slots
    "take_profit": 0.50,
    "trail_arm": 0.30,
    "trail_gap": 0.18,
    "stop_loss": -0.25,
    "time_stop": 3200,
    "stale_slots": 1400,
    "slippage_bps": 3000,
}


class Coin:
    __slots__ = ("mint", "created", "creator", "buy_vol", "sell_vol", "buyers",
                 "creator_buy", "creator_sold", "cross_slot", "cross_price",
                 "recent", "last_trade_slot", "entered")

    def __init__(self, mint):
        self.mint = mint
        self.created = None
        self.creator = None
        self.buy_vol = 0
        self.sell_vol = 0
        self.buyers = set()
        self.creator_buy = 0
        self.creator_sold = False
        self.cross_slot = None
        self.cross_price = None
        self.recent = deque()   # (slot, is_buy, sol)
        self.last_trade_slot = -1
        self.entered = False


class Position:
    __slots__ = ("entry_slot", "peak_price", "last_add_slot", "selling")

    def __init__(self, slot, price):
        self.entry_slot = slot
        self.peak_price = price
        self.last_add_slot = slot
        self.selling = False


class Strategy:
    def __init__(self):
        self.coins = {}
        self.positions = {}
        self.pending_buys = set()
        self.candidates = set()
        self.exit_reasons = {}

    def _coin(self, mint):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint)
            self.coins[mint] = c
        return c

    def ingest(self, batch):
        slot = batch["slot"]
        for e in batch["events"]:
            kind = e["event"]
            c = self._coin(e["mint"])
            if kind == "CreateEvent":
                c.created = e["slot"]
                c.creator = e.get("creator") or e.get("user")
            elif kind == "TradeEvent":
                sol = int(e["sol_amount"])
                if e["is_buy"]:
                    c.buy_vol += sol
                    if e.get("user"):
                        c.buyers.add(e["user"])
                    if c.creator and e.get("user") == c.creator:
                        c.creator_buy += sol
                else:
                    c.sell_vol += sol
                    if c.creator and e.get("user") == c.creator:
                        c.creator_sold = True
                c.recent.append((e["slot"], bool(e["is_buy"]), sol))
                c.last_trade_slot = e["slot"]
                real = int(e["real_quote_reserves"])
                if c.cross_slot is None and real >= P["cross_real"]:
                    vt = int(e["virtual_token_reserves"])
                    vq = int(e["virtual_quote_reserves"])
                    c.cross_slot = e["slot"]
                    c.cross_price = vq / vt if vt else None
                    self.candidates.add(e["mint"])
            horizon = slot - P["recent"]
            while c.recent and c.recent[0][0] < horizon:
                c.recent.popleft()
        for f in batch["fills"]:
            if f["side"] == "buy":
                self.pending_buys.discard(f["mint"])
            if f["side"] == "sell" and f["mint"] in self.positions:
                self.positions[f["mint"]].selling = False

    def recent_buy_share(self, c, slot):
        horizon = slot - P["recent"]
        bv = sv = 0
        for s, is_buy, sol in c.recent:
            if s < horizon:
                continue
            if is_buy:
                bv += sol
            else:
                sv += sol
        if bv + sv == 0:
            return 0.0, 0
        return bv / (bv + sv), bv

    def candidate_score(self, state, mint, slot):
        c = self.coins.get(mint)
        curve = state.curves.get(mint)
        if c is None or curve is None or curve.complete:
            return None
        if c.entered or c.created is None or c.cross_slot is None:
            return None
        if slot - c.created > P["max_age"]:
            return None
        if slot - c.cross_slot > P["candidate_ttl"]:
            return None
        if c.creator_sold or c.creator_buy > P["max_creator_buy"]:
            return None
        total = c.buy_vol + c.sell_vol
        if total <= 0 or c.buy_vol / total < P["min_buy_share"]:
            return None
        if not curve.virtual_token_reserves:
            return None
        price = curve.virtual_quote_reserves / curve.virtual_token_reserves
        if c.cross_price and price > c.cross_price * (1 + P["max_chase"]):
            return None
        if curve.real_quote_reserves < P["cross_real"] * 0.7:
            return None
        # faster reserve growth and broader buying score higher
        age = max(slot - c.created, 1)
        speed = curve.real_quote_reserves / age
        mode = P.get("score_mode", "speed")
        if mode == "slow":
            return -speed
        if mode == "buyers":
            return float(len(c.buyers))
        if mode == "real":
            return float(curve.real_quote_reserves)
        if mode == "first":
            return float(-c.cross_slot)
        return speed * (1.0 + min(len(c.buyers), 25) / 25.0)

    def tranche(self, state, mint):
        cap = state.max_buy_lamports(mint)
        return min(int(cap * P["size_frac"]), P["max_tranche"])

    def on_batch(self, state, batch):
        slot = batch["slot"]
        self.ingest(batch)
        orders = []

        for mint in list(self.positions):
            if mint not in state.positions and mint not in self.pending_buys:
                del self.positions[mint]
        for mint in state.positions:
            if mint not in self.positions:
                curve = state.curves.get(mint)
                price = (curve.virtual_quote_reserves / curve.virtual_token_reserves
                         if curve and curve.virtual_token_reserves else 0.0)
                self.positions[mint] = Position(slot, price)

        # exits
        for mint in sorted(self.positions):
            holding = state.positions.get(mint)
            if holding is None:
                continue
            meta = self.positions[mint]
            curve = state.curves.get(mint)
            if curve is None or not curve.virtual_token_reserves:
                continue
            price = curve.virtual_quote_reserves / curve.virtual_token_reserves
            meta.peak_price = max(meta.peak_price, price)
            avg_cost = holding.cost_lamports / max(holding.token_amount, 1)
            gain = price / avg_cost - 1.0 if avg_cost > 0 else 0.0
            peak_gain = meta.peak_price / avg_cost - 1.0 if avg_cost > 0 else 0.0
            c = self.coins.get(mint)
            reason = None
            if curve.complete:
                reason = "complete"
            elif gain >= P["take_profit"]:
                reason = "take_profit"
            elif gain <= P["stop_loss"]:
                reason = "stop_loss"
            elif peak_gain >= P["trail_arm"] and price <= meta.peak_price * (1 - P["trail_gap"]):
                reason = "trailing"
            elif c is not None and c.creator_sold and gain < P.get("creator_dump_gain", 0.10):
                reason = "creator_dump"
            elif c is not None and slot - c.last_trade_slot > P["stale_slots"]:
                reason = "stale"
            elif slot - meta.entry_slot > P["time_stop"]:
                reason = "time_stop"
            if reason and not meta.selling:
                self.exit_reasons[reason] = self.exit_reasons.get(reason, 0) + 1
                meta.selling = True
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": holding.token_amount,
                               "max_slippage_bps": P["slippage_bps"]})

        selling = {o["mint"] for o in orders}
        max_positions = state.hello["caps"]["max_open_positions"]
        open_count = state.committed_position_count() - len(selling)
        free_cash = state.free_cash_lamports()

        # pyramid: a fresh tranche while the coin still behaves
        for mint in sorted(self.positions):
            if mint in selling or mint in self.pending_buys:
                continue
            meta = self.positions[mint]
            holding = state.positions.get(mint)
            if holding is None:
                continue
            if slot - meta.last_add_slot < P["add_every"]:
                continue
            if holding.cost_lamports >= P["max_position_cost"]:
                continue
            curve = state.curves.get(mint)
            c = self.coins.get(mint)
            if curve is None or c is None or curve.complete:
                continue
            if not curve.virtual_token_reserves:
                continue
            price = curve.virtual_quote_reserves / curve.virtual_token_reserves
            avg_cost = holding.cost_lamports / max(holding.token_amount, 1)
            if avg_cost <= 0 or price / avg_cost - 1.0 < P["add_min_gain"]:
                continue
            share, _ = self.recent_buy_share(c, slot)
            if share < P["add_buy_share"]:
                continue
            size = min(self.tranche(state, mint),
                       P["max_position_cost"] - holding.cost_lamports)
            if size < P["min_tranche"] or size > free_cash:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": size,
                           "max_slippage_bps": P["slippage_bps"]})
            self.pending_buys.add(mint)
            meta.last_add_slot = slot
            free_cash -= size

        # fresh entries from queued candidates, best score first
        if open_count < max_positions:
            cands = []
            for mint in list(self.candidates):
                c = self.coins[mint]
                if c.entered or slot - c.cross_slot > P["candidate_ttl"]:
                    self.candidates.discard(mint)
                    continue
                if mint in self.positions or mint in self.pending_buys:
                    continue
                score = self.candidate_score(state, mint, slot)
                if score is not None:
                    cands.append((score, mint))
            cands.sort(reverse=True)
            for score, mint in cands:
                if open_count >= max_positions:
                    break
                size = self.tranche(state, mint)
                if size < P["min_tranche"] or size > free_cash:
                    continue
                curve = state.curves[mint]
                price = curve.virtual_quote_reserves / curve.virtual_token_reserves
                orders.append({"side": "buy", "mint": mint, "quote_lamports": size,
                               "max_slippage_bps": P["slippage_bps"]})
                self.pending_buys.add(mint)
                self.positions[mint] = Position(slot, price)
                self.coins[mint].entered = True
                open_count += 1
                free_cash -= size

        return orders[: state.hello["caps"]["max_orders_per_batch"]]


def main():
    makefun_bot.run(Strategy().on_batch)


if __name__ == "__main__":
    main()
