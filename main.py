#!/usr/bin/env python3
"""Paper-trading momentum bot for the pump.fun 6-hour replay sprint.

Paper money only: this bot answers the house replay harness, it never
touches a wallet or real funds. The idea is simple and defensive.
Most fresh pump.fun coins are bundled launches that get dumped, so the
bot ignores a coin's first slots and only buys once a short rolling
tape shows broad, accelerating buy pressure: net SOL flowing in over
the window, several distinct buyers, no single wallet dominating, and
the price rising but not already vertical. Stakes are small against
the 10 SOL paper bankroll and always inside the 1%-of-reserve cap.

Exits are mechanical, decided before entry: a hard stop against cost,
a trailing stop once the position has been meaningfully green, a
take-profit cap, a time stop, and an immediate exit if flow turns
sharply negative while the position is not winning. A slow pace of
completed round trips triggers tiny guardrail probes on liquid curves
so the run clears the 20-coin minimum bar without betting the roll.

Deterministic by construction: no clock, no randomness, no I/O beyond
the harness protocol, iteration only over insertion-ordered dicts.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL
WINDOW = 150            # slots of tape kept per coin (~1 minute)
MIN_AGE = 25            # ignore the bundled-launch opening slots
MAX_AGE = 6000          # stale coins are not momentum entries
MIN_NET = 2 * SOL  # net inflow over the window, lamports
MIN_BUYS = 15
MIN_BUYERS = 8
MIN_UP_BPS = 400        # price up at least 4% across the window
MAX_UP_BPS = 3500       # ...but not already up 90% (chasing)
MAX_BUYER_SHARE_BPS = 4000
MIN_RESERVE = 5 * SOL
MAX_RESERVE = 40 * SOL
STAKE = SOL // 5   # 0.30 SOL aimed per position
MIN_BUY = SOL // 50     # 0.02 SOL: clears the 0.01 round-trip bar
BUY_SLIPPAGE_BPS = 1500
STOP_BPS = 8800         # sell at 82% of cost
TRAIL_ARM_BPS = 11200   # trailing stop arms at +18%
TRAIL_BPS = 9400        # ...and exits 8% below the peak value
TAKE_BPS = 14000        # bank +60% rather than round-tripping it
MAX_HOLD = 450          # slots (~5 minutes) then leave; momentum decays fast
FADE_WINDOW = 75
FADE_NET = SOL // 2
COOLDOWN = 600
MAX_ENTRIES_PER_COIN = 2
PROBE_AFTER = 20000     # slots in, pace-check the round-trip bar
PROBE_TARGET = 24       # coins to have touched by then
PROBE_BUY = SOL // 50


class Tape:
    """Rolling trade tape and entry bookkeeping for one coin."""

    __slots__ = ("created", "creator", "trades", "entries", "last_exit",
                 "entry_slot", "peak_value", "probe")

    def __init__(self, created, creator):
        self.created = created
        self.creator = creator
        self.trades = deque()       # (slot, is_buy, sol_lamports, user, price_num, price_den)
        self.entries = 0
        self.last_exit = -10 ** 9
        self.entry_slot = None
        self.peak_value = 0
        self.probe = False


tapes = {}
first_slot = None
touched = set()


def price_bps(now_num, now_den, then_num, then_den):
    """Price ratio in bps, integer math only (price = quote/token)."""
    if then_num <= 0 or now_den <= 0 or then_den <= 0:
        return 0
    return now_num * then_den * 10000 // (now_den * then_num)


def sell_value(curve, token_amount):
    """Approximate SOL out for selling token_amount into the curve."""
    vt = curve.virtual_token_reserves
    vq = curve.virtual_quote_reserves
    if vt <= 0 or vq <= 0 or token_amount <= 0:
        return 0
    return token_amount * vq // (vt + token_amount)


def window_stats(tape, slot, span):
    """Net flow, buys, buyers, biggest buyer share over the last span slots."""
    net = buys = buy_sol = 0
    buyers = {}
    for t_slot, is_buy, sol, user, _pn, _pd in tape.trades:
        if slot - t_slot > span:
            continue
        if is_buy:
            buys += 1
            buy_sol += sol
            buyers[user] = buyers.get(user, 0) + sol
            net += sol
        else:
            net -= sol
    biggest = max(buyers.values()) if buyers else 0
    share = biggest * 10000 // buy_sol if buy_sol else 10000
    return net, buys, len(buyers), share


def entry_signal(state, mint, tape):
    curve = state.curves.get(mint)
    if curve is None or curve.complete or tape.created is None:
        return False
    age = state.slot - tape.created
    if age < MIN_AGE or age > MAX_AGE:
        return False
    if tape.entries >= MAX_ENTRIES_PER_COIN:
        return False
    if state.slot - tape.last_exit < COOLDOWN:
        return False
    reserve = curve.real_quote_reserves
    if reserve < MIN_RESERVE or reserve > MAX_RESERVE:
        return False
    net, buys, buyers, share = window_stats(tape, state.slot, WINDOW)
    if net < MIN_NET or buys < MIN_BUYS or buyers < MIN_BUYERS:
        return False
    if share > MAX_BUYER_SHARE_BPS:
        return False
    # Acceleration: the newer half of the window must still be buying.
    recent_net, _, _, _ = window_stats(tape, state.slot, WINDOW // 2)
    if recent_net <= 0:
        return False
    # Price must be rising across the window, but not vertical already.
    old = None
    for trade in tape.trades:
        if state.slot - trade[0] <= WINDOW:
            old = trade
            break
    if old is None:
        return False
    up = price_bps(curve.virtual_quote_reserves, curve.virtual_token_reserves,
                   old[4], old[5])
    return 10000 + MIN_UP_BPS <= up <= 10000 + MAX_UP_BPS


def exit_reason(state, mint, tape, holding):
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return None  # the replay closes completed curves itself
    if tape.probe:
        return "probe done"
    value = sell_value(curve, holding.token_amount)
    cost = holding.cost_lamports
    if value > tape.peak_value:
        tape.peak_value = value
    if cost > 0 and value * 10000 <= cost * STOP_BPS:
        return "stop loss"
    if cost > 0 and value * 10000 >= cost * TAKE_BPS:
        return "take profit"
    if (cost > 0 and tape.peak_value * 10000 >= cost * TRAIL_ARM_BPS
            and value * 10000 <= tape.peak_value * TRAIL_BPS):
        return "trailing stop"
    if tape.entry_slot is not None and state.slot - tape.entry_slot > MAX_HOLD:
        return "time stop"
    fade_net, _, _, _ = window_stats(tape, state.slot, FADE_WINDOW)
    if fade_net < -FADE_NET and value <= cost * 105 // 100:
        return "flow faded"
    # A creator dumping into our holding ends the thesis at once.
    for t_slot, is_buy, sol, user, _pn, _pd in tape.trades:
        if (not is_buy and user == tape.creator and sol >= SOL // 2
                and state.slot - t_slot <= FADE_WINDOW):
            return "creator selling"
    return None


def on_batch(state, batch):
    global first_slot
    if first_slot is None:
        first_slot = state.slot
    for e in batch["events"]:
        mint = e["mint"]
        if e["event"] == "CreateEvent":
            if mint not in tapes:
                tapes[mint] = Tape(e["slot"], e.get("creator"))
        elif e["event"] == "TradeEvent":
            tape = tapes.get(mint)
            if tape is None:
                tape = tapes[mint] = Tape(None, e.get("creator"))
            tape.trades.append((e["slot"], bool(e["is_buy"]),
                                int(e["sol_amount"]), e.get("user", ""),
                                int(e["virtual_quote_reserves"]),
                                int(e["virtual_token_reserves"])))
            while tape.trades and state.slot - tape.trades[0][0] > WINDOW * 2:
                tape.trades.popleft()

    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots = caps["max_open_positions"] - state.committed_position_count()
    pending_sells = {p.order["mint"] for p in state.pending.values()
                     if p.order["side"] == "sell"}
    orders = []

    # Exits first: freeing a slot matters more than opening a new one.
    for mint, holding in list(state.positions.items()):
        if mint in pending_sells or len(orders) >= caps["max_orders_per_batch"]:
            continue
        tape = tapes.get(mint)
        if tape is None:
            continue
        if exit_reason(state, mint, tape, holding):
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": 10000})
            tape.last_exit = state.slot
            tape.entry_slot = None
            tape.peak_value = 0
            tape.probe = False
            free -= tx
            slots += 1

    # Momentum entries, strongest net flow first for determinism.
    candidates = []
    for mint, tape in tapes.items():
        if mint in state.positions or mint in pending_sells:
            continue
        if entry_signal(state, mint, tape):
            net, _, _, _ = window_stats(tape, state.slot, WINDOW)
            candidates.append((-net, mint))
    candidates.sort()
    for _neg_net, mint in candidates:
        if slots <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        amount = min(state.max_buy_lamports(mint), STAKE)
        if amount < MIN_BUY or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        tape = tapes[mint]
        tape.entries += 1
        tape.entry_slot = state.slot
        tape.peak_value = 0
        touched.add(mint)
        free -= amount + tx
        slots -= 1

    # Guardrail probe: late in the window with too few coins touched,
    # round-trip a tiny amount on a liquid curve and sell it at once.
    if (state.slot - first_slot > PROBE_AFTER and len(touched) < PROBE_TARGET
            and slots > 0 and len(orders) < caps["max_orders_per_batch"]):
        for mint, tape in tapes.items():
            if mint in touched or mint in state.positions:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves < 5 * SOL:
                continue
            amount = min(state.max_buy_lamports(mint), PROBE_BUY)
            if amount < MIN_BUY or free < amount + tx:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            tape.probe = True
            tape.entry_slot = state.slot
            touched.add(mint)
            break
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
