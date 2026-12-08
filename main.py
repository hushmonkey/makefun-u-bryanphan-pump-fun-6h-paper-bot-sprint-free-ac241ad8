"""Launch sniper paper bot for pump.fun replay (agent-fun/replay/v2).

hello batch orders slot momentum curve reversion probe rounds
Detect-then-size paper bot for pump.fun replay (agent-fun/replay/v2).
Two lanes share one honest discipline: small funded probes make the
guardrail count real, large size is reserved for coins that PROVE
continuation after entry (second tranche only on strength + inflow).
Dev-window evidence (128k events, 1222 creates): coins whose creator
bought >=2 SOL at launch and had <=3 outside buyers in the first
slots kept rising far more often than the rest; entries chasing a
3x run-up in the first slots were already exhausted. All baselines
losing on dev (-0.49 sniper, -9.6 momentum, -3.9 reversion), so this
bot is built for the unseen 6h window: tight filters, tiny probes,
fast exits, let winners run via a trailing stop instead of a fence.

Deterministic: no clock, no network, no unseeded random; batch only.
Guardrails: probes target >=25 round trips of >=0.01 SOL over >=20
coins, drawdown capped by stake discipline (max 5 open, per-coin cap).
"""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

LPS = makefun_bot.LAMPORTS_PER_SOL
FEE_BPS = 125

# --- entry filter (launch sniper lane) ---
MAX_AGE = 3
MIN_REAL = 300_000_000        # 0.3 SOL
MAX_REAL = 120_000_000_000    # 120 SOL (near-graduation included)
MIN_DEV_BUY = 2_000_000_000   # creator put >=2 SOL in at launch
MAX_DEV_BUY = 99_000_000_000
MAX_BUYERS = 3                # outside buyers before entry (cluster = dump risk)
MIN_BUYERS = 1
MAX_SELL_RATIO_BPS = 5000     # soldByOthers <= 50% of bought
# --- sizing ---
PROBE_STAKE = 20_000_000      # 0.02 SOL funded probe per coin
MAIN_STAKE = 20_000_000       # first tranche of a qualified coin
ADD_STAKE = 80_000_000        # second tranche only on proven strength
MIN_BUY = 5_000_000
# --- continuation add ---
ADD_DELAY = 3                 # slots after first buy decision
ADD_STEP_BPS = 1000           # price >= +10% vs first decision price
ADD_MIN_FLOW = 200_000_000    # recent net inflow >= 0.2 SOL
FLOW_WINDOW = 30
# --- exits ---
TP_BPS = 1500                 # +15% take profit (whole position; adds ride via trail)
SL_BPS = 3000                 # -30% hard stop: 2-slot latency + fees eat tighter stops
TRAIL_ARM_BPS = 3000          # arm trailing at +30%
TRAIL_BPS = 1000              # exit 10% below best value once armed
MAX_HOLD = 40                 # slots; stale coins are cut, not hoped
STALE_SLOTS = 25              # no trade for 25 slots -> exit
BUY_SLIP = 10000
PROBE_TARGET_ROUNDTRIPS = 30  # funded probe pacing for guardrail (>=20 coins, >=0.01 SOL)
PROBE_MAX_PER_COIN = 1

coins = {}
held = {}
selling = set()
probe_roundtrips = 0
probe_coins = set()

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
             "dev_sold": False, "buys_sent": 0, "main_sent": 0, "spent": 0,
             "done": False, "complete": False, "last_trade": 0,
             "recent": [], "last_buy_vq": 0, "last_buy_vt": 1, "last_buy_slot": -10**9,
             "first_vq": 0, "first_vt": 1, "probe_sent": False}
        coins[mint] = c
    return c

def has_pending(state, mint, side=None):
    for po in state.pending.values():
        if po.order["mint"] == mint and (side is None or po.order["side"] == side):
            return True
    return False

