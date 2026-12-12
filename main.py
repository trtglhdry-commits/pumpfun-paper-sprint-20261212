"""Launch-Quality Scalper: pump.fun paper sprint bot.

What the kit dev set (24h, 1222 creates, 35 completions) actually shows:
- Everything happens in the first minutes. Reserve-threshold crossings have
  median age ~0-1 min, and the median coin is below its crossing price
  30 min later at every threshold. Holding for hours is holding a corpse.
- Launch quality predicts continuation: >=~20 SOL of buy volume in the
  first 10 seconds, or >=~11 SOL bundled in the first 2 slots, completed
  ~18-19% of the time (vs 0-1% for the low tercile) with ~2x mean forward
  price. A creator who has sold, or who bought >~3 SOL themselves, or a
  coin already crowded with buyers, almost never completes.
- Fees are ~125 bps/side plus tx, so the round trip must clear ~3%; the
  median forward move is negative, so exits must be fast and mechanical.

Strategy: enter only high-launch-quality coins (early/bundle volume, creator
holds a modest stake and has not sold, not yet crowded, price near its high
but not already vertical vs 60s ago), size at the 1%-of-reserves cap,
repeat cap buys in the first 30s to build size past the per-batch cap, then
exit on the first of: +20% take-profit (all), 6% trailing stop, hard stop,
flow reversal, or 4-minute time stop. One entry per coin, ever.
Validated walk-forward on the dev set (both 12h halves, 6h quarters) with a
replica simulator (curve math, 125 bps fees, 2-slot latency, size cap) and
confirmed with the kit's grade-local. Guardrail: if fewer than 20 coins have
traded after 1.5h, thresholds relax so the 20-coin minimum is met.
Deterministic: no clock, no randomness; time comes from event timestamps.
The hello/batch/orders/slot protocol is handled by vendor/makefun_bot.py.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters ---
# Dev-set fact: crossings of every reserve threshold happen within ~1 minute
# of creation and the median coin is below its crossing price 30 min later.
# The tradeable move is the first minutes; everything is seconds-scale.
MIN_REAL_SOL = 5.0          # proven demand; cap is >=0.05 SOL here
MAX_REAL_SOL = 50.0         # above this completion is one trade away, no edge
MAX_AGE_SEC = 300           # launch momentum only
ATH_PROXIMITY = 0.92        # price must be within 8% of all-time high
FLOW_WINDOW = 30            # seconds of trade flow for the entry signal
MIN_BUY_VOL_SOL = 0.5       # absolute buy flow in window
MIN_BUY_SHARE = 0.60        # buys / (buys + sells) in window
MIN_UNIQUE_BUYERS = 3
MAX_TOTAL_BUYERS = 30       # many buyers already = retail FOMO top (dev set)
MAX_TOP_BUYER_SHARE = 0.80  # a whale push is fine; a solo wallet is not
MIN_PRICE_RISE = 0.0        # launch filters below carry the signal
# Launch-quality filters (dev set, from real>=5 crossing, next 10 min):
# early buy volume >= ~20 SOL in 10s or >= ~11 SOL bundled in the first
# 2 slots completed ~18-19% with end mean ~2.0x; creator net buy in
# (0, 3] SOL completed 13% vs 2-4% outside it.
MIN_EARLY_BUY_VOL = 25.0
MIN_BUNDLE_SOL = 15.0
MAX_CREATOR_BUY_SOL = 3.5
RISE_WINDOW = 60
MAX_ENTRIES_PER_COIN = 1
REENTRY_COOLDOWN_SEC = 300

# --- sizing ---
TARGET_BUY_SOL = 0.50       # per-order target; the 1% cap usually binds
CAP_SAFETY = 1.00           # buy the full cap; harness checks it at decision
MAX_COIN_COST_FRAC = 0.30   # per-coin cost cap vs starting capital
MIN_BUY_LAMPORTS = 11_000_000  # guardrail round trip is >= 0.01 SOL

# --- exits ---
TRAIL_STOP = 0.06           # sell all 6% below post-entry high
HARD_STOP = 0.88            # sell all at 88% of average cost price
TIME_STOP_SEC = 240         # completers finish in ~1 min; dead after 4
TIME_STOP_MIN_GAIN = 1.08   # ...unless it is up at least 8%
TP_GAIN = 1.20              # bank all at +20%: median coin dies after peak
TP_FRACTION = 1.0
FLOW_EXIT_WINDOW = 30
MAX_RISE_60 = 1.5           # skip entries already vertical vs 60s ago
ADD_ON_WINNER = False       # pyramid only into proven winners
ADD_MIN_GAIN = 1.30
ADD_COOLDOWN_SEC = 20
MAX_COIN_COST_SOL = 2.0
ENTRY_PYRAMID = True        # repeat cap buys in the first seconds after entry
ENTRY_PYRAMID_SEC = 30
ENTRY_PYRAMID_MAX_RISE = 1.10
ENTRY_PYRAMID_COOLDOWN = 5
ENTRY_PYRAMID_MAX_COST_SOL = 1.0

SLIPPAGE_BPS = 10_000


class Coin:
    __slots__ = ("created_ts", "creator", "ath", "last_price", "hist", "flow",
                 "complete", "entry_ath", "first_buy_ts", "last_buy_ts",
                 "tp_done", "bought", "entries", "last_exit_ts",
                 "buyers", "creator_sold", "early_buy_vol", "bundle_sol",
                 "first_trade_slot", "creator_buy_sol", "first_price")

    def __init__(self, ts, creator):
        self.created_ts = ts
        self.creator = creator
        self.ath = 0.0
        self.last_price = 0.0
        self.hist = deque()   # (ts, price) sampled, ~10 min
        self.flow = deque()   # (ts, is_buy, sol, user), ~5 min
        self.complete = False
        self.entry_ath = 0.0
        self.first_buy_ts = None
        self.last_buy_ts = -10**9
        self.tp_done = False
        self.bought = False
        self.entries = 0
        self.last_exit_ts = -10**9
        self.buyers = set()
        self.creator_sold = False
        self.early_buy_vol = 0.0
        self.bundle_sol = 0.0
        self.first_trade_slot = None
        self.creator_buy_sol = 0.0
        self.first_price = 0.0


coins = {}
start_ts = None
traded_mints = set()


def _price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def _flow_stats(coin, now, window):
    buy = sell = 0.0
    buyers = {}
    for ts, is_buy, sol, user in coin.flow:
        if ts < now - window:
            continue
        if is_buy:
            buy += sol
            buyers[user] = buyers.get(user, 0.0) + sol
        else:
            sell += sol
    top = max(buyers.values()) if buyers else 0.0
    return buy, sell, len(buyers), (top / buy if buy > 0 else 1.0)


def _price_ago(coin, now, seconds):
    target = now - seconds
    best = None
    for ts, price in coin.hist:
        if ts <= target:
            best = price
        else:
            break
    if best is None and coin.hist:
        best = coin.hist[0][1]
    return best


def _entry_ok(coin, curve, now, relaxed):
    real_sol = curve.real_quote_reserves / SOL
    if real_sol < (2.0 if relaxed else MIN_REAL_SOL) or real_sol > MAX_REAL_SOL:
        return False
    if coin.created_ts is not None and now - coin.created_ts > (600 if relaxed else MAX_AGE_SEC):
        return False
    if not relaxed:
        if coin.creator_sold:
            return False
        if len(coin.buyers) > MAX_TOTAL_BUYERS:
            return False
        if coin.creator_buy_sol > MAX_CREATOR_BUY_SOL:
            return False
        if (coin.early_buy_vol < MIN_EARLY_BUY_VOL
                and coin.bundle_sol < MIN_BUNDLE_SOL):
            return False
    price = coin.last_price
    if price <= 0 or coin.ath <= 0 or price < ATH_PROXIMITY * coin.ath:
        return False
    if coin.entries >= MAX_ENTRIES_PER_COIN:
        return False
    if now - coin.last_exit_ts < REENTRY_COOLDOWN_SEC:
        return False
    ago = _price_ago(coin, now, RISE_WINDOW)
    if ago and price < ago * (1.0 + (0.05 if relaxed else MIN_PRICE_RISE)):
        return False
    if ago and price > ago * MAX_RISE_60:
        return False
    buy, sell, uniq, top_share = _flow_stats(coin, now, FLOW_WINDOW)
    if buy < (0.5 if relaxed else MIN_BUY_VOL_SOL):
        return False
    if buy + sell <= 0 or buy / (buy + sell) < (0.55 if relaxed else MIN_BUY_SHARE):
        return False
    if uniq < (4 if relaxed else MIN_UNIQUE_BUYERS):
        return False
    if top_share > MAX_TOP_BUYER_SHARE:
        return False
    return True


def on_batch(state, batch):
    global start_ts
    events = batch["events"]
    now = None
    touched = []
    seen = set()
    for e in events:
        ts = int(e.get("timestamp") or 0)
        if ts:
            now = ts if now is None else max(now, ts)
        mint = e["mint"]
        coin = coins.get(mint)
        if e["event"] == "CreateEvent":
            if coin is None:
                coin = Coin(ts or None, e.get("creator"))
                coins[mint] = coin
        elif coin is None:
            coin = Coin(None, e.get("creator"))
            coins[mint] = coin
        if e["event"] == "TradeEvent":
            sol_amt = int(e.get("sol_amount") or 0) / SOL
            coin.flow.append((ts, bool(e.get("is_buy")), sol_amt, e.get("user")))
            if coin.first_trade_slot is None:
                coin.first_trade_slot = e.get("slot")
            if e.get("is_buy"):
                coin.buyers.add(e.get("user"))
                if coin.created_ts is not None and ts <= coin.created_ts + 10:
                    coin.early_buy_vol += sol_amt
                if (coin.first_trade_slot is not None
                        and e.get("slot") is not None
                        and e["slot"] <= coin.first_trade_slot + 1):
                    coin.bundle_sol += sol_amt
                if coin.creator is not None and e.get("user") == coin.creator:
                    coin.creator_buy_sol += sol_amt
            elif coin.creator is not None and e.get("user") == coin.creator:
                coin.creator_sold = True
            while coin.flow and coin.flow[0][0] < ts - 300:
                coin.flow.popleft()
        elif e["event"] == "CompleteEvent":
            coin.complete = True
        if mint not in seen:
            seen.add(mint)
            touched.append(mint)
    if now is None:
        return []
    if start_ts is None:
        start_ts = now

    # refresh prices for touched + held coins
    held = state.positions
    for mint in touched:
        curve = state.curves.get(mint)
        price = _price(curve)
        if price > 0:
            coin = coins[mint]
            coin.last_price = price
            if price > coin.ath:
                coin.ath = price
            if not coin.hist or now - coin.hist[-1][0] >= 5:
                coin.hist.append((now, price))
            while coin.hist and coin.hist[0][0] < now - 900:
                coin.hist.popleft()
    for mint in held:
        curve = state.curves.get(mint)
        price = _price(curve)
        coin = coins.get(mint)
        if coin is not None and price > 0:
            coin.last_price = price
            if price > coin.ath:
                coin.ath = price
            if price > coin.entry_ath:
                coin.entry_ath = price

    caps = state.hello["caps"]
    capital = int(state.hello["capital"]["lamports"])
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    pending_sells = {p.order["mint"] for p in state.pending.values()
                     if p.order["side"] == "sell"}
    orders = []

    def add_order(order):
        nonlocal free
        if len(orders) >= caps["max_orders_per_batch"]:
            return False
        orders.append(order)
        free -= tx
        if order["side"] == "buy":
            free -= order["quote_lamports"]
        return True

    # --- exits first: free slots and cash before new entries ---
    for mint, holding in list(held.items()):
        if mint in pending_sells:
            continue
        coin = coins.get(mint)
        curve = state.curves.get(mint)
        if coin is None or curve is None or curve.complete:
            continue
        price = coin.last_price
        if price <= 0 or holding.token_amount <= 0:
            continue
        avg_cost_price = holding.cost_lamports / holding.token_amount
        reason = None
        if coin.entry_ath > 0 and price <= coin.entry_ath * (1.0 - TRAIL_STOP):
            reason = "trail"
        elif price <= avg_cost_price * HARD_STOP:
            reason = "hard"
        elif (coin.first_buy_ts is not None
              and now - coin.first_buy_ts > TIME_STOP_SEC
              and price < avg_cost_price * TIME_STOP_MIN_GAIN):
            reason = "time"
        else:
            buy, sell, _u, _t = _flow_stats(coin, now, FLOW_EXIT_WINDOW)
            if (sell > 0.5 and sell > 2.0 * buy and coin.entry_ath > 0
                    and price < coin.entry_ath * 0.94):
                reason = "flow"
        if reason:
            if add_order({"side": "sell", "mint": mint,
                          "token_amount": holding.token_amount,
                          "max_slippage_bps": SLIPPAGE_BPS}):
                coin.first_buy_ts = None
                coin.tp_done = False
                coin.last_exit_ts = now
            continue
        if price >= avg_cost_price * TP_GAIN and not coin.tp_done:
            part = int(holding.token_amount * TP_FRACTION)
            if part > 0 and add_order({"side": "sell", "mint": mint,
                                       "token_amount": part,
                                       "max_slippage_bps": SLIPPAGE_BPS}):
                coin.tp_done = True
                if TP_FRACTION >= 1.0:
                    coin.first_buy_ts = None
                    coin.last_exit_ts = now

    # --- entries and pyramid adds ---
    elapsed_h = max(0.0, (now - start_ts) / 3600.0)
    relaxed = elapsed_h > 1.5 and len(traded_mints) < 20
    slots = caps["max_open_positions"] - state.committed_position_count()
    # sells sent this batch do not free a slot until they fill; stay safe.
    candidates = []
    for mint in touched:
        coin = coins[mint]
        if coin.complete:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if mint in held:
            if ENTRY_PYRAMID and not coin.creator_sold:
                holding = held[mint]
                if (coin.first_buy_ts is not None
                        and now - coin.first_buy_ts <= ENTRY_PYRAMID_SEC
                        and now - coin.last_buy_ts >= ENTRY_PYRAMID_COOLDOWN
                        and holding.cost_lamports < ENTRY_PYRAMID_MAX_COST_SOL * SOL
                        and coin.first_price > 0
                        and coin.last_price <= coin.first_price * ENTRY_PYRAMID_MAX_RISE
                        and coin.last_price >= coin.first_price * 0.95):
                    candidates.append((1e9, mint))
                    continue
            # pyramid only into a proven winner, never into weakness
            if not ADD_ON_WINNER or coin.creator_sold:
                continue
            if now - coin.last_buy_ts < ADD_COOLDOWN_SEC:
                continue
            holding = held[mint]
            if holding.cost_lamports >= MAX_COIN_COST_SOL * SOL:
                continue
            avg = holding.cost_lamports / max(1, holding.token_amount)
            if coin.last_price < avg * ADD_MIN_GAIN:
                continue
            if coin.last_price < 0.95 * coin.entry_ath:
                continue
            candidates.append((1e9, mint))  # adds outrank new entries
            continue
        if slots <= 0:
            continue
        if _entry_ok(coin, curve, now, relaxed):
            buy, _s, _u, _t = _flow_stats(coin, now, FLOW_WINDOW)
            candidates.append((buy, mint))
    candidates.sort(reverse=True)
    for _score, mint in candidates:
        coin = coins[mint]
        cap = state.max_buy_lamports(mint)
        amount = min(int(cap * CAP_SAFETY), int(TARGET_BUY_SOL * SOL),
                     int(MAX_COIN_COST_FRAC * capital))
        if amount < MIN_BUY_LAMPORTS:
            continue
        if free < amount + tx + SOL // 20:  # keep 0.05 SOL fee reserve
            continue
        is_add = mint in held
        if not is_add and slots <= 0:
            continue
        if add_order({"side": "buy", "mint": mint, "quote_lamports": amount,
                      "max_slippage_bps": SLIPPAGE_BPS}):
            coin.last_buy_ts = now
            if not is_add:
                coin.entries += 1
                coin.first_buy_ts = now
                coin.entry_ath = coin.last_price
                coin.first_price = coin.last_price
                coin.tp_done = False
                slots -= 1
            if not coin.bought:
                coin.bought = True
                traded_mints.add(mint)
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
