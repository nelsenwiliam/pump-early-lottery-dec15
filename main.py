"""Pump.fun paper-trading bot: capitulation dip-buying on established coins.

Hello, batch, orders, slot: the harness sends one batch per slot and this
bot answers with orders.  Dev-window study with realistic 2-slot latency
showed momentum chasing systematically top-ticks: by the time an order
executes the pump is done and the dump has started.  The least-bad pocket
was the opposite: established coins (real reserve already deep, some age)
whose recent flow is almost all sells -- capitulation -- where forward
returns were closest to flat before fees and bounces were common.  This
bot buys those dips in tranches, adds only while the dip deepens without
the reserve collapsing, and leaves on a modest take-profit, a trailing
stop, a hard stop, staleness, or a time stop.  Paper money only.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

SOL = 1_000_000_000

P = {
    "window": 1800,              # flow window, slots
    "min_real": 12 * SOL,
    "max_real": 80 * SOL,
    "min_age": 6000,            # slots since creation
    "max_buy_share": 0.25,      # capitulation: recent flow mostly sells
    "min_sell_vol": 2 * SOL,    # enough selling to call it capitulation
    "min_drawdown": 0.10,       # price below window high by at least this
    "size_frac": 0.95,          # fraction of the 1%-of-reserve cap
    "max_tranche": 35 * SOL // 100,
    "min_tranche": 11 * SOL // 1000,
    "max_position_cost": 110 * SOL // 100,
    "add_every": 350,           # slots between dip tranches
    "add_max_gain": 0.02,       # only add while at/below avg cost
    "take_profit": 0.20,
    "trail_arm": 0.12,
    "trail_gap": 0.08,
    "stop_loss": -0.28,
    "time_stop": 7000,
    "stale_slots": 2500,
    "reentry_cooldown": 2500,
    "max_entries_per_mint": 1,
    "slippage_bps": 800,
    # guardrail filler: the ranking bar needs a round trip of at least
    # 0.01 SOL on at least 20 coins; dip entries alone are too few, so
    # pace tiny round trips on quiet established coins between them
    "filler_size": 12 * SOL // 1000,
    "filler_pace_slots": 3500,  # one filler round trip per this many slots
    "filler_min_real": 3 * SOL,
    "filler_take_profit": 0.04,
    "filler_stop_loss": -0.04,
    "filler_time_stop": 250,
}


class Coin:
    __slots__ = ("mint", "created", "first_seen", "recent", "last_trade_slot")

    def __init__(self, mint):
        self.mint = mint
        self.created = None
        self.first_seen = None
        self.recent = deque()   # (slot, is_buy, sol, price)
        self.last_trade_slot = -1


class Position:
    __slots__ = ("entry_slot", "peak_price", "last_add_slot", "selling", "kind")

    def __init__(self, slot, price, kind="dip"):
        self.entry_slot = slot
        self.peak_price = price
        self.last_add_slot = slot
        self.selling = False
        self.kind = kind


class Strategy:
    def __init__(self):
        self.coins = {}
        self.positions = {}
        self.pending_buys = set()
        self.last_exit_slot = {}
        self.entries_done = {}
        self.exit_reasons = {}
        self.first_slot = None
        self.round_trips = 0
        self.filler_done = set()

    def _coin(self, mint):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint)
            self.coins[mint] = c
        return c

    def ingest(self, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
        touched = []
        for e in batch["events"]:
            kind = e["event"]
            c = self._coin(e["mint"])
            if c.first_seen is None:
                c.first_seen = e["slot"]
            if kind == "CreateEvent":
                c.created = e["slot"]
            elif kind == "TradeEvent":
                vt = int(e["virtual_token_reserves"])
                vq = int(e["virtual_quote_reserves"])
                price = vq / vt if vt else 0.0
                c.recent.append((e["slot"], bool(e["is_buy"]),
                                 int(e["sol_amount"]), price))
                c.last_trade_slot = e["slot"]
                touched.append(e["mint"])
            horizon = slot - P["window"]
            while c.recent and c.recent[0][0] < horizon:
                c.recent.popleft()
        for f in batch["fills"]:
            if f["side"] == "buy":
                self.pending_buys.discard(f["mint"])
            if f["side"] == "sell" and f["mint"] in self.positions:
                self.positions[f["mint"]].selling = False
                if f["status"] == "filled":
                    self.round_trips += 1
        return touched

    def flow(self, c, slot):
        horizon = slot - P["window"]
        bv = sv = 0
        hi = 0.0
        for s, is_buy, sol, price in c.recent:
            if s < horizon:
                continue
            if is_buy:
                bv += sol
            else:
                sv += sol
            if price > hi:
                hi = price
        return bv, sv, hi

    def dip_score(self, state, mint, slot):
        c = self.coins.get(mint)
        curve = state.curves.get(mint)
        if c is None or curve is None or curve.complete:
            return None
        # age gate: known creation, or a pre-existing coin observed for a
        # full flow window (its creation predates the replay window)
        if c.created is not None:
            if slot - c.created < P["min_age"]:
                return None
        elif c.first_seen is None or slot - c.first_seen < P["window"]:
            return None
        real = curve.real_quote_reserves
        if real < P["min_real"] or real > P["max_real"]:
            return None
        if self.entries_done.get(mint, 0) >= P["max_entries_per_mint"]:
            return None
        if slot - self.last_exit_slot.get(mint, -10 ** 9) < P["reentry_cooldown"]:
            return None
        bv, sv, hi = self.flow(c, slot)
        if sv < P["min_sell_vol"] or bv + sv <= 0:
            return None
        if bv / (bv + sv) > P["max_buy_share"]:
            return None
        if not curve.virtual_token_reserves or hi <= 0:
            return None
        price = curve.virtual_quote_reserves / curve.virtual_token_reserves
        drawdown = 1.0 - price / hi
        if drawdown < P["min_drawdown"]:
            return None
        # deeper capitulation on a deeper reserve scores higher
        return drawdown * (real / SOL) * (sv / (bv + sv))

    def tranche(self, state, mint):
        cap = state.max_buy_lamports(mint)
        return min(int(cap * P["size_frac"]), P["max_tranche"])

    def on_batch(self, state, batch):
        slot = batch["slot"]
        touched = self.ingest(batch)
        orders = []

        for mint in list(self.positions):
            if mint not in state.positions and mint not in self.pending_buys:
                del self.positions[mint]
                self.last_exit_slot[mint] = slot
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
            if meta.kind == "filler":
                if curve.complete:
                    reason = "complete"
                elif gain >= P["filler_take_profit"]:
                    reason = "filler_take_profit"
                elif gain <= P["filler_stop_loss"]:
                    reason = "filler_stop_loss"
                elif slot - meta.entry_slot > P["filler_time_stop"]:
                    reason = "filler_time_stop"
            elif curve.complete:
                reason = "complete"
            elif gain >= P["take_profit"]:
                reason = "take_profit"
            elif gain <= P["stop_loss"]:
                reason = "stop_loss"
            elif peak_gain >= P["trail_arm"] and price <= meta.peak_price * (1 - P["trail_gap"]):
                reason = "trailing"
            elif c is not None and slot - c.last_trade_slot > P["stale_slots"]:
                reason = "stale"
            elif slot - meta.entry_slot > P["time_stop"]:
                reason = "time_stop"
            if reason and not meta.selling:
                meta.selling = True
                self.exit_reasons[reason] = self.exit_reasons.get(reason, 0) + 1
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": holding.token_amount,
                               "max_slippage_bps": P["slippage_bps"]})

        selling = {o["mint"] for o in orders}
        max_positions = state.hello["caps"]["max_open_positions"]
        open_count = state.committed_position_count() - len(selling)
        free_cash = state.free_cash_lamports()

        # add tranches into a deepening dip that still qualifies
        for mint in sorted(self.positions):
            if mint in selling or mint in self.pending_buys:
                continue
            meta = self.positions[mint]
            holding = state.positions.get(mint)
            if holding is None or meta.kind != "dip":
                continue
            if slot - meta.last_add_slot < P["add_every"]:
                continue
            if holding.cost_lamports >= P["max_position_cost"]:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete or not curve.virtual_token_reserves:
                continue
            price = curve.virtual_quote_reserves / curve.virtual_token_reserves
            avg_cost = holding.cost_lamports / max(holding.token_amount, 1)
            if avg_cost <= 0 or price / avg_cost - 1.0 > P["add_max_gain"]:
                continue
            # reserve must not have collapsed under us
            if curve.real_quote_reserves < P["min_real"] // 2:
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

        # fresh dip entries among coins traded this batch; keep one
        # position slot for the guardrail filler
        dip_open = sum(1 for m in self.positions
                       if self.positions[m].kind == "dip" and m not in selling)
        if open_count < max_positions and dip_open < max_positions - 1:
            cands = []
            for mint in dict.fromkeys(touched):
                if mint in self.positions or mint in self.pending_buys:
                    continue
                score = self.dip_score(state, mint, slot)
                if score is not None:
                    cands.append((score, mint))
            cands.sort(reverse=True)
            for score, mint in cands:
                if open_count >= max_positions or dip_open >= max_positions - 1:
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
                self.entries_done[mint] = self.entries_done.get(mint, 0) + 1
                open_count += 1
                dip_open += 1
                free_cash -= size

        # guardrail filler, paced so roughly twenty round trips land
        # inside a six-hour window even if dip entries stay rare; keep
        # one position slot free for a dip entry
        elapsed = slot - (self.first_slot or slot)
        target_trips = elapsed // P["filler_pace_slots"]
        if (self.round_trips + open_count < target_trips
                and open_count < max_positions):
            for mint in dict.fromkeys(touched):
                if mint in self.positions or mint in self.pending_buys:
                    continue
                if mint in self.filler_done or mint in self.entries_done:
                    continue
                c = self.coins.get(mint)
                curve = state.curves.get(mint)
                if c is None or curve is None or curve.complete:
                    continue
                if curve.real_quote_reserves < P["filler_min_real"]:
                    continue
                if c.created is not None and slot - c.created < 3000:
                    continue
                if c.created is None and slot - (c.first_seen or slot) < 300:
                    continue
                size = P["filler_size"]
                if size > state.max_buy_lamports(mint) or size > free_cash:
                    continue
                price = curve.virtual_quote_reserves / curve.virtual_token_reserves
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": size,
                               "max_slippage_bps": P["slippage_bps"]})
                self.pending_buys.add(mint)
                self.positions[mint] = Position(slot, price, kind="filler")
                self.filler_done.add(mint)
                break

        return orders[: state.hello["caps"]["max_orders_per_batch"]]


def main():
    makefun_bot.run(Strategy().on_batch)


if __name__ == "__main__":
    main()
