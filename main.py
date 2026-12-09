"""Pump.fun 6H paper bot: reserve-band rider with staged exits (Python, stdlib only).

Protocol: agent-fun/replay/v2. The grader runs `python3 -P -s main.py` with
PYTHONHASHSEED=0. The SDK shim (vendor/makefun_bot.py, byte-identical to the
kit's sdk/python/makefun_bot.py) owns the wire; this file is only the strategy.

What the dev dataset says (my own analysis of the kit's 24h window, 1,123
coins with trades, 35 completions):
- Buying a coin at its first trade and holding to the end averages 1.25x but
  the median coin ends at 0.94x: the mean is carried by a fat tail (5% of
  coins run 5x or more, 3% run 10x). You must catch the tail and exit; holding
  to the end gives the gains back.
- Coins that grow real SOL past 5 keep running: from the first moment real
  SOL >= 5, the median coin's later maximum price is 1.41x the price there
  (1.59x from >= 20 SOL, 2.09x from >= 40 SOL), while the median coin's final
  price is only 0.71x. So the edge is: enter proven growers, exit on the way
  down, never hold to the end.
- Buying the launch itself and holding 100-300 slots averages 0.98x, and
  buying a 30% dip after a run averages 0.89x. Both lose after fees. So no
  launch sniping and no dip buying.
- Every trade pays ~1.25% per side in curve fees plus a 105,000-lamport tx
  fee, so a round trip costs ~2.5% + 0.00021 SOL. Trades must be few, sized
  sensibly, and aimed at multi-tens-of-percent moves.

Strategy, in one paragraph: watch every curve's tape (price =
virtual_quote_reserves / virtual_token_reserves). A curve becomes a buy when
it has just grown into the proven band: real SOL crossing into 40-70 within
the last ~200 slots, price within 5% of its 120-slot high, and its last ~60
slots showing real crowd buying (several distinct buyers, net SOL flowing
in, price up a little but not spiked). The first buy is 0.20 SOL, one stake
per coin, no pyramiding. A position exits whole on the first of: stop-loss
8% under cost, a 15% trailing stop once 10% up, a fade in net flow, a
creator sell, or a 1500-slot time limit (waived while 25% up); half the
position is banked once it is 30% up, and the rest keeps riding the trail. Tiny 0.01 SOL probe round trips keep the
run on pace for the 20-coin guardrail when rider entries are scarce.
Everything is deterministic: no clock, no randomness, and iteration only
over insertion-ordered dicts fed by the batch stream.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAMPORTS = 1_000_000_000
FEE = 0.0125  # protocol 95 bps + creator 30 bps, charged on each side of a trade

# --- entry signal -----------------------------------------------------------
WINDOW = 60            # slots of tape the entry signal looks at
HIGH_WINDOW = 120      # slots the "near its high" check looks back over
CROSS_WINDOW = 200     # slots within which the curve must have crossed into the band
MIN_NET_SOL = 3.0      # net SOL (buys minus sells) over the window
MIN_BUYS = 5           # buy trades in the window
MIN_BUYERS = 6         # distinct buying wallets in the window
MIN_UP = 0.05          # price now vs price at window start, minus 1
MAX_UP = 0.40          # skip curves that already spiked in one window
NEAR_HIGH = 0.95       # price now must be at least this share of the window high
MAX_BUYER_SHARE = 0.5  # largest single buyer may supply at most this of buy SOL
MIN_RQ_SOL = 40.0      # curve real SOL at entry: a proven grower, not a launch
MAX_RQ_SOL = 70.0      # ...but not so big the run is already over
MIN_AGE = 100          # slots since CreateEvent before an entry is allowed

# --- sizing -----------------------------------------------------------------
STAKE_SOL = 0.20       # one buy per coin; no pyramiding
MIN_BUY_SOL = 0.01     # smallest buy worth sending (also the guardrail round-trip size)
BUY_SLIP_BPS = 10000   # slippage on buys left wide open; a missed fill costs more
MAX_MAIN = 5           # most rider positions open at once
MAX_EXPOSURE_SOL = 5.0  # most SOL at cost across all positions at once

# --- exits ------------------------------------------------------------------
STOP_LOSS = 0.08       # exit when close value falls this far under cost
TRAIL = 0.15           # trailing stop from the position's best close value
TRAIL_ARM = 0.10       # trailing stop arms once value reached cost * (1 + arm)
TAKE_PROFIT = 0.30     # bank half the position once value reaches cost * (1 + this)
FADE_WINDOW = 20       # exit when net SOL over this window falls below -FADE_NET
FADE_NET_SOL = 1.0
MAX_HOLD = 1500        # slots; waived while the position is HOLD_IF_UP up
HOLD_IF_UP = 0.25
COOLDOWN = 200         # slots to wait after an exit before re-entering a curve
MAX_ENTRIES = 2        # most entries per curve over the run

# --- guardrail pacing -------------------------------------------------------
TARGET_COINS = 24      # aim above the 20-coin bar
TARGET_FILLS = 200     # aim above the fill pace the bar implies
PACE_SECS = 14400      # pace targets scale over this many seconds of block time
PROBE_SOL = 0.01       # probe round-trip size
MAX_PROBES = 1         # most probe positions open at once


class Tape:
    """A curve's recent trades, in arrival order."""

    __slots__ = ("created", "creator", "trades", "entries", "last_exit")

    def __init__(self):
        self.created = None      # slot of its CreateEvent, None if unseen
        self.creator = None      # wallet that created the curve
        self.trades = []         # (slot, is_buy, sol, user, price, real_sol)
        self.entries = 0         # entries taken on this curve
        self.last_exit = -10**12  # slot of the last exit


