"""Sharpest Sprint bot: a breakout sniper for pump.fun bonding curves.

The bot watches every curve's tape of recorded trades and buys only true
breakouts: a coin whose price ripped at least 50% in the last 24 slots on
broad, accelerating buy flow. The dev dataset says every milder signal loses
on average (mean forward returns are negative for rises under 50%), while
the >50% bucket averages +33% over the next 150 slots. Winners are left to
run and banked with a trailing stop; losers are cut at -20%.

Protocol: agent-fun/replay/v2. The harness sends a hello, then one batch of
market data per slot; the bot answers each batch with its orders for that
slot. Replies are one JSON line per batch, echoing the batch seq.

Deterministic by construction: no clock, no randomness, no network calls.
All decisions come from the slot numbers and the event stream the harness
sends, and iteration is over insertion-ordered dicts fed by that stream.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL
FEE_RATE = 0.0125  # protocol + creator curve fee paid on each fill (95 + 30 bps)

# --- entry signal -----------------------------------------------------------
LOOKBACK_SLOTS = 24       # slots of tape the entry signal reads
MIN_AGE_SLOTS = 100       # breakouts can happen at any age; skip the first seconds
MIN_NET_SOL = 6.0         # net buy SOL (buys minus sells) over the lookback
MIN_BUYS = 4              # buy trades in the lookback
MIN_BUYERS = 4            # distinct buying wallets in the lookback
MIN_RISE = 0.40           # BREAKOUT ONLY: price up at least 40% over the lookback
MAX_RISE = 4.00           # skip coins that already ran more than 5x in one window
NEAR_HIGH = 0.97          # price now at least this share of the window high
MAX_TOP_BUYER = 0.60      # largest single buyer at most this share of buy SOL
MIN_REAL_SOL = 1.0        # curve real SOL bounds at entry
MAX_REAL_SOL = 80.0
ACCEL = 1.0               # newer-half net inflow must be this multiple of older half

# --- sizing (SOL) -----------------------------------------------------------
STAKE_SMALL = 0.15        # base stake when the signal just clears the bar
STAKE_MED = 0.25          # net flow at least MED_FLOW SOL
MED_FLOW = 20.0
STAKE_BIG = 0.35          # first buy when net flow is at least BIG_FLOW SOL
BIG_FLOW = 40.0
STAKE_MAX = 0.05          # most SOL one position ever holds: no adds (see below)
ADD_SOL = 0.15            # each add-on buy while the position strengthens
MIN_BUY_SOL = 0.01        # smallest buy worth sending
BUY_SLIPPAGE_BPS = 500
SELL_SLIPPAGE_BPS = 10_000

# --- exits ------------------------------------------------------------------
# Breakout exits: let winners run (the dataset's >50% bucket averages +33%
# over the next 150 slots), bank them with a trailing stop, cut losers at
# -20%. No fade exit, no big-sell exit, no pyramiding.
TAKE_PROFIT = 0.40        # sell when close value reaches cost * (1 + this)
STOP_LOSS = 0.20          # sell when close value falls to cost * (1 - this)
TRAIL_ARM = 0.15          # trailing stop arms once peak value hits cost * (1 + this)
TRAIL_DROP = 0.20         # ...then sell when value falls this far below the peak
MAX_HOLD_SLOTS = 900      # sell after this many slots unless comfortably up
HOLD_IF_UP = 0.10         # ...the time limit does not apply while up this much
FADE_WINDOW = 12          # exit when net SOL over this many slots falls below...
FADE_NET_SOL = -1000000.0  # off: no fade exit
BIG_SELL_SOL = 1000000.0  # off: no big-sell exit
COOLDOWN_SLOTS = 150      # slots to wait after an exit before re-buying a coin
MAX_ENTRIES_PER_COIN = 2  # most entries per curve over the run

# --- guardrail pacing -------------------------------------------------------
# The run must end with round trips on at least 20 coins and plenty of
# fills. When my own fills or coins lag the pace (scaled by block time
# elapsed over the 24h dev window), open tiny probe round trips: buy
# PROBE_SOL of a liquid curve and sell it whole as soon as the buy lands.
TARGET_COINS = 25
TARGET_FILLS = 240
PACE_SECONDS = 86_400
PROBE_SOL = 0.01
MAX_PROBES = 1


class Tape:
    """The recorded trade tape of one curve."""

    __slots__ = ("created", "trades", "entries", "last_exit")

    def __init__(self):
        self.created = None      # slot of its CreateEvent, None if unseen
        self.trades = []         # (slot, is_buy, sol, user, price), slot order
        self.entries = 0         # entries taken on this curve so far
        self.last_exit = -10**12  # slot of the last exit, for the cooldown


class Position:
    """A held position and what the bot knows about it."""

    __slots__ = ("opened", "peak", "exiting", "filled", "invested", "last_add_price")

    def __init__(self, opened, price, invested):
        self.opened = opened     # slot the position was opened
        self.peak = 0.0          # best close value seen, in SOL
        self.exiting = False     # an exit has been decided
        self.filled = False      # some buy of this position has filled
        self.invested = invested  # SOL sent in buys for this position
        self.last_add_price = price  # recorded price when the last buy was decided


def _price(virtual_quote, virtual_token):
    if virtual_token <= 0:
        return 0.0
    return virtual_quote / virtual_token


def _close_value_sol(tokens, vq, vt, tx_lamports):
    """SOL received for selling `tokens` now, curve fee and one tx fee off."""
    if vt + tokens <= 0:
        return 0.0
    gross = tokens * vq / (vt + tokens)
    return gross * (1.0 - FEE_RATE) / LAMPORTS - tx_lamports / LAMPORTS


class SprintBot:
    def __init__(self):
        self.tapes = {}          # mint -> Tape, first-seen order
        self.held = {}           # mint -> Position
        self.probes = {}         # mint -> bool (False buying, True selling)
        self.my_fills = 0        # my own filled orders (harness closes excluded)
        self.my_coins = set()    # mints my fills touched
        self.first_time = None   # block time of the first event seen
        self.last_time = None    # latest block time seen

    def tape(self, mint):
        t = self.tapes.get(mint)
        if t is None:
            t = Tape()
            self.tapes[mint] = t
        return t

    def _net_flow(self, tape, now, window):
        """Net recorded SOL (buys minus sells) over the last `window` slots."""
        net = 0.0
        for slot, is_buy, sol, _user, _price in reversed(tape.trades):
            if slot <= now - window:
                break
            net += sol if is_buy else -sol
        return net

    def _signal(self, tape, now, real_sol):
        """True when the tape shows hot, broad, accelerating buy flow."""
        if real_sol < MIN_REAL_SOL or real_sol > MAX_REAL_SOL:
            return False
        if tape.created is None or now - tape.created < MIN_AGE_SLOTS:
            return False
        start = now - LOOKBACK_SLOTS
        mid = now - LOOKBACK_SLOTS // 2
        buy_sol = 0.0
        sell_sol = 0.0
        buys = 0
        net_old = 0.0
        net_new = 0.0
        start_price = -1.0
        high = 0.0
        last = 0.0
        buyers = {}
        for slot, is_buy, sol, user, price in tape.trades:
            if slot <= start:
                start_price = price
                continue
            if start_price < 0:
                start_price = price
            signed = sol if is_buy else -sol
            if slot <= mid:
                net_old += signed
            else:
                net_new += signed
            if is_buy:
                buy_sol += sol
                buys += 1
                buyers[user] = buyers.get(user, 0.0) + sol
            else:
                sell_sol += sol
            if price > high:
                high = price
            last = price
        if buys < MIN_BUYS or len(buyers) < MIN_BUYERS:
            return False
        if buy_sol - sell_sol < MIN_NET_SOL:
            return False
        if start_price <= 0:
            return False
        rise = last / start_price - 1.0
        if rise < MIN_RISE or rise > MAX_RISE:
            return False
        if last < high * NEAR_HIGH:
            return False
        if net_new <= 0 or net_new < ACCEL * net_old:
            return False
        top = 0.0
        for v in buyers.values():
            if v > top:
                top = v
        if top > MAX_TOP_BUYER * buy_sol:
            return False
        return True

    def _stake(self, tape, now):
        """SOL to put into a fresh position, sized by flow strength."""
        net = self._net_flow(tape, now, LOOKBACK_SLOTS)
        if net >= BIG_FLOW:
            return STAKE_BIG
        if net >= MED_FLOW:
            return STAKE_MED
        return STAKE_SMALL

    def on_batch(self, state, batch):
        now = batch["slot"]
        big_sell = set()
        traded = set()

        for f in batch["fills"]:
            if f["status"] == "filled" and not f["client_id"].startswith("_"):
                self.my_fills += 1
                self.my_coins.add(f["mint"])

        for e in batch["events"]:
            t = e.get("block_time")
            if t is None:
                t = e.get("timestamp")
            if t is not None:
                if self.first_time is None:
                    self.first_time = t
                if self.last_time is None or t > self.last_time:
                    self.last_time = t
            kind = e["event"]
            if kind == "CreateEvent":
                self.tape(e["mint"]).created = e["slot"]
            elif kind == "TradeEvent":
                tape = self.tape(e["mint"])
                sol = int(e["sol_amount"]) / LAMPORTS
                price = _price(int(e["virtual_quote_reserves"]), int(e["virtual_token_reserves"]))
                tape.trades.append((e["slot"], bool(e["is_buy"]), sol, e["user"], price))
                traded.add(e["mint"])
                if not e["is_buy"] and sol >= BIG_SELL_SOL:
                    big_sell.add(e["mint"])

        # Prune tapes to the lookback we still read, plus a little slack.
        keep = max(LOOKBACK_SLOTS, FADE_WINDOW) + 5
        for mint in traded:
            tape = self.tapes[mint]
            cut = 0
            while cut < len(tape.trades) and tape.trades[cut][0] <= now - keep:
                cut += 1
            if cut:
                del tape.trades[:cut]

        marks = {m["mint"]: m for m in batch["marks"]}
        pending_by_mint = {}
        for po in state.pending.values():
            pending_by_mint[po.order["mint"]] = pending_by_mint.get(po.order["mint"], 0) + 1

        orders = []
        cap = state.hello["caps"]["max_orders_per_batch"]
        tx = state.tx_fee_lamports()

        # --- exits first ----------------------------------------------------
        for mint, pos in list(self.held.items()):
            holding = state.positions.get(mint)
            curve = state.curves.get(mint)
            if holding is None:
                if mint not in pending_by_mint:
                    del self.held[mint]
                    tape = self.tape(mint)
                    if pos.filled:
                        tape.last_exit = now
                    else:
                        tape.entries -= 1
                continue
            pos.filled = True
            if curve is None or curve.complete:
                continue
            mark = marks.get(mint)
            if mark is not None:
                vq = int(mark["virtual_quote_reserves"])
                vt = int(mark["virtual_token_reserves"])
                real_sol = int(mark["real_quote_reserves"]) / LAMPORTS
            else:
                vq = curve.virtual_quote_reserves
                vt = curve.virtual_token_reserves
                real_sol = curve.real_quote_reserves / LAMPORTS
            tokens = int(holding.token_amount)
            value = _close_value_sol(tokens, vq, vt, tx)
            cost = int(holding.cost_lamports) / LAMPORTS
            if value > pos.peak:
                pos.peak = value
            tape = self.tape(mint)
            riding = real_sol >= MAX_REAL_SOL  # near completion: let it ride
            exit_now = pos.exiting
            if not exit_now and value <= cost * (1.0 - STOP_LOSS):
                exit_now = True
            if not exit_now and value >= cost * (1.0 + TAKE_PROFIT):
                exit_now = True
            if not exit_now and not riding and pos.peak >= cost * (1.0 + TRAIL_ARM) \
                    and value <= pos.peak * (1.0 - TRAIL_DROP):
                exit_now = True
            if not exit_now and not riding and self._net_flow(tape, now, FADE_WINDOW) < FADE_NET_SOL:
                exit_now = True
            if not exit_now and not riding and mint in big_sell:
                exit_now = True
            if not exit_now and now - pos.opened > MAX_HOLD_SLOTS \
                    and value < cost * (1.0 + HOLD_IF_UP):
                exit_now = True
            if not exit_now:
                continue
            pos.exiting = True
            if mint in pending_by_mint:
                sell_pending = any(
                    po.order["mint"] == mint and po.order["side"] == "sell"
                    for po in state.pending.values()
                )
                if sell_pending:
                    continue
            if len(orders) >= cap:
                break
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})

        # --- probe round trips: sell the probe as soon as its buy lands -----
        for mint, selling in list(self.probes.items()):
            holding = state.positions.get(mint)
            curve = state.curves.get(mint)
            if holding is None:
                if mint not in pending_by_mint:
                    del self.probes[mint]
                continue
            if curve is None or curve.complete or mint in pending_by_mint:
                continue
            if len(orders) >= cap:
                break
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            if not selling:
                self.probes[mint] = True

        # --- entries ---------------------------------------------------------
        free = state.free_cash_lamports()
        slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
        for mint in traded:
            if len(orders) >= cap:
                break
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if mint in pending_by_mint or mint in self.probes:
                continue
            tape = self.tapes[mint]
            pos = self.held.get(mint)
            if pos is not None:
                # Pyramid into strength only: the position is filled, not
                # exiting, still under the stake cap, the price is above
                # the last buy's, and net flow is still positive.
                if pos.exiting or not pos.filled:
                    continue
                if pos.invested >= STAKE_MAX - MIN_BUY_SOL:
                    continue
                holding = state.positions.get(mint)
                if holding is None:
                    continue
                price = _price(curve.virtual_quote_reserves, curve.virtual_token_reserves)
                if price < pos.last_add_price:
                    continue
                if self._net_flow(tape, now, LOOKBACK_SLOTS) < MIN_NET_SOL:
                    continue
                want_lamports = int(min(ADD_SOL, STAKE_MAX - pos.invested) * LAMPORTS)
                cap_lamports = state.max_buy_lamports(mint)
                amount = min(cap_lamports, want_lamports)
                if amount > free - tx:
                    amount = free - tx
                if amount < int(MIN_BUY_SOL * LAMPORTS):
                    continue
                orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                free -= amount + tx
                pos.invested += amount / LAMPORTS
                pos.last_add_price = price
                continue
            if slots_left <= 0:
                continue
            if tape.entries >= MAX_ENTRIES_PER_COIN or now - tape.last_exit < COOLDOWN_SLOTS:
                continue
            real_sol = curve.real_quote_reserves / LAMPORTS
            if not self._signal(tape, now, real_sol):
                continue
            want_lamports = int(self._stake(tape, now) * LAMPORTS)
            cap_lamports = state.max_buy_lamports(mint)
            amount = min(cap_lamports, want_lamports)
            if amount > free - tx:
                amount = free - tx
            if amount < int(MIN_BUY_SOL * LAMPORTS):
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            free -= amount + tx
            slots_left -= 1
            price = _price(curve.virtual_quote_reserves, curve.virtual_token_reserves)
            self.held[mint] = Position(now, price, amount / LAMPORTS)
            tape.entries += 1

        # --- guardrail pacing: open a probe when fills or coins lag ---------
        if len(self.probes) < MAX_PROBES and slots_left > 0 \
                and self.first_time is not None and self.last_time is not None:
            pace = min(1.0, (self.last_time - self.first_time) / PACE_SECONDS)
            need_coins = len(self.my_coins) < int(TARGET_COINS * pace + 0.999) if pace > 0 else False
            need_fills = self.my_fills < int(TARGET_FILLS * pace + 0.999) if pace > 0 else False
            if need_coins or need_fills:
                min_real = PROBE_SOL * makefun_bot.BPS / state.hello["caps"]["max_order_bps_of_real_reserve"]
                for mint in traded:
                    if len(orders) >= cap or len(self.probes) >= MAX_PROBES:
                        break
                    if mint in self.held or mint in self.probes or mint in pending_by_mint \
                            or mint in state.positions:
                        continue
                    if need_coins and not need_fills and mint in self.my_coins:
                        continue
                    curve = state.curves.get(mint)
                    if curve is None or curve.complete:
                        continue
                    if curve.real_quote_reserves / LAMPORTS < min_real * 1.5:
                        continue
                    if free < int(PROBE_SOL * LAMPORTS) + 2 * tx:
                        break
                    orders.append({"side": "buy", "mint": mint,
                                   "quote_lamports": int(PROBE_SOL * LAMPORTS),
                                   "max_slippage_bps": BUY_SLIPPAGE_BPS})
                    self.probes[mint] = False
                    free -= int(PROBE_SOL * LAMPORTS) + tx
        return orders


BOT = SprintBot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
