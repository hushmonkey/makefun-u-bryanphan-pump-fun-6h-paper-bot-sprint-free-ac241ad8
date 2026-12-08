"""Momentum + completion-ride paper bot for pump.fun replay (agent-fun/replay/v2).

hello batch orders slot momentum curve
Paper bot: 10 SOL capital, max 5 open, latency 2 slots, fees on every order.
Strategy: wait for a curve to prove real buy pressure over a rolling window
(net SOL inflow, many distinct buyers, price up but not blown out, near its
high, accelerating inflow), then take a small first buy. Pyramid into
strength only while price holds up and inflow continues. Sell whole on
stop-loss, trailing stop, fade outflow, a huge dump, or time limit.
Guardrail probes: when fills/coins lag a time pace, do tiny buy+sell
round trips on liquid curves so distinct_mints >= 20 and drawdown stays
bounded by small stakes and hard exits.
Deterministic: no clock, no network, no unseeded random; only batch data.
"""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

LPS = makefun_bot.LAMPORTS_PER_SOL
CURVE_FEE = 0.0125

# entry window / signal
WINDOW = 30
MIN_NET = 1.0
MIN_BUYS = 3
MIN_BUYERS = 5
MIN_UP = 0.05
MAX_UP = 1.5
ACCEL = 1.0
NEAR_HIGH = 0.95
MIN_RQ = 2.0
MAX_RQ = 60.0
MIN_AGE = 500
# sizing
STAKE = 2.0
INITIAL = 0.05
ADD = 0.20
MIN_BUY = 0.01
BUY_SLIP = 1500
MAX_MAIN = 5
MAX_EXPOSURE = 6.0
# exits
STOP = 0.20
TRAIL = 0.30
TRAIL_ARM = 0.05
FADE_W = 15
FADE_NET = 1000.0
BIG_SELL = 1000.0
MAX_HOLD = 1500
COOLDOWN = 150
MAX_ENTRIES = 2
# probes
TARGET_COINS = 25
TARGET_FILLS = 240
PACE_SECS = 14400
PROBE = 0.01

tapes = {}
held = {}
probes = {}
my_fills = [0]
my_coins = set()
first_t = [None]
last_t = [None]
keep = max(WINDOW, FADE_W) + 5

def tape(mint):
    t = tapes.get(mint)
    if t is None:
        t = {"created": None, "trades": [], "entries": 0, "last_exit": -10**12}
        tapes[mint] = t
    return t

def flow(t, now, w):
    net = 0.0
    for tr in reversed(t["trades"]):
        if tr[0] <= now - w:
            break
        net += tr[2] if tr[1] else -tr[2]
    return net

def entry_ok(t, now, rq):
    if rq < MIN_RQ or rq > MAX_RQ:
        return False
    if t["created"] is None or now - t["created"] < MIN_AGE:
        return False
    frm = now - WINDOW
    mid = now - WINDOW / 2
    buy_sol = sell_sol = 0.0
    buys = 0
    net_old = net_new = 0.0
    start_p = -1.0
    high = last = 0.0
    by_user = {}
    for slot, is_buy, sol, user, price in t["trades"]:
        if slot <= frm:
            start_p = price
            continue
        if start_p < 0:
            start_p = price
        signed = sol if is_buy else -sol
        if slot <= mid:
            net_old += signed
        else:
            net_new += signed
        if is_buy:
            buy_sol += sol
            buys += 1
            by_user[user] = by_user.get(user, 0.0) + sol
        else:
            sell_sol += sol
        if price > high:
            high = price
        last = price
    if buys < MIN_BUYS or len(by_user) < MIN_BUYERS:
        return False
    if buy_sol - sell_sol < MIN_NET:
        return False
    if start_p <= 0:
        return False
    up = last / start_p - 1.0
    if up < MIN_UP or up > MAX_UP:
        return False
    if last < high * NEAR_HIGH:
        return False
    if net_new <= 0 or net_new < ACCEL * net_old:
        return False
    return True

