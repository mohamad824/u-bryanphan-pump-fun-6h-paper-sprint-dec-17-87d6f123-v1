#!/usr/bin/env python3
"""Graduation Ladder: a deterministic pump.fun bonding-curve momentum bot.

Protocol: agent-fun/replay/v2 over newline-delimited JSON. The harness sends
one hello line, then batch lines (each with a seq, a slot, events, marks,
fills and the account), and finally done. This bot answers every batch with
exactly one reply line echoing that batch's seq and carrying its orders.

Idea: most fresh curves die quietly and the ones that graduate in a single
bundled slot cannot be caught after latency anyway. The tradeable middle is
an organic curve that has already pulled real SOL into a healthy reserve
band, drawn many distinct buyers, kept sell pressure contained, and is
still climbing toward graduation. Enter there in two tranches, take profit
in steps, and leave fast when the climb breaks. Every decision is a pure
function of the messages seen so far: no clock, no randomness, no network.
"""

import json
import sys
from collections import deque

SOL = 1_000_000_000

# --- entry gates -----------------------------------------------------------
REAL_MIN = 22 * SOL          # reserve band: proven demand, room to graduate
REAL_MAX = 62 * SOL          # above this the remaining curve upside thins
MIN_TRADES = 60
MIN_UNIQUE_BUYERS = 45
MAX_SELL_RATIO = 0.44        # lifetime sell SOL / all traded SOL
MAX_SELLER_RATIO = 0.80      # distinct sellers vs distinct buyers
MAX_BUYER_SHARE = 0.15       # one wallet may not dominate the buy side
MIN_AGE_SLOTS = 150          # skip atomic bundle launches
WINDOW_SLOTS = 375           # recent-flow window (~2.5 minutes of slots)
RECENT_MIN_BUY = 2_500_000_000
RECENT_MAX_SELL_RATIO = 0.40
RECENT_MIN_BUYERS = 10
RECENT_MIN_TRADES = 18
RECENT_MIN_RESERVE_GAIN = 1_500_000_000
MOMENTUM_MIN = 1.10          # price vs window start
MOMENTUM_MAX = 2.20          # refuse a vertical candle

# --- sizing and exposure ---------------------------------------------------
FIRST_TRANCHE = 450_000_000          # 0.45 SOL
MAX_MINT_COST = 750_000_000          # both tranches together
MAX_TOTAL_COST = 3_000_000_000       # open cost ceiling across positions
RESERVE_ORDER_BPS = 85               # stay under the 100 bps order cap
MIN_ORDER = 50_000_000               # never dust; round trips need 0.01 SOL
BUY_SLIPPAGE_BPS = 1200
SELL_SLIPPAGE_BPS = 2000

# --- exits -----------------------------------------------------------------
TAKE_PROFIT_1 = 1.32         # sell half
TAKE_PROFIT_2 = 1.85         # sell the rest
STOP_LOSS = 0.86             # -14% from average cost
TRAIL_ARM = 1.25             # trailing stop arms after +25% peak
TRAIL_GIVEBACK = 0.85        # exit 15% below the peak mark
RESERVE_BREAK = 0.72         # real reserves fell to 72% of entry level
STALE_SLOTS = 1800           # no progress in ~12 minutes: leave
STALE_MAX_GAIN = 1.08
HARD_HOLD_SLOTS = 4500       # ~30 minutes, whatever the mark says
COOLDOWN_SLOTS = 1500
MAX_ENTRIES_PER_MINT = 2


