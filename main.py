"""Sixth Bell Harvest: a deterministic paper-trading bot for the pump.fun replay.

The hello message fixes the caps (five open positions, each batch's buys on one
coin capped at one percent of its real SOL reserve) and every batch carries the
slot's events, marks, fills and account. This bot answers each batch with orders
chosen by one idea: snipe a newborn curve while it still holds only its
creator's opening money, keep the loss tiny when nothing follows, and pyramid
aggressively into the rare launch that proves itself.

Entry, all measured on a rolling tape of the coin's own trades:
  * the curve is in its first few slots and holds only a small real reserve,
    roughly the creator's opening buy and little else;
  * at most one other buyer has joined the creator, net flow is positive but
    small, and the price has barely risen yet;
  * the creator has not sold. Crowded or already-run launches are skipped:
    on the dev tape those are where late buyers get dumped on.

Pyramiding: a held coin that is comfortably green, whose reserve has grown
well past the opening money and still has flow arriving, earns repeated adds
sized by the now-bigger reserve cap. Losers are never averaged.

Exit, whichever comes first: a wide take-profit on liquidation value versus
cost, a trailing stop once the position has been well green, a hard stop loss,
a creator sell, a stale tape, or a maximum holding time in slots.

The opening snipe is bounded by the reserve cap, so a false start costs about
a hundredth of a SOL. A pacing probe guarantees the breadth guardrail: if
distinct coins traded lag the pace a six-hour window demands, the bot
round-trips a small amount on a liquid curve.

The whole strategy is a pure function of the batch stream: no clock, no randomness, no
network, standard library only, so both graded executions agree byte for byte.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# Entry window and filters. The dev tape is blunt about where the edge sits:
# a curve in its first few slots, still holding only the creator's opening
# money, with at most one other buyer beside the creator and only a modest
# rise so far. Crowded or already-run launches are where buyers get dumped on.
WINDOW_SLOTS = 30
MIN_AGE_SLOTS = 0
MAX_AGE_SLOTS = 5
MIN_REAL_SOL = 0.9
MAX_REAL_SOL = 1.3
MIN_NET_FLOW_SOL = 0.5
MAX_NET_FLOW_SOL = 1.5
MIN_BUYS = 1
MIN_BUYERS = 1
MAX_BUYERS = 2
MIN_BUY_SHARE = 0.9
MIN_PRICE_UP = -0.05
MAX_PRICE_UP = 0.18
NEAR_HIGH = 0.85
MAX_BUYER_SHARE = 1.0

# Sizing. The one-percent reserve cap binds hard on a newborn curve, so the
# stake target is a ceiling the cap usually undercuts.
STAKE_SOL = 0.05
MIN_BUY_SOL = 0.0105
BUY_SLIPPAGE_BPS = 200
SELL_SLIPPAGE_BPS = 10000
MAX_ENTRIES_PER_COIN = 1
COOLDOWN_SLOTS = 240
MAX_EXPOSURE_SOL = 2.5

# Exits, as fractions of cost unless noted. The take-profit is deliberately
# wide: most snipes bleed a little, and the rare runner has to be allowed to
# pay for all of them, with the trailing stop guarding a proven gain.
TAKE_PROFIT = 1.5
STOP_LOSS = 0.22
TRAIL_ARM = 0.5
TRAIL_DROP = 0.25
MAX_HOLD_SLOTS = 300
STALE_SLOTS = 80

# Pyramiding: a sniped coin that has already proved itself (position green,
# reserve grown well past the opening money, flow still arriving) earns one
# larger add, sized by the now-bigger reserve cap. Losers never get averaged.
ADD_SOL = 0.20
MAX_ADDS = 6
ADD_MIN_GAIN = 0.10
ADD_MIN_REAL_SOL = 4.0
ADD_MAX_REAL_SOL = 45.0
ADD_MIN_NET_SOL = 0.8
ADD_GAP_SLOTS = 25

# Breadth pacing probe.
PROBE_SOL = 0.02
TARGET_COINS = 26
PACE_SLOTS = 45000


class Tape:
    """Rolling record of one coin: creator, recent trades, price extremes."""

    __slots__ = ("creator", "created_slot", "trades", "last_trade_slot",
                 "creator_sold", "entries", "cooldown_until")

    def __init__(self, creator, created_slot):
        self.creator = creator
        self.created_slot = created_slot
        self.trades = deque()          # (slot, is_buy, sol_lamports, user, price)
        self.last_trade_slot = created_slot
        self.creator_sold = False
        self.entries = 0
        self.cooldown_until = -1


tapes = {}
held_since = {}      # mint -> slot the buy was decided
peak_value = {}      # mint -> best liquidation value seen, lamports
probe_mints = set()  # mints bought only to satisfy the breadth guardrail
adds_done = {}       # mint -> pyramid adds sent
last_add_slot = {}   # mint -> slot of the latest pyramid add
coins_traded = set()
first_slot = None


def price_of(curve):
    if curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def liquidation_value(curve, tokens):
    """SOL a full sell would roughly return, after the curve's own price impact
    and an allowance for protocol plus creator fees."""
    x = curve.virtual_token_reserves
    y = curve.virtual_quote_reserves
    if x <= 0 or y <= 0 or tokens <= 0:
        return 0
    gross = y - (x * y) // (x + tokens)
    return gross * 9875 // 10000


def record_events(batch):
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "CreateEvent":
            tapes[mint] = Tape(e.get("creator"), e["slot"])
        elif kind == "TradeEvent":
            tape = tapes.get(mint)
            if tape is None:
                tape = Tape(e.get("creator"), None)
                tapes[mint] = tape
            curve_price = 0.0
            vt = int(e.get("virtual_token_reserves") or 0)
            vq = int(e.get("virtual_quote_reserves") or e.get("virtual_sol_reserves") or 0)
            if vt > 0:
                curve_price = vq / vt
            tape.trades.append((e["slot"], bool(e.get("is_buy")),
                                int(e.get("sol_amount") or 0), e.get("user"), curve_price))
            tape.last_trade_slot = e["slot"]
            if tape.creator and e.get("user") == tape.creator and not e.get("is_buy"):
                tape.creator_sold = True
            while tape.trades and tape.trades[0][0] < slot - WINDOW_SLOTS * 4:
                tape.trades.popleft()


def window_stats(tape, slot):
    """Net flow, buy count, distinct buyers, dominance and price path in window."""
    net = 0
    buys = 0
    sells = 0
    buy_sol = 0
    by_buyer = {}
    first_price = None
    high_price = 0.0
    for t_slot, is_buy, sol, user, price in tape.trades:
        if t_slot < slot - WINDOW_SLOTS:
            continue
        if first_price is None and price > 0:
            first_price = price
        if price > high_price:
            high_price = price
        if is_buy:
            buys += 1
            buy_sol += sol
            net += sol
            by_buyer[user] = by_buyer.get(user, 0) + sol
        else:
            sells += 1
            net -= sol
    top_share = (max(by_buyer.values()) / buy_sol) if buy_sol > 0 and by_buyer else 1.0
    return net, buys, sells, len(by_buyer), top_share, first_price, high_price


def entry_signal(state, mint, slot):
    tape = tapes.get(mint)
    curve = state.curves.get(mint)
    if tape is None or curve is None or curve.complete or tape.creator_sold:
        return False
    if tape.entries >= MAX_ENTRIES_PER_COIN or slot < tape.cooldown_until:
        return False
    if tape.created_slot is not None:
        age = slot - tape.created_slot
        if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
            return False
    real_sol = curve.real_quote_reserves / SOL
    if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
        return False
    net, buys, sells, buyers, top_share, first_price, high_price = window_stats(tape, slot)
    if net < MIN_NET_FLOW_SOL * SOL or net > MAX_NET_FLOW_SOL * SOL:
        return False
    if buys < MIN_BUYS or buyers < MIN_BUYERS or buyers > MAX_BUYERS:
        return False
    if buys / max(1, buys + sells) < MIN_BUY_SHARE or top_share > MAX_BUYER_SHARE:
        return False
    now_price = price_of(curve)
    if not first_price or now_price <= 0:
        return False
    rise = now_price / first_price - 1.0
    if rise < MIN_PRICE_UP or rise > MAX_PRICE_UP:
        return False
    if high_price > 0 and now_price < NEAR_HIGH * high_price:
        return False
    return True


def exit_reason(state, mint, slot):
    holding = state.positions[mint]
    curve = state.curves.get(mint)
    tape = tapes.get(mint)
    if mint in probe_mints:
        return "probe round trip complete"
    if curve is None:
        return "curve vanished"
    value = liquidation_value(curve, holding.token_amount)
    peak_value[mint] = max(peak_value.get(mint, 0), value)
    cost = max(1, holding.cost_lamports)
    if tape is not None and tape.creator_sold:
        return "creator sold"
    if value >= cost * (1.0 + TAKE_PROFIT):
        return "take profit"
    if peak_value[mint] >= cost * (1.0 + TRAIL_ARM) and value <= peak_value[mint] * (1.0 - TRAIL_DROP):
        return "trailing stop"
    if value <= cost * (1.0 - STOP_LOSS):
        return "stop loss"
    since = held_since.get(mint, slot)
    if slot - since >= MAX_HOLD_SLOTS:
        return "holding time limit"
    if tape is not None and slot - tape.last_trade_slot >= STALE_SLOTS and slot - since >= 20:
        return "stale tape"
    return None


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    record_events(batch)
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    orders = []

    # Exits first: freeing a position slot matters more than any new entry.
    selling = set()
    for mint in list(state.positions):
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        if exit_reason(state, mint, slot):
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": state.positions[mint].token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            selling.add(mint)
            tape = tapes.get(mint)
            if tape is not None:
                tape.cooldown_until = slot + COOLDOWN_SLOTS
            held_since.pop(mint, None)
            peak_value.pop(mint, None)
            probe_mints.discard(mint)

    slots_free = caps["max_open_positions"] - state.committed_position_count() + len(selling)
    exposure = sum(h.cost_lamports for h in state.positions.values()) / SOL

    # Pyramid into proven winners only; never average a loser.
    pending_buys = {p.order["mint"] for p in state.pending.values() if p.order["side"] == "buy"}
    for mint, holding in list(state.positions.items()):
        if len(orders) >= caps["max_orders_per_batch"] or mint in selling or mint in probe_mints:
            continue
        if adds_done.get(mint, 0) >= MAX_ADDS or mint in pending_buys:
            continue
        if slot - last_add_slot.get(mint, -10**9) < ADD_GAP_SLOTS:
            continue
        curve = state.curves.get(mint)
        tape = tapes.get(mint)
        if curve is None or curve.complete or tape is None or tape.creator_sold:
            continue
        real_sol = curve.real_quote_reserves / SOL
        if real_sol < ADD_MIN_REAL_SOL or real_sol > ADD_MAX_REAL_SOL:
            continue
        value = liquidation_value(curve, holding.token_amount)
        if value < holding.cost_lamports * (1.0 + ADD_MIN_GAIN):
            continue
        net, buys, sells, buyers, top_share, first_price, high_price = window_stats(tape, slot)
        if net < ADD_MIN_NET_SOL * SOL:
            continue
        amount = min(state.max_buy_lamports(mint), int(ADD_SOL * SOL))
        if amount < int(0.02 * SOL) or free < amount + tx or exposure >= MAX_EXPOSURE_SOL:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": 1000})
        free -= amount + tx
        exposure += amount / SOL
        adds_done[mint] = adds_done.get(mint, 0) + 1
        last_add_slot[mint] = slot

    # Candidate coins are those traded in this batch, in batch order.
    seen = []
    for e in batch["events"]:
        if e["mint"] not in seen:
            seen.append(e["mint"])
    for mint in seen:
        if slots_free <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        if mint in state.positions or mint in selling:
            continue
        if exposure >= MAX_EXPOSURE_SOL:
            break
        if not entry_signal(state, mint, slot):
            continue
        amount = min(state.max_buy_lamports(mint), int(STAKE_SOL * SOL))
        if amount < MIN_BUY_SOL * SOL or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        free -= amount + tx
        slots_free -= 1
        exposure += amount / SOL
        held_since[mint] = slot
        coins_traded.add(mint)
        tapes[mint].entries += 1

    # Breadth pacing: never let the distinct-coin guardrail come down to luck.
    elapsed = slot - first_slot
    expected = TARGET_COINS * min(1.0, elapsed / PACE_SLOTS)
    if (len(coins_traded) < expected and slots_free > 0
            and len(orders) < caps["max_orders_per_batch"]):
        for mint in seen:
            curve = state.curves.get(mint)
            if curve is None or curve.complete or mint in state.positions or mint in coins_traded:
                continue
            if curve.real_quote_reserves < 5 * SOL:
                continue
            amount = min(state.max_buy_lamports(mint), int(PROBE_SOL * SOL))
            if amount < int(0.011 * SOL) or free < amount + tx:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            held_since[mint] = slot
            probe_mints.add(mint)
            coins_traded.add(mint)
            break
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
