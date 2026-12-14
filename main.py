"""Second Wave -- deterministic pump.fun paper bot (agent-fun/replay/v2).

The harness conversation is hello, then one batch per slot, answered with
orders that fill two slots later. That latency punishes thin, brand-new
curves: by fill time the price has moved or the crowd has left. So this bot
ignores launches entirely and waits for a second wave on a curve that has
already proven demand -- real SOL reserve in a mature band, creator still
holding, and fresh buy flow that is broad (many distinct buyers), one-sided,
and accelerating into a price near its recent high. An age floor keeps it
off young coins: on the dev window, forward returns decayed far slower for
survivors several thousand slots old than for fresh launches, and chasing
young momentum after a 30%+ run-up was the single biggest loss source.

Sizing is asymmetric: a modest opening buy, then adds only after the price
steps up again, so false starts stay cheap and genuine runners accumulate.
Exits are mechanical and checked before entries: hard stop, take profit,
trailing stop once well up, a flow-flip exit when recent tape turns to net
selling, and a time limit for positions that go nowhere.

Guardrails need round trips of at least 0.01 SOL on at least 20 coins with
drawdown under 50%. Small probe round trips on liquid curves keep the coin
count on pace; exposure, position, and equity caps keep drawdown contained.

Deterministic: no clock, no randomness, no network, stdlib only. Decisions
follow the batch stream and insertion-ordered dicts, so both graded runs
emit identical orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = 1_000_000_000

# --- entry signal: window and ages are in slots (~0.4s each) ---
WINDOW = 180            # tape window examined for the second wave
MIN_NET_SOL = 3.0       # net buy inflow over the window
MIN_BUYS = 7
MIN_BUYERS = 5          # distinct non-creator buyers
MIN_GAIN = 0.15         # price up at least this much across the window
MAX_GAIN = 1.50         # ...but not already vertical (late chase)
ACCEL = 1.5             # newer-half net flow vs older-half
NEAR_HIGH = 0.90        # price within 10% of window high
MAX_BUYER_SHARE = 0.65  # no single wallet dominating buy flow
MAX_SELL_SHARE = 0.30   # sells at most this share of gross flow
MIN_RESERVE_SOL = 18    # proven-demand band for real SOL reserve
MAX_RESERVE_SOL = 85
MIN_AGE_SLOTS = 6_000       # coin age floor; older survivors decay slower
MAX_BUYERS = 10_000     # crowded tapes are late, not strong

# --- sizing and exits (stakes are targets; 1%-of-reserve cap clips) ---
OPEN_STAKE = 350_000_000
ADD_STAKE = 350_000_000
MAX_ADDS = 1
ADD_STEP = 0.04         # add only after +4% above last buy price
ADD_GAP = 10            # min slots between buys on one coin
STOP_LOSS = 0.11
TAKE_PROFIT = 3.0
TRAIL = 0.12
TRAIL_ARM = 0.25
MAX_HOLD = 600          # slots before a flat position is cut
HOLD_IF_UP = 0.05
FLOW_FLIP_SOL = -2.0    # net flow over last 40 slots that forces exit
MAX_MAIN = 4
MAX_EXPOSURE = 4_200_000_000
EQUITY_FLOOR = 8_300_000_000
SLIPPAGE_BPS = 3000

# --- probes for the distinct-coin guardrail ---
PROBE_STAKE = 11_000_000
PROBE_TARGET = 26
PROBE_PACE_SLOTS = 1_800
PROBE_MIN_RESERVE = 3 * SOL
PROBE_HOLD = 3


class Book:
    """Per-mint tape summary kept only while it can still matter."""

    __slots__ = ("tape", "creator", "creator_sold", "tried", "cooldown")

    def __init__(self):
        self.tape = []          # (slot, signed_sol_float, user, is_buy, price)
        self.creator = None
        self.creator_sold = False
        self.tried = False      # main entry already attempted on this mint
        self.cooldown = 0


class Meta:
    __slots__ = ("kind", "entry_slot", "peak", "adds", "last_buy_slot", "last_price")

    def __init__(self, kind, slot, price):
        self.kind = kind
        self.entry_slot = slot
        self.peak = 0
        self.adds = 0
        self.last_buy_slot = slot
        self.last_price = price


books = {}
meta = {}
exiting = set()       # mints with a sell already sent; meta kept until flat
buy_total = {}        # mint -> lamports bought (round-trip tracking)
round_tripped = set()
first_slot = None


def book(mint):
    b = books.get(mint)
    if b is None:
        b = Book()
        books[mint] = b
    return b


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def liquidation(state, mint, tokens):
    """Lamports a full sell would net now: curve quote minus 95+30 bps fees."""
    c = state.curves.get(mint)
    if c is None or tokens <= 0 or c.virtual_token_reserves <= 0:
        return 0
    gross = tokens * c.virtual_quote_reserves // (c.virtual_token_reserves + tokens)
    return gross - gross * 125 // 10_000


def equity(state):
    total = state.free_cash_lamports()
    for mint, h in state.positions.items():
        total += liquidation(state, mint, h.token_amount)
    return total


def exposure(state):
    total = 0
    for mint, h in state.positions.items():
        total += liquidation(state, mint, h.token_amount)
    for p in state.pending.values():
        if p.order["side"] == "buy":
            total += int(p.order["quote_lamports"])
    return total


def ingest(state, batch):
    slot = batch["slot"]
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        b = book(mint)
        if e["event"] == "CreateEvent":
            b.creator = e.get("creator")
            continue
        if e["event"] != "TradeEvent":
            continue
        if b.creator is None:
            b.creator = e.get("creator")
        sol = int(e["sol_amount"]) / SOL
        is_buy = bool(e["is_buy"])
        if not is_buy and e["user"] == b.creator:
            b.creator_sold = True
        vt = int(e["virtual_token_reserves"])
        price = int(e["virtual_quote_reserves"]) / vt if vt > 0 else 0.0
        b.tape.append((slot, sol if is_buy else -sol, e["user"], is_buy, price))
        touched.append(mint)
    # Prune tapes that fell out of the window; drop dead books with no tape.
    cutoff = slot - WINDOW - 5
    for mint in touched:
        b = books[mint]
        while b.tape and b.tape[0][0] < cutoff:
            b.tape.pop(0)
    return touched


def signal(state, mint, slot):
    """True when the mint shows a broad, accelerating second wave."""
    b = books.get(mint)
    c = state.curves.get(mint)
    if b is None or c is None or c.complete or b.creator_sold or b.tried:
        return False
    if slot < b.cooldown:
        return False
    reserve = c.real_quote_reserves / SOL
    if reserve < MIN_RESERVE_SOL or reserve > MAX_RESERVE_SOL:
        return False
    if c.created_slot is not None and slot - c.created_slot < MIN_AGE_SLOTS:
        return False
    tape = [t for t in b.tape if t[0] > slot - WINDOW]
    if len(tape) < MIN_BUYS:
        return False
    net = sum(t[1] for t in tape)
    if net < MIN_NET_SOL:
        return False
    buys = [t for t in tape if t[3]]
    if len(buys) < MIN_BUYS:
        return False
    buyers = {}
    gross_buy = 0.0
    for t in buys:
        if t[2] != b.creator:
            buyers[t[2]] = buyers.get(t[2], 0.0) + t[1]
        gross_buy += t[1]
    if len(buyers) < MIN_BUYERS or len(buyers) > MAX_BUYERS or gross_buy <= 0:
        return False
    if buyers and max(buyers.values()) > MAX_BUYER_SHARE * gross_buy:
        return False
    gross_sell = -sum(t[1] for t in tape if not t[3])
    if gross_sell > MAX_SELL_SHARE * (gross_buy + gross_sell):
        return False
    prices = [t[4] for t in tape if t[4] > 0]
    if len(prices) < 2:
        return False
    gain = prices[-1] / prices[0] - 1.0
    if gain < MIN_GAIN or gain > MAX_GAIN:
        return False
    if prices[-1] < NEAR_HIGH * max(prices):
        return False
    mid = slot - WINDOW // 2
    older = sum(t[1] for t in tape if t[0] <= mid)
    newer = net - older
    if newer < ACCEL * max(older, 0.5):
        return False
    return True


def recent_net(mint, slot, span):
    b = books.get(mint)
    if b is None:
        return 0.0
    return sum(t[1] for t in b.tape if t[0] > slot - span)


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    touched = ingest(state, batch)
    orders = []
    caps = state.hello["caps"]
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    pending_buys = {p.order["mint"] for p in state.pending.values()
                    if p.order["side"] == "buy"}
    # Drop meta only once a mint is flat and nothing is in flight for it;
    # dropping it at sell-send would let the still-held position be
    # re-registered as a fresh main position on the next batch.
    for mint in list(meta):
        if mint not in state.positions and mint not in pending_buys:
            meta.pop(mint, None)
            exiting.discard(mint)

    # --- exits first: never let a new entry crowd out a needed sell ---
    for mint in list(state.positions):
        h = state.positions[mint]
        m = meta.get(mint)
        if m is None:
            m = Meta("main", slot, price_of(state.curves.get(mint)))
            meta[mint] = m
        if mint in pending_mints or mint in exiting:
            continue
        value = liquidation(state, mint, h.token_amount)
        if value > m.peak:
            m.peak = value
        cost = max(h.cost_lamports, 1)
        pnl = value / cost - 1.0
        held = slot - m.entry_slot
        sell = False
        if m.kind == "probe":
            sell = held >= PROBE_HOLD
        elif pnl <= -STOP_LOSS or pnl >= TAKE_PROFIT:
            sell = True
        elif m.peak >= cost * (1 + TRAIL_ARM) and value <= m.peak * (1 - TRAIL):
            sell = True
        elif held >= 60 and pnl < 0.02 and recent_net(mint, slot, 40) < FLOW_FLIP_SOL:
            sell = True
        elif held >= MAX_HOLD and pnl < HOLD_IF_UP:
            sell = True
        if sell and len(orders) < caps["max_orders_per_batch"]:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": h.token_amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            if buy_total.get(mint, 0) >= 10_000_000:
                round_tripped.add(mint)
            exiting.add(mint)
            pending_mints.add(mint)

    # --- adds into strength on held main positions ---
    main_held = sum(1 for mint, m in meta.items()
                    if m.kind == "main" and mint not in exiting)
    for mint in list(state.positions):
        m = meta.get(mint)
        if m is None or m.kind != "main" or mint in pending_mints:
            continue
        if m.adds >= MAX_ADDS or slot - m.last_buy_slot < ADD_GAP:
            continue
        price = price_of(state.curves.get(mint))
        h = state.positions[mint]
        value = liquidation(state, mint, h.token_amount)
        if price <= 0 or m.last_price <= 0:
            continue
        if price < m.last_price * (1 + ADD_STEP) or value < h.cost_lamports * 0.97:
            continue
        amount = min(ADD_STAKE, state.max_buy_lamports(mint))
        if amount < 50_000_000:
            continue
        if exposure(state) + amount > MAX_EXPOSURE:
            continue
        if state.free_cash_lamports() < amount + state.tx_fee_lamports():
            continue
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        buy_total[mint] = buy_total.get(mint, 0) + amount
        m.adds += 1
        m.last_buy_slot = slot
        m.last_price = price
        pending_mints.add(mint)

    # --- new main entries from this batch's touched mints, best flow first ---
    if main_held < MAX_MAIN and equity(state) >= EQUITY_FLOOR:
        candidates = []
        seen = set()
        for mint in touched:
            if mint in seen or mint in state.positions or mint in pending_mints:
                continue
            seen.add(mint)
            if signal(state, mint, slot):
                candidates.append((recent_net(mint, slot, WINDOW), mint))
        candidates.sort(key=lambda x: (-x[0], x[1]))
        for _, mint in candidates:
            if main_held >= MAX_MAIN:
                break
            if state.committed_position_count() + len(orders) >= caps["max_open_positions"]:
                break
            amount = min(OPEN_STAKE, state.max_buy_lamports(mint))
            if amount < 80_000_000:
                continue
            if exposure(state) + amount > MAX_EXPOSURE:
                continue
            if state.free_cash_lamports() < amount + state.tx_fee_lamports():
                continue
            if len(orders) >= caps["max_orders_per_batch"]:
                break
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            buy_total[mint] = buy_total.get(mint, 0) + amount
            books[mint].tried = True
            meta[mint] = Meta("main", slot, price_of(state.curves.get(mint)))
            pending_mints.add(mint)
            main_held += 1

    # --- probe pacing for the 20-coin guardrail ---
    elapsed = slot - first_slot
    due = min(PROBE_TARGET, 6 + elapsed // PROBE_PACE_SLOTS)
    done = len(round_tripped) + sum(1 for m in meta.values() if m.kind == "probe")
    if done < due and state.committed_position_count() + len(orders) < caps["max_open_positions"]:
        for mint in touched:
            if mint in state.positions or mint in pending_mints or mint in round_tripped:
                continue
            c = state.curves.get(mint)
            if c is None or c.complete or c.real_quote_reserves < PROBE_MIN_RESERVE:
                continue
            amount = min(PROBE_STAKE, state.max_buy_lamports(mint))
            if amount < 10_500_000:
                continue
            if state.free_cash_lamports() < amount + state.tx_fee_lamports():
                break
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
            buy_total[mint] = buy_total.get(mint, 0) + amount
            meta[mint] = Meta("probe", slot, price_of(c))
            break

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