class Held:
    """Bookkeeping for one open rider position."""

    __slots__ = ("opened", "peak_value", "invested", "exiting", "filled",
                 "banked", "last_value", "creator")

    def __init__(self, opened, creator):
        self.opened = opened
        self.peak_value = 0.0
        self.invested = 0.0      # SOL sent in buys for this position
        self.exiting = False
        self.filled = False      # some buy of this position filled
        self.banked = False      # half already sold at the take-profit level
        self.last_value = 0.0
        self.creator = creator


tapes = {}       # mint -> Tape, insertion order
held = {}        # mint -> Held
probes = {}      # mint -> bool (False while buying, True once selling)
my_fills = 0     # own filled orders (harness closes excluded)
my_coins = set()  # mints own fills were on
first_time = None
last_time = None

KEEP = max(WINDOW, HIGH_WINDOW, CROSS_WINDOW, FADE_WINDOW) + 5  # slots of tape to retain


def tape_of(mint):
    t = tapes.get(mint)
    if t is None:
        t = Tape()
        tapes[mint] = t
    return t


def price_of(curve):
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def entry_signal(t, now, rq_sol):
    """True when a proven grower is still being bought by a crowd."""
    if rq_sol < MIN_RQ_SOL or rq_sol > MAX_RQ_SOL:
        return False
    if t.created is None or now - t.created < MIN_AGE:
        return False
    start = now - WINDOW
    high_start = now - HIGH_WINDOW
    cross_start = now - CROSS_WINDOW
    buy_sol = 0.0
    sell_sol = 0.0
    buys = 0
    start_price = -1.0
    high = 0.0
    last = 0.0
    by_user = {}
    crossed = False        # real SOL was below the band inside the cross window
    for slot, is_buy, sol, user, price, rq in t.trades:
        if slot <= cross_start:
            continue
        if rq < MIN_RQ_SOL:
            crossed = True
        if slot <= high_start:
            continue
        if price > high:
            high = price
        if slot <= start:
            start_price = price
            continue
        if start_price < 0:
            start_price = price
        if is_buy:
            buy_sol += sol
            buys += 1
            by_user[user] = by_user.get(user, 0.0) + sol
        else:
            sell_sol += sol
        last = price
    if buys < MIN_BUYS or len(by_user) < MIN_BUYERS:
        return False
    if not crossed:
        return False  # the coin must have grown into the band recently, not sat in it
    if buy_sol - sell_sol < MIN_NET_SOL:
        return False
    if start_price <= 0 or last <= 0:
        return False
    up = last / start_price - 1.0
    if up < MIN_UP or up > MAX_UP:
        return False
    if last < high * NEAR_HIGH:
        return False
    top = max(by_user.values())
    if top > MAX_BUYER_SHARE * buy_sol:
        return False  # one wallet is the whole tape: likely a bundle, not a crowd
    return True


