"""Momentum-filter paper bot for the Pump.fun 6H sprint.

Unlike the equal-weight baseline, which buys every new coin once, this bot
waits for proof of demand before spending: a coin must show repeated trades,
real SOL in its curve, and a price already lifted off its creation price.
Positions are then managed with a take-profit, a stop-loss, and a time stop,
so a dead coin frees its slot instead of being held to the flatten.
Deterministic: no clock, no randomness, insertion-order iteration only.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

STAKE_LAMPORTS = 80_000_000          # 0.08 SOL paper per entry
MIN_BUY_LAMPORTS = 10_000_000        # skip dust-sized fills
MIN_TRADES = 12                      # demand must repeat, not spike once
MIN_REAL_QUOTE = 1_500_000_000       # at least 1.5 real SOL in the curve
MIN_LIFT_BPS = 13_000                # price at least 1.30x creation price
MAX_AGE_SLOTS = 9_000                # only chase fresh momentum (~1 hour)
TAKE_PROFIT_BPS = 20_000             # sell at 2.2x entry price
STOP_LOSS_BPS = 6_000                # sell at 0.55x entry price
MAX_HOLD_SLOTS = 20_000              # time stop frees the slot
MAX_SLIPPAGE_BPS = 1_500

creation_price = {}   # mint -> (virtual_quote, virtual_token) at CreateEvent
decided = set()       # mints already bought or permanently skipped
entry_slot = {}       # mint -> slot of our buy decision


def price_ratio_bps(curve, base_quote, base_token):
    """Current curve price over a base price, in basis points (integer math)."""
    if base_quote <= 0 or base_token <= 0 or curve.virtual_token_reserves <= 0:
        return 0
    # (vq/vt) / (bq/bt) = vq*bt / (vt*bq)
    return curve.virtual_quote_reserves * base_token * 10_000 // (
        curve.virtual_token_reserves * base_quote
    )


def sell_orders(state, caps):
    orders = []
    for mint, holding in list(state.positions.items()):
        curve = state.curves.get(mint)
        if curve is None or curve.complete or holding.token_amount <= 0:
            continue
        if any(p.order["mint"] == mint for p in state.pending.values()):
            continue
        # Entry price is cost per token; express it as a base price pair.
        ratio = price_ratio_bps(curve, holding.cost_lamports, holding.token_amount)
        held = state.slot - entry_slot.get(mint, state.slot)
        if ratio >= TAKE_PROFIT_BPS or ratio <= STOP_LOSS_BPS or held >= MAX_HOLD_SLOTS:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            if len(orders) >= caps["max_orders_per_batch"]:
                break
    return orders


def on_batch(state, batch):
    caps = state.hello["caps"]
    for event in batch["events"]:
        if event["event"] == "CreateEvent":
            creation_price[event["mint"]] = (
                int(event["virtual_quote_reserves"]),
                int(event["virtual_token_reserves"]),
            )

    orders = sell_orders(state, caps)
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots = caps["max_open_positions"] - state.committed_position_count()

    for mint, (base_quote, base_token) in list(creation_price.items()):
        if len(orders) >= caps["max_orders_per_batch"] or slots <= 0:
            break
        if mint in decided or mint in state.positions:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            decided.add(mint)
            continue
        age = state.slot - (curve.created_slot or state.slot)
        if age > MAX_AGE_SLOTS:
            decided.add(mint)
            continue
        if curve.trades < MIN_TRADES or curve.real_quote_reserves < MIN_REAL_QUOTE:
            continue
        if price_ratio_bps(curve, base_quote, base_token) < MIN_LIFT_BPS:
            continue
        amount = min(state.max_buy_lamports(mint), STAKE_LAMPORTS)
        decided.add(mint)
        if amount < MIN_BUY_LAMPORTS or free < amount + tx:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        })
        entry_slot[mint] = state.slot
        free -= amount + tx
        slots -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