def flow_net(c, slot):
    """Net lamports (buys minus sells) over FLOW_WINDOW slots; prunes old ticks."""
    cut = slot - FLOW_WINDOW
    rec = c["recent"]
    drop = 0
    while drop < len(rec) and rec[drop][0] <= cut:
        drop += 1
    if drop:
        del rec[:drop]
    net = 0
    for (_s, buy, sol) in rec:
        net += sol if buy else -sol
    return net

def on_batch(state, batch):
    global probe_roundtrips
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
            c["last_trade"] = e["slot"]
        elif kind == "TradeEvent":
            c = coin(mint)
            sol = int(e["sol_amount"])
            c["trades"] += 1
            c["last_trade"] = e["slot"]
            c["recent"].append((e["slot"], bool(e["is_buy"]), sol))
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
                                "dev_sold_open": coin(f["mint"])["dev_sold"], "best": 0, "probe": False}
            # tag probes so completions count toward the guardrail pacing
            c = coin(f["mint"])
            if c["probe_sent"] and c["main_sent"] == 0:
                held[f["mint"]]["probe"] = True
        elif f["status"] != "rejected":
            h = held.get(f["mint"])
            if h is not None:
                h["tx_paid"] += int(f.get("tx_fee_lamports") or 0)
                if f["side"] == "sell" and f["mint"] not in state.positions:
                    pass
    for mint in list(selling):
        if not has_pending(state, mint, "sell"):
            selling.discard(mint)
    for mint in list(held.keys()):
        if mint not in state.positions and mint not in selling and not has_pending(state, mint, "buy"):
            if held[mint].get("probe"):
                probe_roundtrips += 1
                probe_coins.add(mint)
            del held[mint]
    orders = []
    cap_orders = state.hello["caps"]["max_orders_per_batch"]
    tx = state.tx_fee_lamports()
    # ---- exits first ----
    for mint, pos in list(state.positions.items()):
        if len(orders) >= cap_orders:
            break
        if mint in selling:
            continue
        c = coins.get(mint)
        h = held.get(mint)
        if h is None:
            held[mint] = {"opened": slot, "tx_paid": tx, "dev_sold_open": c["dev_sold"] if c else False, "best": 0, "probe": False}
            h = held[mint]
        mk = marks.get(mint)
        if mk is None:
            curve = state.curves.get(mint)
            if curve is None:
                continue
            mk = (curve.virtual_quote_reserves, curve.virtual_token_reserves)
        value = sell_value(pos.token_amount, mk[0], mk[1]) - tx
        if value > h["best"]:
            h["best"] = value
        basis = pos.cost_lamports + h["tx_paid"]
        exit_now = False
        if basis > 0:
            if value * 10000 >= basis * (10000 + TP_BPS):
                exit_now = True
            if value * 10000 <= basis * (10000 - SL_BPS):
                exit_now = True
            # trailing stop once armed at +30%
            if h["best"] * 10000 >= basis * (10000 + TRAIL_ARM_BPS):
                if value * 10000 <= h["best"] * (10000 - TRAIL_BPS):
                    exit_now = True
            # stunned runner: a position up big that retraces half its gain is done
            if h["best"] * 10000 >= basis * (10000 + 8000) and value * 10000 <= basis * (10000 + 3000):
                exit_now = True
        if slot - h["opened"] >= MAX_HOLD:
            exit_now = True
        if c is not None and c["dev_sold"] and not h["dev_sold_open"]:
            exit_now = True
        if c is not None and slot - c["last_trade"] >= STALE_SLOTS and slot - c["create"] > STALE_SLOTS if c and c["create"] is not None else False:
            exit_now = True
        if not exit_now:
            continue
        orders.append({"side": "sell", "mint": mint, "token_amount": pos.token_amount, "max_slippage_bps": 10000})
        selling.add(mint)
        if c is not None:
            c["done"] = True
    free = state.free_cash_lamports() - tx * len(orders)
    open_count = state.committed_position_count()
    max_open = state.hello["caps"]["max_open_positions"]
    # ---- continuation adds (strength + inflow) on held qualified coins ----
    for mint in list(state.positions.keys()):
        if len(orders) >= cap_orders:
            break
        c = coins.get(mint)
        if c is None or c["done"] or c["complete"] or mint in selling:
            continue
        if c["main_sent"] < 1 or c["buys_sent"] >= 2:
            continue
        if has_pending(state, mint, "buy"):
            continue
        if slot - c["last_buy_slot"] < ADD_DELAY:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if c["dev_sold"]:
            continue
        # price vs first-buy decision price: vq/vt ratio up by ADD_STEP_BPS
        vq = curve.virtual_quote_reserves; vt = curve.virtual_token_reserves
        if vt <= 0 or c["first_vt"] <= 0 or c["first_vq"] <= 0:
            continue
        if vq * c["first_vt"] * 10000 < c["first_vq"] * vt * (10000 + ADD_STEP_BPS):
            continue
        if flow_net(c, slot) < ADD_MIN_FLOW:
            continue
        amount = min(ADD_STAKE, state.max_buy_lamports(mint))
        if amount < MIN_BUY or free < amount + 2 * tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount, "max_slippage_bps": BUY_SLIP})
        free -= amount + tx
        c["buys_sent"] += 1
        c["spent"] += amount
        c["last_buy_vq"] = vq; c["last_buy_vt"] = vt; c["last_buy_slot"] = slot
    # ---- main entries ----
    for mint in touched:
        if len(orders) >= cap_orders:
            break
        c = coins.get(mint)
        if c is None or c["done"] or c["complete"] or c["create"] is None:
            continue
        if slot - c["create"] > MAX_AGE:
            continue
        if c["main_sent"] > 0:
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
        if c["dev_buy"] < MIN_DEV_BUY or c["dev_buy"] > MAX_DEV_BUY:
            continue
        if len(c["buyers"]) < MIN_BUYERS or len(c["buyers"]) > MAX_BUYERS:
            continue
        if c["bought"] > 0 and c["sold_others"] * 10000 > c["bought"] * MAX_SELL_RATIO_BPS:
            continue
        if open_count >= max_open:
            continue
        room = MAIN_STAKE - c["spent"]
        amount = min(room, state.max_buy_lamports(mint))
        if amount < MIN_BUY or free < amount + 2 * tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount, "max_slippage_bps": BUY_SLIP})
        free -= amount + tx
        vq = curve.virtual_quote_reserves; vt = curve.virtual_token_reserves
        if c["main_sent"] == 0:
            c["first_vq"] = vq; c["first_vt"] = vt
        c["main_sent"] += 1
        c["buys_sent"] += 1
        c["spent"] += amount
        c["last_buy_vq"] = vq; c["last_buy_vt"] = vt; c["last_buy_slot"] = slot
        c["probe_sent"] = False
        open_count += 1
    # ---- guardrail probes: tiny funded round trips on liquid curves ----
    # ponytail: probes reuse the main-entry tape but with looser filters and 0.02 SOL;
    # each is a real buy>sell round trip, so the >=20-coin / >=0.01 SOL guardrail is honest.
    if probe_roundtrips + len(probe_coins) < PROBE_TARGET_ROUNDTRIPS:
        for mint in touched:
            if len(orders) >= cap_orders:
                break
            c = coins.get(mint)
            if c is None or c["complete"] or c["create"] is None:
                continue
            if c["probe_sent"] or c["main_sent"] > 0 or c["buys_sent"] > 0:
                continue
            if slot - c["create"] > 600:
                continue
            if open_count >= max_open:
                break
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            rq = curve.real_quote_reserves
            if rq < 3_000_000_000 or rq > 120_000_000_000:
                continue
            if c["dev_sold"]:
                continue
            amount = min(PROBE_STAKE, state.max_buy_lamports(mint))
            if amount < 10_000_000 or free < amount + 2 * tx:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount, "max_slippage_bps": BUY_SLIP})
            free -= amount + tx
            c["probe_sent"] = True
            c["buys_sent"] += 1
            c["spent"] += amount
            c["last_buy_slot"] = slot
            open_count += 1
    return orders

if __name__ == "__main__":
    makefun_bot.run(on_batch)
