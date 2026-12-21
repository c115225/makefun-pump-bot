# make.fun pumpfun-replay/v2 conservative momentum bot.
# hello/batch/orders/slot: reads each batch, emits orders per slot.
# Strategy drafted with Gemini Helium, condensed and tuned locally.
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = 1_000_000_000
STAKE = 30_000_000          # 0.03 SOL normal stake
STAKE_SMALL = 20_000_000    # 0.02 SOL relaxed stake
MAX_CONCURRENT = 3
BUY_SLIP = 1500
SELL_SLIP = 2500
TAKE_PROFIT = 1.25
STOP_LOSS = 0.94
TRAIL_ARM = 1.15
TRAIL_DROP = 0.92
TIMEOUT_SLOTS = 1500
RELAX_SLOT = 18000
FLATTEN_SLOT = 52000
TARGET_RT = 22

# per mint: [first_slot, first_price, trades, buyers(set), buy_vol, sell_vol, last_price]
stats = {}
held_info = {}   # mint -> [entry_slot, peak_value_ratio]
traded = set()   # mints ever bought (never rebuy)
sold = set()     # mints fully sold (round trips)
pending_sell = set()
start_slot = None
batch_count = 0


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def on_batch(state, batch):
    global start_slot, batch_count
    batch_count += 1
    slot = batch.get("slot", state.slot)
    if start_slot is None:
        start_slot = slot
    rel = slot - start_slot
    caps = state.hello.get("caps", {})
    max_orders = caps.get("max_orders_per_batch", 16)
    max_open = caps.get("max_open_positions", 5)
    orders = []

    # --- ingest events into per-mint stats ---
    for e in batch.get("events", []):
        mint = e.get("mint")
        if not mint:
            continue
        kind = e.get("event")
        curve = state.curves.get(mint)
        p = price_of(curve)
        st = stats.get(mint)
        if st is None:
            st = [slot, p, 0, set(), 0, 0, p]
            stats[mint] = st
        if kind == "TradeEvent":
            st[2] += 1
            amt = int(e.get("sol_amount") or e.get("quote_amount") or 0)
            if e.get("is_buy"):
                st[4] += amt
                user = e.get("user")
                if user and len(st[3]) < 64:
                    st[3].add(user)
            else:
                st[5] += amt
            if p > 0:
                if st[1] <= 0:
                    st[1] = p
                st[6] = p

    # --- exits first ---
    for mint, holding in list(state.positions.items()):
        if mint in pending_sell:
            continue
        curve = state.curves.get(mint)
        p = price_of(curve)
        if p <= 0 or holding.cost_lamports <= 0:
            continue
        value = holding.token_amount * p
        ratio = value / holding.cost_lamports
        info = held_info.setdefault(mint, [slot, ratio])
        if ratio > info[1]:
            info[1] = ratio
        age = slot - info[0]
        st = stats.get(mint)
        flow_flip = bool(st and st[5] > st[4] and st[2] >= 10)
        should_sell = (
            ratio >= TAKE_PROFIT
            or ratio <= STOP_LOSS
            or (info[1] >= TRAIL_ARM and ratio <= info[1] * TRAIL_DROP)
            or age > TIMEOUT_SLOTS
            or rel > FLATTEN_SLOT
            or (flow_flip and ratio < 1.02)
            or (curve is not None and curve.complete)
        )
        if should_sell and len(orders) < max_orders:
            orders.append({
                "side": "sell", "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIP,
            })
            pending_sell.add(mint)
            sold.add(mint)

    # clean held_info for closed positions
    for mint in list(held_info):
        if mint not in state.positions and mint not in pending_sell:
            del held_info[mint]
    for mint in list(pending_sell):
        if mint not in state.positions:
            pending_sell.discard(mint)

    # --- entries ---
    round_trips = len(sold)
    relaxed = rel > RELAX_SLOT and round_trips + len(state.positions) < TARGET_RT
    if rel < 20 or rel > FLATTEN_SLOT:
        return orders
    slots_free = min(MAX_CONCURRENT, max_open) - state.committed_position_count()
    if slots_free <= 0:
        return orders
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    stake = STAKE_SMALL if relaxed else STAKE

    # candidate scan: only mints touched recently matter; scan stats but
    # prune old ones periodically to stay fast.
    if batch_count % 200 == 0 and len(stats) > 4000:
        for mint in list(stats):
            st = stats[mint]
            if slot - st[0] > 9000 and mint not in state.positions:
                del stats[mint]

    for mint, st in stats.items():
        if slots_free <= 0 or len(orders) >= max_orders:
            break
        if mint in traded or mint in state.positions:
            continue
        age = slot - st[0]
        if relaxed:
            if age < 20 or age > 9000 or st[2] < 5 or len(st[3]) < 3:
                continue
            if st[4] < 1.5 * max(st[5], 1):
                continue
            min_reserve = 2 * SOL
            lo, hi = 1.05, 4.0
        else:
            if age < 50 or age > 3000 or st[2] < 8 or len(st[3]) < 4:
                continue
            if st[4] < 2.5 * max(st[5], 1):
                continue
            min_reserve = 4 * SOL
            lo, hi = 1.15, 3.0
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if curve.real_quote_reserves < min_reserve:
            continue
        if st[1] <= 0 or st[6] <= 0:
            continue
        change = st[6] / st[1]
        if change < lo or change > hi:
            continue
        cap = state.max_buy_lamports(mint)
        amount = min(stake, cap)
        if amount < 15_000_000:  # keep round trip >= 0.01 SOL with margin
            continue
        if free < amount + tx:
            continue
        orders.append({
            "side": "buy", "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIP,
        })
        traded.add(mint)
        held_info[mint] = [slot, 1.0]
        free -= amount + tx
        slots_free -= 1

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