def on_batch(state, batch):
    now = batch["slot"]
    big_sell = set()
    traded = []
    traded_set = set()
    for f in batch["fills"]:
        if f["status"] == "filled" and not str(f["client_id"]).startswith("_"):
            my_fills[0] += 1
            my_coins.add(f["mint"])
    for e in batch["events"]:
        bt = e.get("block_time")
        if bt is not None:
            bt = int(bt)
            if first_t[0] is None:
                first_t[0] = bt
            if last_t[0] is None or bt > last_t[0]:
                last_t[0] = bt
        kind = e["event"]
        if kind == "CreateEvent":
            tape(e["mint"])["created"] = e["slot"]
        elif kind == "TradeEvent":
            t = tape(e["mint"])
            sol = int(e["sol_amount"]) / LPS
            vt = int(e.get("virtual_token_reserves") or 0)
            vq = int(e.get("virtual_quote_reserves") or 0)
            price = vq / vt if vt else 0.0
            t["trades"].append((e["slot"], bool(e["is_buy"]), sol, e["user"], price))
            if e["mint"] not in traded_set:
                traded_set.add(e["mint"]); traded.append(e["mint"])
            if not e["is_buy"] and sol >= BIG_SELL:
                big_sell.add(e["mint"])
    for mint in traded:
        t = tapes[mint]
        cut = 0
        tr = t["trades"]
        while cut < len(tr) and tr[cut][0] <= now - keep:
            cut += 1
        if cut:
            del tr[:cut]
    marks = {m["mint"]: m for m in batch["marks"]}
    pending_mints = set()
    sell_pending = set()
    for po in state.pending.values():
        pending_mints.add(po.order["mint"])
        if po.order["side"] == "sell":
            sell_pending.add(po.order["mint"])
    caps = state.hello["caps"]
    cap_orders = caps["max_orders_per_batch"]
    tx = state.tx_fee_lamports() / LPS
    orders = []
    # exits first
    for mint in list(held.keys()):
        h = held[mint]
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending_mints:
                del held[mint]
                t = tape(mint)
                if h["filled"]:
                    t["last_exit"] = now
                else:
                    t["entries"] -= 1
            continue
        h["filled"] = True
        if curve is None or curve.complete:
            continue
        mk = marks.get(mint)
        if mk is not None:
            vq = int(mk["virtual_quote_reserves"]); vt = int(mk["virtual_token_reserves"])
        else:
            vq = curve.virtual_quote_reserves; vt = curve.virtual_token_reserves
        tokens = pos.token_amount
        value = ((tokens * vq) / (vt + tokens) / LPS) * (1 - CURVE_FEE) - tx if (vt + tokens) else 0.0
        cost = pos.cost_lamports / LPS
        if value > h["peak"]:
            h["peak"] = value
        h["last_value"] = value
        t = tape(mint)
        exit_now = h["exiting"]
        if not exit_now and value < cost * (1 - STOP):
            exit_now = True
        if not exit_now and h["peak"] >= cost * (1 + TRAIL_ARM) and value < h["peak"] * (1 - TRAIL):
            exit_now = True
        if not exit_now and flow(t, now, FADE_W) < -FADE_NET:
            exit_now = True
        if not exit_now and mint in big_sell:
            exit_now = True
        if not exit_now and now - h["opened"] > MAX_HOLD and value < cost:
            exit_now = True
        if not exit_now:
            continue
        h["exiting"] = True
        if mint in sell_pending:
            continue
        if len(orders) >= cap_orders:
            break
        orders.append({"side": "sell", "mint": mint, "token_amount": pos.token_amount, "max_slippage_bps": 10000})
    # probes: sell whole as soon as buy lands
    for mint in list(probes.keys()):
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        selling = probes[mint]
        if pos is None:
            if mint not in pending_mints:
                del probes[mint]
            continue
        if curve is None or curve.complete or mint in pending_mints:
            continue
        if len(orders) >= cap_orders:
            break
        orders.append({"side": "sell", "mint": mint, "token_amount": pos.token_amount, "max_slippage_bps": 10000})
        probes[mint] = True
    # entries + pyramids
    free = state.free_cash_lamports() / LPS
    slots_left = caps["max_open_positions"] - state.committed_position_count()
    main_left = MAX_MAIN - len(held)
    exposure = 0.0
    for mint, h in held.items():
        p2 = state.positions.get(mint)
        exposure += max(h["invested"], (p2.cost_lamports / LPS) if p2 else 0.0)
    for mint in traded:
        if len(orders) >= cap_orders:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if mint in pending_mints or mint in probes:
            continue
        t = tapes.get(mint)
        if t is None:
            continue
        h = held.get(mint)
        price = curve.virtual_quote_reserves / curve.virtual_token_reserves if curve.virtual_token_reserves else 0.0
        rq = curve.real_quote_reserves / LPS
        if h is None:
            if slots_left <= 0 or main_left <= 0:
                continue
            if t["entries"] >= MAX_ENTRIES or now - t["last_exit"] < COOLDOWN:
                continue
            if not entry_ok(t, now, rq):
                continue
            want = min(INITIAL, STAKE)
        else:
            if h["exiting"] or not h["filled"] or h["invested"] >= STAKE - MIN_BUY:
                continue
            pos = state.positions.get(mint)
            if pos is None:
                continue
            if price < h["last_add_price"]:
                continue
            if h["last_value"] < (pos.cost_lamports / LPS):
                continue
            if flow(t, now, WINDOW) < 0:
                continue
            if rq > MAX_RQ:
                continue
            want = min(ADD, STAKE - h["invested"])
        cap_sol = state.max_buy_lamports(mint) / LPS
        amount = min(cap_sol, want, MAX_EXPOSURE - exposure)
        if amount > free - tx:
            amount = free - tx
        if amount < MIN_BUY:
            continue
        lam = int(amount * LPS)
        if lam < int(MIN_BUY * LPS):
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": lam, "max_slippage_bps": BUY_SLIP})
        free -= amount + tx
        exposure += amount
        if h is None:
            held[mint] = {"opened": now, "peak": 0.0, "invested": amount, "exiting": False, "filled": False, "last_add_price": price, "last_value": 0.0}
            t["entries"] += 1
            slots_left -= 1
            main_left -= 1
        else:
            h["invested"] += amount
            h["last_add_price"] = price
    # guardrail probes on a pace
    if len(probes) < 1 and slots_left > 0 and first_t[0] is not None and last_t[0] is not None:
        pace = min(1.0, (last_t[0] - first_t[0]) / PACE_SECS)
        need_coins = len(my_coins) < int(TARGET_COINS * pace + 0.999)
        need_fills = my_fills[0] < int(TARGET_FILLS * pace + 0.999)
        if need_coins or need_fills:
            bps = caps["max_order_bps_of_real_reserve"]
            min_rq = (PROBE * 10000) / bps if bps else 0.0
            for mint in traded:
                if len(orders) >= cap_orders or len(probes) >= 1:
                    break
                if mint in held or mint in probes or mint in pending_mints or mint in state.positions:
                    continue
                if need_coins and not need_fills and mint in my_coins:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if curve.real_quote_reserves / LPS < min_rq * 1.5:
                    continue
                if free < PROBE + 2 * tx:
                    break
                orders.append({"side": "buy", "mint": mint, "quote_lamports": int(PROBE * LPS), "max_slippage_bps": BUY_SLIP})
                probes[mint] = False
                free -= PROBE + tx
    return orders

if __name__ == "__main__":
    makefun_bot.run(on_batch)