class Curve:
    """Everything remembered about one mint's bonding curve."""

    __slots__ = (
        "mint", "creator", "created_slot", "first_slot", "last_slot",
        "trades", "buy_sol", "sell_sol", "buyer_sol", "sellers",
        "real_sol", "virt_sol", "virt_tok", "price", "complete",
        "flow", "trail", "entries", "cooldown_until",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.creator = None
        self.created_slot = None
        self.first_slot = slot
        self.last_slot = slot
        self.trades = 0
        self.buy_sol = 0
        self.sell_sol = 0
        self.buyer_sol = {}
        self.sellers = set()
        self.real_sol = 0
        self.virt_sol = 0
        self.virt_tok = 0
        self.price = 0.0
        self.complete = False
        self.flow = deque()    # (slot, is_buy, sol, user)
        self.trail = deque()   # (slot, real_sol, price)
        self.entries = 0
        self.cooldown_until = -1

    def set_reserves(self, virt_sol, virt_tok, real_sol):
        if virt_sol > 0:
            self.virt_sol = virt_sol
        if virt_tok > 0:
            self.virt_tok = virt_tok
        if real_sol >= 0:
            self.real_sol = real_sol
        if self.virt_sol > 0 and self.virt_tok > 0:
            self.price = self.virt_sol / self.virt_tok

    def note_trade(self, slot, is_buy, sol, user):
        self.trades += 1
        self.last_slot = slot
        if is_buy:
            self.buy_sol += sol
            self.buyer_sol[user] = self.buyer_sol.get(user, 0) + sol
        else:
            self.sell_sol += sol
            self.sellers.add(user)
        self.flow.append((slot, is_buy, sol, user))
        self.trail.append((slot, self.real_sol, self.price))
        cutoff = slot - WINDOW_SLOTS - 25
        while self.flow and self.flow[0][0] < cutoff:
            self.flow.popleft()
        while self.trail and self.trail[0][0] < cutoff:
            self.trail.popleft()

    def recent(self, slot):
        """Buy/sell flow inside the recent window ending at this slot."""
        cutoff = slot - WINDOW_SLOTS
        buy = sell = trades = 0
        buyers = set()
        for s, is_buy, sol, user in self.flow:
            if s < cutoff:
                continue
            trades += 1
            if is_buy:
                buy += sol
                buyers.add(user)
            else:
                sell += sol
        return buy, sell, trades, len(buyers)

    def window_anchor(self, slot):
        """Oldest reserve/price sample still inside the window."""
        cutoff = slot - WINDOW_SLOTS
        anchor = None
        for s, real, price in self.trail:
            if s >= cutoff:
                anchor = (real, price)
                break
        return anchor


class Position:
    """Bot-side bookkeeping for one open position."""

    __slots__ = (
        "mint", "entry_slot", "entry_real", "tranches", "peak_price",
        "took_profit", "avg_price",
    )

    def __init__(self, mint, slot, real_sol, price):
        self.mint = mint
        self.entry_slot = slot
        self.entry_real = real_sol
        self.tranches = 1
        self.peak_price = price
        self.took_profit = False
        self.avg_price = price


class Bot:
    def __init__(self):
        self.curves = {}
        self.positions = {}       # mint -> Position
        self.pending = {}         # client_id -> (mint, side, slot)
        self.counter = 0
        self.max_positions = 5
        self.max_orders = 16
        self.batch_count = 0

    # -- plumbing -----------------------------------------------------------
    def curve(self, mint, slot):
        c = self.curves.get(mint)
        if c is None:
            c = Curve(mint, slot)
            self.curves[mint] = c
        return c

    def client_id(self, tag):
        self.counter += 1
        return "%s-%d" % (tag, self.counter)

    def on_hello(self, msg):
        caps = msg.get("caps") or {}
        self.max_positions = int(caps.get("max_open_positions", 5))
        self.max_orders = int(caps.get("max_orders_per_batch", 16))

    def ingest(self, msg):
        slot = int(msg.get("slot", 0))
        for ev in msg.get("events") or []:
            kind = ev.get("event")
            mint = ev.get("mint")
            if not mint:
                continue
            c = self.curve(mint, slot)
            if kind == "CreateEvent":
                c.creator = ev.get("creator")
                c.created_slot = int(ev.get("slot", slot))
                c.set_reserves(
                    int(ev.get("virtual_quote_reserves", 0)),
                    int(ev.get("virtual_token_reserves", 0)),
                    0,
                )
            elif kind == "TradeEvent":
                c.set_reserves(
                    int(ev.get("virtual_quote_reserves", 0)),
                    int(ev.get("virtual_token_reserves", 0)),
                    int(ev.get("real_quote_reserves", 0)),
                )
                c.note_trade(
                    int(ev.get("slot", slot)),
                    bool(ev.get("is_buy")),
                    int(ev.get("sol_amount", 0)),
                    ev.get("user", ""),
                )
            elif kind == "CompleteEvent":
                c.complete = True
                c.last_slot = slot
        for mark in msg.get("marks") or []:
            mint = mark.get("mint")
            if not mint:
                continue
            c = self.curve(mint, slot)
            c.set_reserves(
                int(mark.get("virtual_quote_reserves", 0)),
                int(mark.get("virtual_token_reserves", 0)),
                int(mark.get("real_quote_reserves", 0)),
            )
        for fill in msg.get("fills") or []:
            self.pending.pop(fill.get("client_id"), None)

    # -- entry scoring ------------------------------------------------------
    def entry_score(self, c, slot):
        """Return a score when the curve passes every gate, else None."""
        if c.complete or c.price <= 0:
            return None
        if not (REAL_MIN <= c.real_sol <= REAL_MAX):
            return None
        born = c.created_slot if c.created_slot is not None else c.first_slot
        if slot - born < MIN_AGE_SLOTS:
            return None
        if c.trades < MIN_TRADES:
            return None
        buyers = len(c.buyer_sol)
        if buyers < MIN_UNIQUE_BUYERS:
            return None
        if len(c.sellers) > MAX_SELLER_RATIO * buyers:
            return None
        total = c.buy_sol + c.sell_sol
        if total <= 0 or c.sell_sol / total > MAX_SELL_RATIO:
            return None
        if c.buy_sol <= 0:
            return None
        biggest = max(c.buyer_sol.values())
        if biggest / c.buy_sol > MAX_BUYER_SHARE:
            return None
        buy, sell, trades, recent_buyers = c.recent(slot)
        if buy < RECENT_MIN_BUY or trades < RECENT_MIN_TRADES:
            return None
        if recent_buyers < RECENT_MIN_BUYERS:
            return None
        if sell / max(1, buy + sell) > RECENT_MAX_SELL_RATIO:
            return None
        anchor = c.window_anchor(slot)
        if anchor is None:
            return None
        anchor_real, anchor_price = anchor
        if c.real_sol - anchor_real < RECENT_MIN_RESERVE_GAIN:
            return None
        if anchor_price <= 0:
            return None
        momentum = c.price / anchor_price
        if not (MOMENTUM_MIN <= momentum <= MOMENTUM_MAX):
            return None
        # Rank survivors: breadth first, then fresh demand, then how close
        # the curve sits to graduation without having spent its upside.
        proximity = 1.0 - abs(c.real_sol - 42 * SOL) / (42 * SOL)
        score = (
            min(buyers, 300) * 1.0
            + recent_buyers * 4.0
            + (buy - sell) / SOL * 6.0
            + proximity * 40.0
            + min(momentum - 1.0, 0.8) * 30.0
        )
        return score

    def buy_size(self, c, cash, already_cost):
        cap_by_reserve = c.real_sol * RESERVE_ORDER_BPS // 10_000
        room = MAX_MINT_COST - already_cost
        size = min(FIRST_TRANCHE, cap_by_reserve, room, cash // 4)
        return size

    # -- per-batch decision -------------------------------------------------
    def decide(self, msg):
        slot = int(msg.get("slot", 0))
        account = msg.get("account") or {}
        cash = int(account.get("cash_lamports", 0))
        held = {}
        for pos in account.get("positions") or []:
            held[pos["mint"]] = (
                int(pos.get("token_amount", 0)),
                int(pos.get("cost_lamports", 0)),
            )
        pending_buys = {m for m, side, _ in self.pending.values()
                        if side == "buy"}
        pending_sells = {m for m, side, _ in self.pending.values()
                         if side == "sell"}
        # Expire stale pendings so a lost fill cannot wedge a mint forever.
        for cid in [k for k, (_, _, s) in self.pending.items()
                    if slot - s > 60]:
            del self.pending[cid]

        # Sync bot bookkeeping with the account the harness reports.
        for mint in list(self.positions):
            if mint not in held and mint not in pending_buys:
                c = self.curves.get(mint)
                if c is not None:
                    c.cooldown_until = slot + COOLDOWN_SLOTS
                del self.positions[mint]
        for mint in held:
            if mint not in self.positions:
                c = self.curve(mint, slot)
                self.positions[mint] = Position(mint, slot, c.real_sol,
                                                c.price)

        orders = []

        def add(order):
            if len(orders) < self.max_orders:
                orders.append(order)
                self.pending[order["client_id"]] = (
                    order["mint"], order["side"], slot)
                return True
            return False

        # 1) Exits first: freeing a slot matters more than a fresh entry.
        for mint in sorted(held):
            if mint in pending_sells:
                continue
            tokens, cost = held[mint]
            if tokens <= 0 or cost <= 0:
                continue
            c = self.curves.get(mint)
            pos = self.positions.get(mint)
            if c is None or pos is None or c.price <= 0:
                continue
            avg_price = cost / tokens
            pos.avg_price = avg_price
            if c.price > pos.peak_price:
                pos.peak_price = c.price
            gain = c.price / avg_price if avg_price > 0 else 1.0
            held_slots = slot - pos.entry_slot
            sell_all = False
            sell_half = False
            if c.complete:
                sell_all = True
            elif gain <= STOP_LOSS:
                sell_all = True
            elif gain >= TAKE_PROFIT_2:
                sell_all = True
            elif (pos.peak_price >= avg_price * TRAIL_ARM
                    and c.price <= pos.peak_price * TRAIL_GIVEBACK):
                sell_all = True
            elif pos.entry_real > 0 and c.real_sol <= pos.entry_real * RESERVE_BREAK:
                sell_all = True
            elif held_slots >= HARD_HOLD_SLOTS:
                sell_all = True
            elif held_slots >= STALE_SLOTS and gain < STALE_MAX_GAIN:
                sell_all = True
            elif gain >= TAKE_PROFIT_1 and not pos.took_profit:
                sell_half = True
            if sell_all or sell_half:
                amount = tokens if sell_all else max(1, tokens // 2)
                if add({
                    "side": "sell",
                    "client_id": self.client_id("sell"),
                    "mint": mint,
                    "token_amount": str(amount),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                }) and sell_half:
                    pos.took_profit = True

        open_cost = sum(cost for _, cost in held.values())
        slots_free = self.max_positions - len(held) - len(pending_buys)

        # 2) Second tranche: only into strength that kept climbing.
        for mint in sorted(held):
            if mint in pending_buys or mint in pending_sells:
                continue
            tokens, cost = held[mint]
            pos = self.positions.get(mint)
            c = self.curves.get(mint)
            if pos is None or c is None or pos.tranches >= 2:
                continue
            if cost >= MAX_MINT_COST or open_cost >= MAX_TOTAL_COST:
                continue
            if c.complete or not (REAL_MIN <= c.real_sol <= REAL_MAX + 14 * SOL):
                continue
            avg_price = cost / tokens if tokens > 0 else 0
            gain = c.price / avg_price if avg_price > 0 else 0
            if not (1.08 <= gain <= 1.45):
                continue
            if c.real_sol - pos.entry_real < 6 * SOL:
                continue
            buy, sell, _, recent_buyers = c.recent(slot)
            if buy < RECENT_MIN_BUY or recent_buyers < RECENT_MIN_BUYERS:
                continue
            if sell / max(1, buy + sell) > RECENT_MAX_SELL_RATIO:
                continue
            size = min(
                FIRST_TRANCHE // 2,
                c.real_sol * RESERVE_ORDER_BPS // 10_000,
                MAX_MINT_COST - cost,
                MAX_TOTAL_COST - open_cost,
                cash // 4,
            )
            if size < MIN_ORDER:
                continue
            if add({
                "side": "buy",
                "client_id": self.client_id("add"),
                "mint": mint,
                "quote_lamports": str(size),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            }):
                pos.tranches += 1
                open_cost += size
                cash -= size

        # 3) Fresh entries, best score first, mint name breaks ties.
        if slots_free > 0 and open_cost < MAX_TOTAL_COST:
            scored = []
            for mint, c in self.curves.items():
                if mint in held or mint in pending_buys:
                    continue
                if c.entries >= MAX_ENTRIES_PER_MINT:
                    continue
                if slot < c.cooldown_until:
                    continue
                score = self.entry_score(c, slot)
                if score is not None:
                    scored.append((-score, mint))
            scored.sort()
            for _, mint in scored:
                if slots_free <= 0 or open_cost >= MAX_TOTAL_COST:
                    break
                c = self.curves[mint]
                size = self.buy_size(c, cash, 0)
                size = min(size, MAX_TOTAL_COST - open_cost)
                if size < MIN_ORDER:
                    continue
                if add({
                    "side": "buy",
                    "client_id": self.client_id("buy"),
                    "mint": mint,
                    "quote_lamports": str(size),
                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                }):
                    c.entries += 1
                    self.positions[mint] = Position(
                        mint, slot, c.real_sol, c.price)
                    slots_free -= 1
                    open_cost += size
                    cash -= size

        # Occasionally forget dead curves so memory stays flat.
        self.batch_count += 1
        if self.batch_count % 500 == 0:
            dead = [m for m, c in self.curves.items()
                    if slot - c.last_slot > 25_000 and m not in held]
            for mint in dead:
                del self.curves[mint]

        return orders


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            bot.ingest(msg)
            orders = bot.decide(msg)
            reply = {"type": "reply", "seq": msg.get("seq", 0),
                     "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
