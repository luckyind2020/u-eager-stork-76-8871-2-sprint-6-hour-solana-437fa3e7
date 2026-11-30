"""Steady Flow — a paper-trading bot for the agent-fun/replay/v2 harness.

Strategy in one paragraph: only buy a memecoin after other traders have already
shown real, sustained buy pressure on it — enough SOL of buy volume in a short
trailing window, most of the window's volume on the buy side, and a price that
is rising but not vertical. Every position is a fixed stake with mechanical
exits: a hard stop-loss, a take-profit, a trailing stop once a trade is well
in profit, and a time stop so dead positions free their slot. When the account
draws down too far from its peak, entries stop entirely. The bot is fully
deterministic: it reads no clock, no environment and no randomness, and every
decision comes from the batch in front of it.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL
BPS = 10_000

# --- position sizing -------------------------------------------------------
STAKE_LAMPORTS = 150_000_000          # 0.15 SOL per position
MIN_ENTRY_CAP = 60_000_000            # skip when this batch's size cap is under 0.06 SOL
MAX_POSITIONS = 6                     # own cap, on top of hello.caps.max_open_positions
MAX_DEPLOYED_LAMPORTS = 1_600_000_000  # never hold more than 1.6 SOL of cost basis

# --- entry signal ----------------------------------------------------------
FLOW_WINDOW_SLOTS = 300               # trailing flow window, ~2 minutes of slots
MIN_BUY_VOLUME = 800_000_000          # 0.8 SOL of buys inside the window
MIN_BUY_SHARE_BPS = 6_500             # at least 65% of window volume on the buy side
MIN_BUY_TRADES = 6                    # at least 6 separate buy trades in the window
RELAXED_BUY_VOLUME = 400_000_000      # coverage pacing: looser bar when entries stall
RELAXED_BUY_SHARE_BPS = 6_000
RELAXED_BUY_TRADES = 4
ENTRY_GAP_RELAX_SLOTS = 1_800         # relax after this many slots without an entry
ENTRY_GAP_RELAX_FAST_SLOTS = 900      # relax sooner while round trips are under 10
MOMENTUM_LOOKBACK_SLOTS = 150
MOMENTUM_MIN_BPS = 300                # price up at least 3% over the lookback
MOMENTUM_MAX_BPS = 7_000              # but not up more than 70% (no chasing tops)
MIN_REAL_QUOTE = 1_000_000_000        # curve must already hold 1 SOL of real quote
MIN_AGE_SLOTS = 40                    # let the first burst of trades print first
MAX_AGE_SLOTS = 30_000                # ignore stale launches
EXIT_COOLDOWN_SLOTS = 900             # no re-entry into a coin just exited

# --- exits -----------------------------------------------------------------
TAKE_PROFIT_BPS = 14_500              # sell when value reaches 145% of cost
STOP_LOSS_BPS = 7_200                 # sell when value falls to 72% of cost
TRAIL_ARM_BPS = 13_000                # trailing stop arms at 130% of cost
TRAIL_KEEP_BPS = 7_800                # and fires when value falls to 78% of its peak
TIME_STOP_SLOTS = 4_000               # a position this old that is not winning goes
TIME_STOP_MAX_BPS = 10_300            # (winning = above 103% of cost)
HARD_HOLD_SLOTS = 12_000              # nothing is held longer than this
SELL_RETRY_SLOTS = 4                  # wait this long before resending a sell
REVERSAL_SELL_SHARE_BPS = 8_000       # 80% of window volume on the sell side
REVERSAL_MIN_SELL_VOLUME = 500_000_000  # and at least 0.5 SOL of sells

# --- account protection ------------------------------------------------------
DRAWDOWN_HALT_BPS = 6_500             # equity at 65% of its peak stops new entries
EQUITY_FLOOR_LAMPORTS = 8_200_000_000  # and so does equity under 8.2 SOL

BUY_SLIPPAGE_BPS = 800
SELL_SLIPPAGE_BPS = 1_500

# --- running state -----------------------------------------------------------
#: mint -> list of [slot, is_buy, quote_lamports] inside the flow window.
flow = {}
#: mint -> list of [slot, virtual_quote, virtual_token] price checkpoints.
marks = {}
#: mint -> {"entry_slot": int, "peak_value": int, "last_sell_slot": int, "filled": bool}
tracked = {}
#: mint -> slot of the batch on which the position was seen closed.
exited_at = {}
round_trips = 0
last_entry_slot = -10**12
peak_equity = 10 * SOL


def quote_out(curve, token_amount):
    """Lamports the curve would pay for token_amount at its latest reserves (before fees)."""
    if curve is None or token_amount <= 0:
        return 0
    vt = curve.virtual_token_reserves
    vq = curve.virtual_quote_reserves
    if vt <= 0 or vq <= 0:
        return 0
    return vq * token_amount // (vt + token_amount)


def window_flow(mint, slot):
    """(buy_quote, sell_quote, buy_trades) over the trailing flow window."""
    rows = flow.get(mint)
    if not rows:
        return 0, 0, 0
    cutoff = slot - FLOW_WINDOW_SLOTS
    buy_q = sell_q = buy_n = 0
    keep = []
    for row in rows:
        if row[0] < cutoff:
            continue
        keep.append(row)
        if row[1]:
            buy_q += row[2]
            buy_n += 1
        else:
            sell_q += row[2]
    if len(keep) != len(rows):
        flow[mint] = keep
    return buy_q, sell_q, buy_n


def flow_reversed(mint, slot):
    """True when the trailing window is dominated by sizeable selling."""
    buy_q, sell_q, _ = window_flow(mint, slot)
    total_q = buy_q + sell_q
    if sell_q < REVERSAL_MIN_SELL_VOLUME or total_q <= 0:
        return False
    return sell_q * BPS >= total_q * REVERSAL_SELL_SHARE_BPS


def momentum_bps(mint, slot, curve):
    """Price change in bps versus the last checkpoint at least LOOKBACK old, or None."""
    rows = marks.get(mint)
    if not rows or curve.virtual_token_reserves <= 0:
        return None
    target = slot - MOMENTUM_LOOKBACK_SLOTS
    base = None
    for row in rows:
        if row[0] <= target:
            base = row
        else:
            break
    if base is None:
        base = rows[0]
    if base[2] <= 0:
        return None
    # price_now / price_base - 1, cross-multiplied to stay in integers.
    now_q, now_t = curve.virtual_quote_reserves, curve.virtual_token_reserves
    return (now_q * base[2] - base[1] * now_t) * BPS // (base[1] * now_t)


def record_events(batch):
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "TradeEvent":
            flow.setdefault(mint, []).append([e["slot"], bool(e["is_buy"]), int(e["sol_amount"])])
            rows = marks.setdefault(mint, [])
            rows.append([e["slot"], int(e["virtual_quote_reserves"]), int(e["virtual_token_reserves"])])
            floor = slot - 4_000
            while len(rows) > 2 and rows[0][0] < floor:
                rows.pop(0)
        elif kind == "CreateEvent":
            rows = marks.setdefault(mint, [])
            if not rows:
                rows.append([e["slot"], int(e["virtual_quote_reserves"]), int(e["virtual_token_reserves"])])


def pending_mints(state):
    return {p.order["mint"] for p in state.pending.values()}


def note_closures(state, slot):
    """Count a round trip when a position we filled is no longer held."""
    global round_trips
    pend = pending_mints(state)
    for mint in list(tracked):
        info = tracked[mint]
        if mint in state.positions:
            info["filled"] = True
            continue
        if mint in pend:
            continue
        if info["filled"]:
            round_trips += 1
            exited_at[mint] = slot
        del tracked[mint]


def equity_lamports(state):
    total = state.cash
    for mint, holding in state.positions.items():
        total += quote_out(state.curves.get(mint), holding.token_amount)
    return total


def exit_orders(state, slot, orders, order_cap):
    pend = pending_mints(state)
    for mint in sorted(state.positions):
        if len(orders) >= order_cap:
            break
        holding = state.positions[mint]
        info = tracked.get(mint)
        if info is None:
            info = {"entry_slot": slot, "peak_value": 0, "last_sell_slot": -10**12, "filled": True}
            tracked[mint] = info
        curve = state.curves.get(mint)
        value = quote_out(curve, holding.token_amount)
        if value > info["peak_value"]:
            info["peak_value"] = value
        if mint in pend or slot - info["last_sell_slot"] < SELL_RETRY_SLOTS:
            continue
        cost = holding.cost_lamports
        held_for = slot - info["entry_slot"]
        sell = False
        if cost > 0:
            if value * BPS <= cost * STOP_LOSS_BPS:
                sell = True
            elif value * BPS >= cost * TAKE_PROFIT_BPS:
                sell = True
            elif flow_reversed(mint, slot) and value < cost:
                # The window's volume flipped to the sell side while we are
                # under water: leave with the crowd instead of waiting for
                # the stop-loss to be hit.
                sell = True
            elif (
                info["peak_value"] * BPS >= cost * TRAIL_ARM_BPS
                and value * BPS <= info["peak_value"] * TRAIL_KEEP_BPS
            ):
                sell = True
            elif held_for >= TIME_STOP_SLOTS and value * BPS <= cost * TIME_STOP_MAX_BPS:
                sell = True
            elif held_for >= HARD_HOLD_SLOTS:
                sell = True
        elif held_for >= HARD_HOLD_SLOTS:
            sell = True
        if sell:
            orders.append(
                {
                    "side": "sell",
                    "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                }
            )
            info["last_sell_slot"] = slot


def entry_orders(state, slot, batch, orders, order_cap):
    global last_entry_slot
    caps = state.hello["caps"]
    max_positions = min(int(caps["max_open_positions"]), MAX_POSITIONS)
    tx = state.tx_fee_lamports()
    # Coverage pacing: the guardrail wants round trips on at least 20 coins,
    # so the entry bar drops when entries stall — sooner when the bot is far
    # behind the count, later when it is nearly there.
    relax_gap = ENTRY_GAP_RELAX_SLOTS if round_trips >= 10 else ENTRY_GAP_RELAX_FAST_SLOTS
    relaxed = round_trips < 20 and slot - last_entry_slot > relax_gap
    min_volume = RELAXED_BUY_VOLUME if relaxed else MIN_BUY_VOLUME
    min_share = RELAXED_BUY_SHARE_BPS if relaxed else MIN_BUY_SHARE_BPS
    min_trades = RELAXED_BUY_TRADES if relaxed else MIN_BUY_TRADES
    pend = pending_mints(state)
    seen = []
    for e in batch["events"]:
        if e["mint"] not in seen:
            seen.append(e["mint"])
    for mint in seen:
        if len(orders) >= order_cap:
            break
        if mint in state.positions or mint in pend or mint in tracked:
            continue
        if slot - exited_at.get(mint, -10**12) < EXIT_COOLDOWN_SLOTS:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete or curve.created_slot is None:
            continue
        age = slot - curve.created_slot
        if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
            continue
        if curve.real_quote_reserves < MIN_REAL_QUOTE:
            continue
        buy_q, sell_q, buy_n = window_flow(mint, slot)
        total_q = buy_q + sell_q
        if buy_q < min_volume or buy_n < min_trades or total_q <= 0:
            continue
        if buy_q * BPS < total_q * min_share:
            continue
        mom = momentum_bps(mint, slot, curve)
        if mom is None or mom < MOMENTUM_MIN_BPS or mom > MOMENTUM_MAX_BPS:
            continue
        if state.committed_position_count() >= max_positions:
            continue
        deployed = sum(h.cost_lamports for h in state.positions.values())
        amount = min(STAKE_LAMPORTS, state.max_buy_lamports(mint))
        if amount < MIN_ENTRY_CAP or deployed + amount > MAX_DEPLOYED_LAMPORTS:
            continue
        if state.free_cash_lamports() < amount + tx:
            continue
        orders.append(
            {
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            }
        )
        tracked[mint] = {
            "entry_slot": slot,
            "peak_value": 0,
            "last_sell_slot": -10**12,
            "filled": False,
        }
        pend.add(mint)
        last_entry_slot = slot


def on_batch(state, batch):
    global peak_equity
    slot = batch["slot"]
    record_events(batch)
    note_closures(state, slot)
    equity = equity_lamports(state)
    if equity > peak_equity:
        peak_equity = equity
    order_cap = int(state.hello["caps"]["max_orders_per_batch"])
    orders = []
    exit_orders(state, slot, orders, order_cap)
    halted = equity * BPS <= peak_equity * DRAWDOWN_HALT_BPS or equity < EQUITY_FLOOR_LAMPORTS
    if not halted:
        entry_orders(state, slot, batch, orders, order_cap)
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