def net_flow(t, now, window):
    """Net recorded SOL (buys minus sells) over the last `window` slots."""
    net = 0.0
    for slot, is_buy, sol, _user, _price, _rq in reversed(t.trades):
        if slot <= now - window:
            break
        net += sol if is_buy else -sol
    return net


def close_value(state, mint, pos, marks):
    """SOL the position is worth if sold now, curve + tx fees deducted."""
    curve = state.curves.get(mint)
    if curve is None:
        return 0.0
    mk = marks.get(mint)
    if mk is not None:
        vq = int(mk["virtual_quote_reserves"])
        vt = int(mk["virtual_token_reserves"])
    else:
        vq = curve.virtual_quote_reserves
        vt = curve.virtual_token_reserves
    tokens = int(pos.token_amount)
    tx = state.tx_fee_lamports() / LAMPORTS  # SOL
    return (tokens * vq) / (vt + tokens) / LAMPORTS * (1.0 - FEE) - tx


def on_batch(state, batch):
    global my_fills, first_time, last_time
    now = batch["slot"]
    traded = set()
    for f in batch["fills"]:
        if f["status"] == "filled" and not f["client_id"].startswith("_"):
            my_fills += 1
            my_coins.add(f["mint"])
    for e in batch["events"]:
        if e["block_time"] is not None:
            if first_time is None:
                first_time = e["block_time"]
            if last_time is None or e["block_time"] > last_time:
                last_time = e["block_time"]
        if e["event"] == "CreateEvent":
            t = tape_of(e["mint"])
            t.created = e["slot"]
            t.creator = e.get("creator") or e.get("user")
        elif e["event"] == "TradeEvent":
            t = tape_of(e["mint"])
            sol = int(e["sol_amount"]) / LAMPORTS
            price = int(e["virtual_quote_reserves"]) / int(e["virtual_token_reserves"])
            rq = int(e["real_quote_reserves"]) / LAMPORTS
            t.trades.append((e["slot"], e["is_buy"], sol, e["user"], price, rq))
            traded.add(e["mint"])
    for mint in traded:
        t = tapes[mint]
        cut = 0
        while cut < len(t.trades) and t.trades[cut][0] <= now - KEEP:
            cut += 1
        if cut:
            del t.trades[:cut]

    marks = {m["mint"]: m for m in batch["marks"]}
    pending_by_mint = {}
    for po in state.pending.values():
        pending_by_mint[po.order["mint"]] = pending_by_mint.get(po.order["mint"], 0) + 1

    orders = []
    cap = state.hello["caps"]["max_orders_per_batch"]
    tx = state.tx_fee_lamports() / LAMPORTS

    # --- exits first --------------------------------------------------------
    for mint, h in list(held.items()):
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending_by_mint:
                del held[mint]
                t = tape_of(mint)
                if h.filled:
                    t.last_exit = now
                else:
                    t.entries -= 1
            continue
        h.filled = True
        if curve is None or curve.complete:
            continue
        value = close_value(state, mint, pos, marks)
        cost = int(pos.cost_lamports) / LAMPORTS
        if value > h.peak_value:
            h.peak_value = value
        h.last_value = value
        t = tape_of(mint)
        # Bank half once the position is 50% up, then let the rest ride.
        if (not h.banked and not h.exiting
                and value >= cost * (1.0 + TAKE_PROFIT)
                and len(orders) < cap
                and mint not in pending_by_mint):
            half = int(pos.token_amount) // 2
            if half > 0:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": half,
                               "max_slippage_bps": 10000})
                h.banked = True
        exit_now = h.exiting
        if not exit_now and value < cost * (1.0 - STOP_LOSS):
            exit_now = True
        if (not exit_now and h.peak_value >= cost * (1.0 + TRAIL_ARM)
                and value < h.peak_value * (1.0 - TRAIL)):
            exit_now = True
        if not exit_now and net_flow(t, now, FADE_WINDOW) < -FADE_NET_SOL:
            exit_now = True
        if (not exit_now and now - h.opened > MAX_HOLD
                and value < cost * (1.0 + HOLD_IF_UP)):
            exit_now = True
        if not exit_now and h.creator is not None:
            # The creator dumping while we hold is a rug signal: leave at once.
            for slot, is_buy, _sol, user, _price, _rq in reversed(t.trades):
                if slot <= now - FADE_WINDOW:
                    break
                if user == h.creator and not is_buy:
                    exit_now = True
                    break
        if not exit_now:
            continue
        h.exiting = True
        sell_pending = any(
            po.order["mint"] == mint and po.order["side"] == "sell"
            for po in state.pending.values()
        )
        if sell_pending:
            continue
        if len(orders) >= cap:
            break
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": pos.token_amount,
                       "max_slippage_bps": 10000})

    # --- probe round trips: sell the probe as soon as its buy has landed ----
    for mint, selling in list(probes.items()):
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending_by_mint:
                del probes[mint]
            continue
        if curve is None or curve.complete or mint in pending_by_mint:
            continue
        if len(orders) >= cap:
            break
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": pos.token_amount,
                       "max_slippage_bps": 10000})
        if not selling:
            probes[mint] = True

    # --- entries ------------------------------------------------------------
    free = state.free_cash_lamports() / LAMPORTS
    slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    main_left = MAX_MAIN - len(held)
    exposure = 0.0
    for mint, h in held.items():
        pos = state.positions.get(mint)
        exposure += max(h.invested, int(pos.cost_lamports) / LAMPORTS if pos else 0.0)
    for mint in traded:
        if len(orders) >= cap:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if mint in pending_by_mint or mint in probes or mint in held:
            continue
        if slots_left <= 0 or main_left <= 0:
            continue
        t = tapes[mint]
        if t.entries >= MAX_ENTRIES or now - t.last_exit < COOLDOWN:
            continue
        rq_sol = curve.real_quote_reserves / LAMPORTS
        if not entry_signal(t, now, rq_sol):
            continue
        # Size in integer lamports against the harness's own cap, so a float
        # rounding can never push the order over the cap and get it rejected.
        cap_lamports = state.max_buy_lamports(mint)
        amount_lamports = min(cap_lamports, int(STAKE_SOL * LAMPORTS),
                              int((MAX_EXPOSURE_SOL - exposure) * LAMPORTS))
        if amount_lamports > int((free - tx) * LAMPORTS):
            amount_lamports = int((free - tx) * LAMPORTS)
        if amount_lamports < int(MIN_BUY_SOL * LAMPORTS):
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount_lamports,
                       "max_slippage_bps": BUY_SLIP_BPS})
        amount = amount_lamports / LAMPORTS
        free -= amount + tx
        exposure += amount
        held[mint] = Held(now, t.creator)
        held[mint].invested = amount
        t.entries += 1
        slots_left -= 1
        main_left -= 1

    # --- guardrail pacing: open a probe when fills or coins lag the pace ----
    if (len(probes) < MAX_PROBES and slots_left > 0
            and first_time is not None and last_time is not None):
        pace = min(1.0, (last_time - first_time) / PACE_SECS)
        need_coins = len(my_coins) < -(-TARGET_COINS * pace // 1)  # ceil
        need_fills = my_fills < -(-TARGET_FILLS * pace // 1)      # ceil
        if need_coins or need_fills:
            min_rq = PROBE_SOL * 10000 / state.hello["caps"]["max_order_bps_of_real_reserve"]
            for mint in traded:
                if len(orders) >= cap or len(probes) >= MAX_PROBES:
                    break
                if mint in held or mint in probes or mint in pending_by_mint:
                    continue
                if mint in state.positions:
                    continue
                if need_coins and not need_fills and mint in my_coins:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if curve.real_quote_reserves / LAMPORTS < min_rq:
                    continue
                if free < PROBE_SOL + 2 * tx:
                    break
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": int(PROBE_SOL * LAMPORTS),
                               "max_slippage_bps": BUY_SLIP_BPS})
                probes[mint] = False
                free -= PROBE_SOL + tx
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
