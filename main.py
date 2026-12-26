"""Pump.fun paper-replay bot: selective momentum / launch / dip entries with hard risk caps.

Pure function of the harness batches (agent-fun/replay/v2): no clock, no randomness, no I/O,
no network. Deterministic iteration order everywhere (insertion-ordered dicts, sorted exits).

Idea, in one paragraph: round-trip fees are ~2.5% plus impact, so the bot trades rarely and
only when the tape shows broad, accelerating buy pressure (many distinct buyers, net SOL inflow,
price rising but not vertical, real SOL reserve deep enough that the 1%-of-reserve order cap
allows a meaningful stake). Fresh launches are only sniped when the creator's own buy is
moderate, a handful of other wallets joined, nobody big has sold and the creator has not sold.
A dip sleeve exists but ships disabled: it lost on the dev walk-forward folds. Entries are
front-loaded (the 1%-of-reserve cap still tranches thin curves), later adds only happen while
not underwater, a coin is never re-entered after an exit, and at most two sniper positions may
be open at once because a rugged snipe locks its position slot for the whole window. Exits are
stop-loss, trailing stop, a short time stop (~150 slots: momentum decays fast), big-sell and
creator-sell. A cheap probe sleeve guarantees the 20-coin round-trip guardrail without forcing
bad trades. Portfolio loss-stop halts new entries (probes excepted).
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = 1_000_000_000

PARAMS = dict(
    # momentum sleeve
    mom_enabled=1,
    mom_min_age=250,          # slots since create
    mom_window=40,            # tape window, slots
    mom_min_net=0.8,          # net SOL inflow in window
    mom_min_buys=4,
    mom_min_buyers=4,
    mom_min_up=0.04,          # price vs window start
    mom_max_up=1.2,
    mom_near_high=0.92,       # price >= this * window high
    mom_max_buyer_share=0.65,
    mom_min_rq=8.0,           # real SOL reserve bounds (liquid curves only: exit must fit)
    mom_max_rq=80.0,
    mom_stake=0.60,           # max SOL per position (pyramided)
    # sniper sleeve
    snipe_enabled=1,
    snipe_max_age=8,
    snipe_min_dev=0.05,       # creator buy in create slot, SOL
    snipe_max_dev=3.0,
    snipe_min_buyers=3,       # distinct non-creator buyers so far
    snipe_max_buyers=25,
    snipe_max_sell_ratio=0.25,
    snipe_min_rq=1.2,
    snipe_max_rq=30.0,
    snipe_min_runup=0.0,      # price vs create price - 1
    snipe_max_runup=2.5,
    snipe_stake=0.25,
    max_snipe_open=2,         # a rugged snipe locks its slot for the window; reserve slots for momentum
    # dip sleeve (tested on dev folds: negative median, shipped disabled)
    dip_enabled=0,
    dip_min_age=250,
    dip_dd_min=0.28,          # below recent high
    dip_dd_max=0.55,
    dip_min_rq=5.0,
    dip_stake=0.35,
    # shared sizing / exits
    initial_frac=1.0,         # front-load; the 1%-of-reserve cap still tranches thin curves
    add_frac=0.35,            # each later add (only while not underwater)
    min_buy=0.012,            # SOL; below this tx fee eats the trade
    buy_slip_bps=1600,
    sell_slip_bps=10000,
    stop_loss=0.18,
    trail_arm=0.10,
    trail=0.35,
    take_profit=9.0,          # effectively off; trailing stop + time stop harvest runners
    max_hold=150,             # slots (~1 min): pump.fun momentum decays fast, frees slots
    snipe_max_hold=50,
    cooldown=250,
    max_entries_per_mint=1,   # never chase a coin we already exited
    max_exposure=3.5,         # SOL committed across positions
    loss_stop=1.6,            # SOL equity loss: stop new entries (probes still run)
    # guardrail probes
    probe_target_coins=24,
    probe_sol=0.011,
    probe_min_rq=4.0,
    probe_deadline_h=20.0,    # reach target by this hour of the window
    no_entry_after_h=23.0,
)


class Tape:
    __slots__ = ("created", "creator", "trades", "dev_buy", "buyers", "bought", "sold",
                 "creator_sold", "create_price", "peak_price", "entries", "cool_until",
                 "last_big_sell_slot", "sleeve")

    def __init__(self, created, creator, create_price):
        self.created = created
        self.creator = creator
        self.trades = deque()          # (slot, is_buy, sol, user, price)
        self.dev_buy = 0.0
        self.buyers = set()
        self.bought = 0.0
        self.sold = 0.0
        self.creator_sold = False
        self.create_price = create_price
        self.peak_price = create_price
        self.entries = 0
        self.cool_until = -1
        self.last_big_sell_slot = -10**9
        self.sleeve = None


class Held:
    __slots__ = ("entry_slot", "peak_ratio", "committed", "sleeve", "exiting", "probe")

    def __init__(self, entry_slot, sleeve, probe=False):
        self.entry_slot = entry_slot
        self.peak_ratio = 1.0
        self.committed = 0.0
        self.sleeve = sleeve
        self.exiting = False
        self.probe = probe


class Strategy:
    def __init__(self, params=None):
        self.p = dict(PARAMS)
        if params:
            self.p.update(params)
        self.tapes = {}
        self.held = {}            # mint -> Held (decision-side view)
        self.probes = {}          # mint -> True once sell sent
        self.my_coins = set()     # mints with a filled buy >= 0.01 SOL (guardrail)
        self.pending_buy = {}     # mint -> (sol, sleeve, probe)
        self.first_block_time = None
        self.elapsed_h = 0.0

    # ---------- helpers ----------
    @staticmethod
    def price(curve):
        if curve is None or curve.virtual_token_reserves <= 0:
            return 0.0
        return curve.virtual_quote_reserves / curve.virtual_token_reserves

    @staticmethod
    def sell_value(curve, tokens):
        """Estimated liquidation proceeds in lamports after curve fees (before tx fee)."""
        if curve is None or tokens <= 0 or curve.virtual_token_reserves <= 0:
            return 0
        q = tokens * curve.virtual_quote_reserves // (curve.virtual_token_reserves + tokens)
        q = min(q, curve.real_quote_reserves)
        return q - q * 125 // 10000

    @staticmethod
    def sellable(curve, tokens):
        """Largest token amount whose sell quote fits inside the real SOL reserve."""
        if curve is None or tokens <= 0:
            return tokens
        vq, vt, rq = curve.virtual_quote_reserves, curve.virtual_token_reserves, curve.real_quote_reserves
        if vq <= rq or rq <= 0:
            return tokens if rq > 0 else 0
        cap = rq * vt // (vq - rq)
        return max(0, min(tokens, cap * 98 // 100))

    def equity(self, state):
        eq = state.cash
        for mint, pos in state.positions.items():
            eq += self.sell_value(state.curves.get(mint), pos.token_amount)
        return eq

    # ---------- main ----------
    def on_batch(self, state, batch):
        p = self.p
        slot = batch["slot"]
        orders = []
        caps = state.hello["caps"]
        max_orders = caps["max_orders_per_batch"]

        # fills: learn guardrail coins, clear pending
        for f in batch["fills"]:
            mint = f["mint"]
            if f["status"] == "filled" and f["side"] == "buy":
                if int(f["quote_lamports"]) >= SOL // 100:
                    self.my_coins.add(mint)
                pend = self.pending_buy.pop(mint, None)
                if mint not in self.held:
                    sleeve = pend[1] if pend else "mom"
                    self.held[mint] = Held(slot, sleeve, probe=bool(pend and pend[2]))
                if pend:
                    self.held[mint].committed += pend[0]
            elif f["status"] in ("rejected", "failed") and f["side"] == "buy":
                self.pending_buy.pop(mint, None)
            elif f["status"] in ("rejected", "failed") and f["side"] == "sell":
                # retry the exit next batch (partial sizing below handles thin reserves)
                if mint in self.held:
                    self.held[mint].exiting = False
                if mint in self.probes:
                    self.probes[mint] = False
            if f["status"] == "filled" and f["side"] == "sell":
                pos = state.positions.get(mint)
                if pos is None:
                    self.held.pop(mint, None)
                    self.probes.pop(mint, None)
                    tape = self.tapes.get(mint)
                    if tape is not None:
                        tape.cool_until = slot + p["cooldown"]
                        tape.sleeve = None

        # ingest events into tapes
        touched = []
        for e in batch["events"]:
            mint = e["mint"]
            bt = e.get("block_time")
            if bt:
                if self.first_block_time is None:
                    self.first_block_time = bt
                self.elapsed_h = max(self.elapsed_h, (bt - self.first_block_time) / 3600.0)
            curve = state.curves.get(mint)
            price = self.price(curve)
            if e["event"] == "CreateEvent":
                self.tapes[mint] = Tape(slot, e.get("creator"), price)
                continue
            tape = self.tapes.get(mint)
            if tape is None:
                tape = Tape(None, e.get("creator"), price)
                self.tapes[mint] = tape
            if e["event"] == "TradeEvent":
                sol = int(e.get("quote_amount") or e.get("sol_amount") or 0) / SOL
                is_buy = bool(e["is_buy"])
                user = e.get("user")
                tape.trades.append((slot, is_buy, sol, user, price))
                while tape.trades and tape.trades[0][0] < slot - 3000:
                    tape.trades.popleft()
                if price > tape.peak_price:
                    tape.peak_price = price
                if is_buy:
                    tape.bought += sol
                    if user and user != tape.creator:
                        tape.buyers.add(user)
                    if user == tape.creator and tape.created is not None and slot <= tape.created + 1:
                        tape.dev_buy += sol
                else:
                    tape.sold += sol
                    if user == tape.creator:
                        tape.creator_sold = True
                    rq = (curve.real_quote_reserves / SOL) if curve else 0.0
                    if sol >= 0.5 and sol >= 0.08 * max(rq + sol, 1e-9):
                        tape.last_big_sell_slot = slot
                touched.append(mint)

        # drop stale held entries (harness force-close on completion / flatten)
        for mint in list(self.held.keys()):
            if mint not in state.positions and mint not in self.pending_buy:
                self.held.pop(mint, None)
                self.probes.pop(mint, None)
                tape = self.tapes.get(mint)
                if tape is not None and tape.cool_until < slot:
                    tape.cool_until = slot + p["cooldown"]
        free = state.free_cash_lamports()
        tx = state.tx_fee_lamports()
        slots_open = caps["max_open_positions"] - state.committed_position_count()
        for mint, pos in state.positions.items():
            if mint in self.held and mint not in self.pending_buy:
                self.held[mint].committed = pos.cost_lamports / SOL
        exposure = sum(pos.cost_lamports for pos in state.positions.values()) / SOL
        exposure += sum(v[0] for v in self.pending_buy.values())
        loss_stopped = self.equity(state) < int(state.hello["capital"]["lamports"]) - int(p["loss_stop"] * SOL)
        late = self.elapsed_h >= p["no_entry_after_h"]

        # ----- exits first (sorted for determinism) -----
        for mint in sorted(list(state.positions.keys())):
            pos = state.positions[mint]
            held = self.held.get(mint)
            if held is None:
                held = Held(slot, "mom")
                self.held[mint] = held
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if held.probe or mint in self.probes:
                if not self.probes.get(mint):
                    amt = self.sellable(curve, pos.token_amount)
                    if amt > 0:
                        orders.append({"side": "sell", "mint": mint, "token_amount": amt,
                                       "max_slippage_bps": int(p["sell_slip_bps"])})
                    self.probes[mint] = True
                    held.exiting = True
                continue
            if held.exiting:
                continue
            value = self.sell_value(curve, pos.token_amount)
            ratio = value / pos.cost_lamports if pos.cost_lamports > 0 else 0.0
            held.peak_ratio = max(held.peak_ratio, ratio)
            tape = self.tapes.get(mint)
            max_hold = p["snipe_max_hold"] if held.sleeve == "snipe" else p["max_hold"]
            reason = (
                ratio <= 1.0 - p["stop_loss"]
                or ratio >= 1.0 + p["take_profit"]
                or (held.peak_ratio >= 1.0 + p["trail_arm"] and ratio <= held.peak_ratio * (1.0 - p["trail"]))
                or slot - held.entry_slot >= max_hold
                or (tape is not None and tape.creator_sold and held.sleeve == "snipe")
                or (tape is not None and slot - tape.last_big_sell_slot <= 2 and ratio < 1.0)
            )
            if reason and len(orders) < max_orders:
                amt = self.sellable(curve, pos.token_amount)
                if amt > 0:
                    orders.append({"side": "sell", "mint": mint, "token_amount": amt,
                                   "max_slippage_bps": int(p["sell_slip_bps"])})
                    held.exiting = True

        # ----- pyramid adds into strength -----
        if not late and not loss_stopped:
            for mint in sorted(list(state.positions.keys())):
                if len(orders) >= max_orders:
                    break
                held = self.held.get(mint)
                if held is None or held.exiting or held.probe:
                    continue
                stake = self._stake(held.sleeve)
                if held.committed >= stake * 0.999 or exposure >= p["max_exposure"]:
                    continue
                curve = state.curves.get(mint)
                pos = state.positions[mint]
                if curve is None or curve.complete or pos.cost_lamports <= 0:
                    continue
                ratio = self.sell_value(curve, pos.token_amount) / pos.cost_lamports
                if ratio < 0.99:      # only add when not underwater
                    continue
                amt = self._buy_amount(state, mint, min(stake - held.committed, stake * p["add_frac"]))
                if amt is None or free < amt + tx:
                    continue
                orders.append({"side": "buy", "mint": mint, "quote_lamports": amt,
                               "max_slippage_bps": int(p["buy_slip_bps"])})
                self.pending_buy[mint] = (amt / SOL, held.sleeve, False)
                free -= amt + tx
                exposure += amt / SOL

        # ----- new entries -----
        if not late and not loss_stopped and slots_open > 0:
            seen = set()
            for mint in touched:
                if len(orders) >= max_orders or slots_open <= 0:
                    break
                if mint in seen or mint in state.positions or mint in self.pending_buy:
                    continue
                seen.add(mint)
                sleeve = self._signal(state, mint, slot)
                if sleeve is None:
                    continue
                if sleeve == "snipe":
                    open_snipe = sum(1 for m, h in self.held.items()
                                     if h.sleeve == "snipe" and m in state.positions)
                    open_snipe += sum(1 for v in self.pending_buy.values() if v[1] == "snipe")
                    if open_snipe >= p["max_snipe_open"]:
                        continue
                stake = self._stake(sleeve)
                if exposure + stake * p["initial_frac"] > p["max_exposure"]:
                    continue
                amt = self._buy_amount(state, mint, stake * p["initial_frac"])
                if amt is None or free < amt + tx:
                    continue
                orders.append({"side": "buy", "mint": mint, "quote_lamports": amt,
                               "max_slippage_bps": int(p["buy_slip_bps"])})
                self.pending_buy[mint] = (amt / SOL, sleeve, False)
                tape = self.tapes[mint]
                tape.entries += 1
                tape.sleeve = sleeve
                free -= amt + tx
                exposure += amt / SOL
                slots_open -= 1

        # ----- guardrail probes: pace to target coins -----
        if len(orders) < max_orders and slots_open > 0 and not late:
            need = p["probe_target_coins"] - len(self.my_coins) - len(self.pending_buy)
            pace_need = 0
            if need > 0:
                frac = min(1.0, self.elapsed_h / max(p["probe_deadline_h"], 0.1))
                pace_need = int(p["probe_target_coins"] * frac) - len(self.my_coins)
                if self.elapsed_h >= p["probe_deadline_h"]:
                    pace_need = need
            if pace_need > 0:
                for mint in touched:
                    if len(orders) >= max_orders or slots_open <= 0 or pace_need <= 0:
                        break
                    if mint in state.positions or mint in self.pending_buy or mint in self.my_coins:
                        continue
                    curve = state.curves.get(mint)
                    if curve is None or curve.complete:
                        continue
                    if curve.real_quote_reserves < p["probe_min_rq"] * SOL:
                        continue
                    amt = self._buy_amount(state, mint, p["probe_sol"], floor=p["probe_sol"])
                    if amt is None or free < amt + tx:
                        continue
                    orders.append({"side": "buy", "mint": mint, "quote_lamports": amt,
                                   "max_slippage_bps": int(p["buy_slip_bps"])})
                    self.pending_buy[mint] = (amt / SOL, "probe", True)
                    self.probes[mint] = False
                    free -= amt + tx
                    slots_open -= 1
                    pace_need -= 1
        return orders[:max_orders]

    def _stake(self, sleeve):
        return {"mom": self.p["mom_stake"], "snipe": self.p["snipe_stake"],
                "dip": self.p["dip_stake"]}.get(sleeve, self.p["mom_stake"])

    def _buy_amount(self, state, mint, want_sol, floor=None):
        cap = state.max_buy_lamports(mint)
        amt = min(int(want_sol * SOL), cap)
        lo = int((floor if floor is not None else self.p["min_buy"]) * SOL)
        if amt < lo or amt <= 0:
            return None
        return amt

    def _signal(self, state, mint, slot):
        p = self.p
        tape = self.tapes.get(mint)
        curve = state.curves.get(mint)
        if tape is None or curve is None or curve.complete:
            return None
        if tape.entries >= p["max_entries_per_mint"] or slot < tape.cool_until:
            return None
        price = self.price(curve)
        if price <= 0:
            return None
        rq = curve.real_quote_reserves / SOL
        age = slot - tape.created if tape.created is not None else None

        # sniper: fresh launch, sane creator, broad early interest, no dump yet
        if p["snipe_enabled"] and age is not None and age <= p["snipe_max_age"]:
            if (p["snipe_min_rq"] <= rq <= p["snipe_max_rq"]
                    and p["snipe_min_dev"] <= tape.dev_buy <= p["snipe_max_dev"]
                    and p["snipe_min_buyers"] <= len(tape.buyers) <= p["snipe_max_buyers"]
                    and not tape.creator_sold
                    and tape.bought > 0 and tape.sold <= p["snipe_max_sell_ratio"] * tape.bought
                    and tape.create_price > 0
                    and p["snipe_min_runup"] <= price / tape.create_price - 1.0 <= p["snipe_max_runup"]):
                return "snipe"
            return None

        if age is None or age < min(p["mom_min_age"], p["dip_min_age"]):
            return None

        # momentum: accelerating broad inflow near window high
        if p["mom_enabled"] and age >= p["mom_min_age"] and p["mom_min_rq"] <= rq <= p["mom_max_rq"]:
            w = [t for t in tape.trades if t[0] >= slot - p["mom_window"]]
            if len(w) >= p["mom_min_buys"]:
                net = sum(t[2] if t[1] else -t[2] for t in w)
                buys = [t for t in w if t[1]]
                buyers = {}
                for t in buys:
                    buyers[t[3]] = buyers.get(t[3], 0.0) + t[2]
                buy_sol = sum(buyers.values())
                start_price = w[0][4]
                high = max(t[4] for t in w)
                if (net >= p["mom_min_net"] and len(buys) >= p["mom_min_buys"]
                        and len(buyers) >= p["mom_min_buyers"] and buy_sol > 0
                        and max(buyers.values()) <= p["mom_max_buyer_share"] * buy_sol
                        and start_price > 0
                        and p["mom_min_up"] <= price / start_price - 1.0 <= p["mom_max_up"]
                        and high > 0 and price >= p["mom_near_high"] * high
                        and slot - tape.last_big_sell_slot > 10):
                    return "mom"

        # dip: sharp fall from high, buyers stepping in on last trades
        if p["dip_enabled"] and age >= p["dip_min_age"] and rq >= p["dip_min_rq"]:
            if tape.peak_price > 0:
                dd = 1.0 - price / tape.peak_price
                last = list(tape.trades)[-6:]
                if (p["dip_dd_min"] <= dd <= p["dip_dd_max"] and len(last) >= 4
                        and sum(1 for t in last if t[1]) >= 3 and last[-1][1]
                        and sum(t[2] if t[1] else -t[2] for t in last) >= 0
                        and slot - tape.last_big_sell_slot > 5):
                    return "dip"
        return None


_strategy = Strategy()


def on_batch(state, batch):
    return _strategy.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
