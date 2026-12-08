"""Launch sniper paper bot for pump.fun replay (agent-fun/replay/v2).

hello batch orders slot momentum curve
Paper bot: buys only in first slots after CreateEvent when opening tape
passes a rug filter (real SOL in range, few non-creator buyers, creator
has not sold, dev buy bounded). Takes profit fast, cuts losers fast,
never holds past a few slots, exits if creator sells. Small stake keeps
drawdown tiny; many coins satisfy the >=20 round-trip guardrail.
Deterministic: no clock, no network, no unseeded random; batch data only.
"""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

LPS = makefun_bot.LAMPORTS_PER_SOL
FEE_BPS = 125

MAX_AGE = 3
STAKE = 20_000_000          # 0.02 SOL aim per coin
MIN_BUY = 5_000_000         # 0.005 SOL
MIN_REAL = 1_000_000_000    # 1 SOL
MAX_REAL = 30_000_000_000   # 30 SOL
MAX_DEV_BUY = 2_500_000_000
MAX_BUYERS = 4
MIN_BUYERS = 1
TP_BPS = 800                # +8%
SL_BPS = 600                # -6%
MAX_HOLD = 6
BUY_SLIP = 10000

coins = {}
held = {}
selling = set()

def sell_value(tokens, vq, vt):
    if tokens <= 0 or vt <= 0:
        return 0
    q = (tokens * vq) // (vt + tokens)
    return q - (q * FEE_BPS + 9999) // 10000

def coin(mint):
    c = coins.get(mint)
    if c is None:
        c = {"create": None, "creator": None, "vq0": 0, "vt0": 1, "dev_buy": 0,
             "trades": 0, "buyers": set(), "bought": 0, "sold_others": 0,
             "dev_sold": False, "buys_sent": 0, "spent": 0, "done": False, "complete": False}
        coins[mint] = c
    return c

def has_pending(state, mint, side=None):
    for po in state.pending.values():
        if po.order["mint"] == mint and (side is None or po.order["side"] == side):
            return True
    return False

def on_batch(state, batch):
    slot = batch["slot"]
    touched = []
    seen = set()
    for e in batch["events"]:
        kind = e["event"]
        mint = e["mint"]
        if mint not in seen:
            seen.add(mint); touched.append(mint)
        if kind == "CreateEvent":
            c = coin(mint)
            c["create"] = e["slot"]; c["creator"] = e.get("creator") or e.get("user")
            c["vq0"] = int(e.get("virtual_quote_reserves") or 0)
            c["vt0"] = int(e.get("virtual_token_reserves") or 1)
        elif kind == "TradeEvent":
            c = coin(mint)
            sol = int(e["sol_amount"])
            c["trades"] += 1
            is_dev = (e["user"] == c["creator"])
            if e["is_buy"]:
                c["bought"] += sol
                if is_dev and c["create"] is not None and e["slot"] == c["create"]:
                    c["dev_buy"] += sol
                elif not is_dev:
                    c["buyers"].add(e["user"])
            else:
                if is_dev:
                    c["dev_sold"] = True
                else:
                    c["sold_others"] += sol
        else:
            c = coin(mint)
            c["complete"] = True; c["done"] = True
    marks = {}
    for m in batch["marks"]:
        marks[m["mint"]] = (int(m["virtual_quote_reserves"]), int(m["virtual_token_reserves"]))
    for f in batch["fills"]:
        cid = str(f["client_id"])
        if cid.startswith("_"):
            held.pop(f["mint"], None)
            selling.discard(f["mint"])
            continue
        if f["status"] == "filled" and f["side"] == "buy" and f["mint"] not in held:
            held[f["mint"]] = {"opened": f["slot"], "tx_paid": int(f.get("tx_fee_lamports") or 0),
                                "dev_sold_open": coin(f["mint"])["dev_sold"]}
        elif f["status"] != "rejected":
            h = held.get(f["mint"])
            if h is not None:
                h["tx_paid"] += int(f.get("tx_fee_lamports") or 0)
    for mint in list(selling):
        if not has_pending(state, mint, "sell"):
            selling.discard(mint)
    for mint in list(held.keys()):
        if mint not in state.positions and mint not in selling and not has_pending(state, mint, "buy"):
            del held[mint]
    orders = []
    cap_orders = state.hello["caps"]["max_orders_per_batch"]
    tx = state.tx_fee_lamports()
    # exits first
    for mint, pos in list(state.positions.items()):
        if len(orders) >= cap_orders:
            break
        if mint in selling:
            continue
        c = coins.get(mint)
        h = held.get(mint)
        if h is None:
            held[mint] = {"opened": slot, "tx_paid": tx, "dev_sold_open": c["dev_sold"] if c else False}
            h = held[mint]
        mk = marks.get(mint)
        if mk is None:
            curve = state.curves.get(mint)
            if curve is None:
                continue
            mk = (curve.virtual_quote_reserves, curve.virtual_token_reserves)
        value = sell_value(pos.token_amount, mk[0], mk[1]) - tx
        basis = pos.cost_lamports + h["tx_paid"]
        exit_now = False
        if basis > 0:
            if value * 10000 >= basis * (10000 + TP_BPS):
                exit_now = True
            if value * 10000 <= basis * (10000 - SL_BPS):
                exit_now = True
        if slot - h["opened"] >= MAX_HOLD:
            exit_now = True
        if c is not None and c["dev_sold"] and not h["dev_sold_open"]:
            exit_now = True
        if not exit_now:
            continue
        orders.append({"side": "sell", "mint": mint, "token_amount": pos.token_amount, "max_slippage_bps": 10000})
        selling.add(mint)
        if c is not None:
            c["done"] = True
    # entries
    free = state.free_cash_lamports() - tx * len(orders)
    open_count = state.committed_position_count()
    for mint in touched:
        if len(orders) >= cap_orders:
            break
        c = coins.get(mint)
        if c is None or c["done"] or c["complete"] or c["create"] is None:
            continue
        age = slot - c["create"]
        if age > MAX_AGE:
            c["done"] = True
            continue
        if c["buys_sent"] > 0:
            continue
        if open_count >= state.hello["caps"]["max_open_positions"]:
            continue
        if c["dev_sold"]:
            c["done"] = True
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        rq = curve.real_quote_reserves
        if rq < MIN_REAL or rq > MAX_REAL:
            continue
        if c["dev_buy"] > MAX_DEV_BUY:
            continue
        if len(c["buyers"]) < MIN_BUYERS or len(c["buyers"]) > MAX_BUYERS:
            continue
        if c["bought"] - c["sold_others"] <= 0:
            continue
        room = STAKE - c["spent"]
        amount = min(room, state.max_buy_lamports(mint))
        if amount < MIN_BUY or free < amount + 2 * tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount, "max_slippage_bps": BUY_SLIP})
        free -= amount + tx
        c["buys_sent"] += 1
        c["spent"] += amount
        open_count += 1
    return orders

if __name__ == "__main__":
    makefun_bot.run(on_batch)
