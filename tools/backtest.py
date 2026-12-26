"""Offline replay simulator + walk-forward evaluation for main.py (dev kit dataset only).

Replicates the kit sim model: latency 2 slots, protocol+creator fees from the landing
trade (fallback 95+30 bps), tx fee 0.000105 SOL/order, 2% failed txs (seeded),
1%-of-real-reserve buy cap per batch, own-order reserve offset, slippage vs decision
reserves, force-close on curve completion and flatten at window end.

Usage:
  python3 tools/backtest.py <kit_dir>                 # full dev + 4x6h walk-forward folds
  python3 tools/backtest.py <kit_dir> '{"mom_stake":0.3}'   # param overrides
  python3 tools/backtest.py <kit_dir> --grid          # small robustness grid (fold-median)
"""
import gzip
import hashlib
import json
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "vendor"))
import main as botmod  # noqa: E402
import makefun_bot  # noqa: E402

SOL = 1_000_000_000
TX_FEE = 105_000
BPS = 10_000


def load_events(kit):
    man = json.load(open(os.path.join(kit, "dataset", "manifest.json")))
    events = []
    for f in man["files"]:
        with gzip.open(os.path.join(kit, "dataset", f["path"]), "rt") as fh:
            for line in fh:
                if line.strip():
                    events.append(json.loads(line))
    return events, man


def hello():
    return {
        "type": "hello", "protocol": "agent-fun/replay/v2", "seed": "1",
        "capital": {"lamports": str(10 * SOL)},
        "caps": {"max_open_positions": 5, "max_order_bps_of_real_reserve": 100,
                 "max_orders_per_batch": 16, "shorts": False, "leverage": False},
        "latency_slots": 2,
        "fees": {"protocol_bps_fallback": 95, "creator_bps_fallback": 30,
                 "base_fee_lamports": "5000", "priority_fee_lamports": "100000",
                 "failed_tx_bps": 200},
    }


def ceil_div(a, b):
    return -(-a // b)


def fee_of(amount, bps):
    return ceil_div(amount * bps, BPS)


def quote_buy(spend, vq, vt, rt, pb, cb):
    net0 = spend * BPS // (BPS + pb + cb)
    fee, cfee = fee_of(net0, pb), fee_of(net0, cb)
    over = max(0, net0 + fee + cfee - spend)
    q0 = net0 - over
    t = 0 if q0 <= 1 else (q0 - 1) * vt // (vq + q0 - 1)
    if t > rt:
        if rt == 0:
            return 0, 0, 0
        q = rt * vq // (vt - rt) + 1
        return q, rt, q + fee_of(q, pb) + fee_of(q, cb)
    return q0, t, q0 + fee + cfee


def quote_sell(tokens, vq, vt, pb, cb):
    q = tokens * vq // (vt + tokens)
    return q, q - fee_of(q, pb) - fee_of(q, cb)


class Mint:
    __slots__ = ("vq", "vt", "rq", "rt", "slot", "last", "last_slot", "complete", "off_q", "off_t")

    def __init__(self, e, slot):
        self.vq = int(e["virtual_quote_reserves"]); self.vt = int(e["virtual_token_reserves"])
        self.rq = 0; self.rt = int(e["real_token_reserves"])
        self.slot = slot; self.last = None; self.last_slot = -1
        self.complete = False; self.off_q = 0; self.off_t = 0

    def reserves(self):
        # offset reserves with scaling, as in kit sim
        num = den = 1
        if self.off_t > self.rt:
            num, den = self.rt, self.off_t
        if self.off_q < 0 and self.rq * den < num * (-self.off_q):
            num, den = self.rq, -self.off_q
        def scale(x):
            if num == den:
                return x
            return x * num // den if x >= 0 else -((-x) * num // den)
        q, t = scale(self.off_q), scale(self.off_t)
        return self.vq + q, self.vt - t, self.rq + q, self.rt - t


def simulate(events, params=None, fee_mult=1, seed=7):
    """events: list of dicts (already the universe). Returns metrics dict."""
    batches = []
    for e in events:
        if batches and batches[-1][0] == e["slot"]:
            batches[-1][1].append(e)
        else:
            batches.append((e["slot"], [e]))
    end_slot = batches[-1][0] if batches else 0
    h = hello()
    state = makefun_bot.BotState(h)
    strat = botmod.Strategy(params)
    mints = {}
    positions = {}          # mint -> [tokens, cost]
    cash = 10 * SOL
    pending = []            # dicts
    undelivered = []
    rng = random.Random(seed)
    fills = rejected = failed = 0
    reject_reasons = {}
    fees_paid = 0
    turnover = 0
    per_mint = {}
    trips = []
    open_trip = {}          # mint -> [pnl, open_slot, buy_sol]
    guardrail_coins = set()
    peak = cash
    max_dd = 0.0
    close_n = 0
    spent = {"seq": -1, "by": {}}

    def flow(mint, d):
        per_mint[mint] = per_mint.get(mint, 0) + d
        if mint in open_trip:
            open_trip[mint][0] += d

    def close_trip(mint, slot):
        o = open_trip.pop(mint, None)
        if o:
            trips.append({"mint": mint, "open": o[1], "close": slot, "pnl": o[0], "buy": o[2]})
            if o[2] >= SOL // 100:
                guardrail_coins.add(mint)

    def fees_for(landing):
        if landing is not None and int(landing.get("fee_basis_points", 0)) > 0:
            return int(landing["fee_basis_points"]) * fee_mult, int(landing["creator_fee_basis_points"]) * fee_mult
        return 95 * fee_mult, 30 * fee_mult

    def push_fill(p, status, reason, quote, tokens):
        nonlocal fills, rejected, failed
        if status == "rejected":
            rejected += 1
            reject_reasons[reason] = reject_reasons.get(reason, 0) + 1
        if status == "failed":
            failed += 1
        if status == "filled":
            fills += 1
        undelivered.append({
            "client_id": p["order"]["client_id"], "mint": p["order"]["mint"],
            "side": p["order"]["side"], "status": status, "reason": reason,
            "decided_slot": p["decided"], "slot": p["fill_slot"],
            "quote_lamports": str(quote), "token_amount": str(tokens),
            "fee_lamports": "0", "tx_fee_lamports": "0" if status == "rejected" else str(TX_FEE * fee_mult),
            "fee_fallback": False,
        })

    def resolve(p):
        nonlocal cash, fees_paid, turnover
        tx = TX_FEE * fee_mult
        if p["reject"]:
            return push_fill(p, "rejected", p["reject"], 0, 0)
        m = mints[p["order"]["mint"]]
        if m.complete:
            return push_fill(p, "rejected", "token_complete", 0, 0)
        landing = m.last if m.last_slot == p["fill_slot"] else None
        pb, cb = fees_for(landing)
        slip = int(p["order"]["max_slippage_bps"])
        dvq, dvt, drq, drt = p["decision"]
        vq, vt, rq, rt = m.reserves()
        mint = p["order"]["mint"]
        if p["order"]["side"] == "sell":
            pos = positions.get(mint)
            t = int(p["order"]["token_amount"])
            if pos is None or pos[0] < t:
                return push_fill(p, "rejected", "insufficient_tokens", 0, 0)
            q, proceeds = quote_sell(t, vq, vt, pb, cb)
            if q > rq:
                return push_fill(p, "rejected", "max_order_size", 0, 0)
            if proceeds <= 0:
                return push_fill(p, "rejected", "zero_amount", 0, 0)
            expected = quote_sell(t, dvq, dvt, pb, cb)[1]
            if proceeds * BPS < expected * (BPS - slip):
                return push_fill(p, "rejected", "max_slippage", 0, 0)
            if cash < tx:
                return push_fill(p, "rejected", "insufficient_cash", 0, 0)
            if rng.random() < 0.02:
                cash -= tx; fees_paid += tx; flow(mint, -tx)
                return push_fill(p, "failed", None, 0, 0)
            cash += proceeds - tx; fees_paid += tx + (q - proceeds); turnover += q
            flow(mint, proceeds - tx)
            removed = pos[1] if pos[0] == t else pos[1] * t // pos[0]
            pos[0] -= t; pos[1] -= removed
            m.off_q -= q; m.off_t -= t
            if pos[0] == 0:
                del positions[mint]
                close_trip(mint, p["fill_slot"])
            return push_fill(p, "filled", None, proceeds, t)
        spend = int(p["order"]["quote_lamports"])
        held = positions.get(mint)
        if (held is None or held[0] == 0) and len(positions) >= 5:
            return push_fill(p, "rejected", "max_open_positions", 0, 0)
        if spent["seq"] != p["seq"]:
            spent["seq"] = p["seq"]; spent["by"] = {}
        total = spent["by"].get(mint, 0) + spend
        if total * BPS > drq * 100:
            return push_fill(p, "rejected", "max_order_size", 0, 0)
        spent["by"][mint] = total
        q, t, paid = quote_buy(spend, vq, vt, rt, pb, cb)
        if t == 0:
            return push_fill(p, "rejected", "zero_amount", 0, 0)
        expected = quote_buy(spend, dvq, dvt, drt, pb, cb)[1]
        if t * BPS < expected * (BPS - slip):
            return push_fill(p, "rejected", "max_slippage", 0, 0)
        if cash < spend + tx:
            return push_fill(p, "rejected", "insufficient_cash", 0, 0)
        if rng.random() < 0.02:
            cash -= tx; fees_paid += tx; flow(mint, -tx)
            return push_fill(p, "failed", None, 0, 0)
        cash -= paid + tx; fees_paid += tx + (paid - q); turnover += paid
        opening = held is None or held[0] == 0
        if held is None:
            held = [0, 0]; positions[mint] = held
        if opening:
            open_trip[mint] = [0, p["fill_slot"], 0]
        open_trip[mint][2] += paid
        flow(mint, -(paid + tx))
        held[0] += t; held[1] += paid
        m.off_q += q; m.off_t += t
        return push_fill(p, "filled", None, paid, t)

    def force_close(mint, why, slot):
        nonlocal cash, close_n, fees_paid, turnover
        pos = positions[mint]; m = mints[mint]
        vq, vt, rq, rt = m.reserves()
        pb, cb = fees_for(m.last)
        q, proceeds = quote_sell(pos[0], vq, vt, pb, cb)
        if q > rq:
            q = rq
            proceeds = q - fee_of(q, pb) - fee_of(q, cb)
        tx = TX_FEE * fee_mult
        abandon = proceeds - tx <= 0
        kind = "writeoff" if abandon else why
        if not abandon:
            cash += proceeds - tx; fees_paid += tx + (q - proceeds); turnover += q
            flow(mint, proceeds - tx)
            m.off_q -= q; m.off_t -= pos[0]
        undelivered.append({
            "client_id": f"_{kind}_{close_n}", "mint": mint, "side": "sell",
            "status": "filled", "reason": None, "decided_slot": slot, "slot": slot,
            "quote_lamports": "0" if abandon else str(proceeds),
            "token_amount": str(pos[0]), "fee_lamports": "0",
            "tx_fee_lamports": "0" if abandon else str(tx), "fee_fallback": False,
        })
        close_n += 1
        del positions[mint]
        close_trip(mint, slot)

    def equity():
        eq = cash
        for mint, pos in positions.items():
            m = mints[mint]
            vq, vt, rq, rt = m.reserves()
            pb, cb = fees_for(m.last)
            q, proceeds = quote_sell(pos[0], vq, vt, pb, cb)
            if q > rq:
                q = rq; proceeds = q - fee_of(q, pb) - fee_of(q, cb)
            if proceeds - TX_FEE * fee_mult > 0:
                eq += proceeds - TX_FEE * fee_mult
        return eq

    seq = 0
    used_ids = set()
    for slot, evs in batches:
        while pending and pending[0]["fill_slot"] < slot:
            resolve(pending.pop(0))
        completed = []
        for e in evs:
            if e["event"] == "CreateEvent":
                mints[e["mint"]] = Mint(e, slot)
            elif e["event"] == "TradeEvent":
                m = mints.get(e["mint"])
                if m is None:
                    continue
                m.vq = int(e["virtual_quote_reserves"]); m.vt = int(e["virtual_token_reserves"])
                m.rq = int(e["real_quote_reserves"]); m.rt = int(e["real_token_reserves"])
                m.slot = slot; m.last = e; m.last_slot = slot
            else:
                m = mints.get(e["mint"])
                if m is not None:
                    m.complete = True
                    completed.append(e["mint"])
        for mint in completed:
            if mint in positions:
                force_close(mint, "complete", slot)
        while pending and pending[0]["fill_slot"] == slot:
            resolve(pending.pop(0))
        marks = []
        want = set(positions) | {p["order"]["mint"] for p in pending if p["order"]["mint"] in mints}
        for mint in sorted(want):
            m = mints[mint]
            vq, vt, rq, rt = m.reserves()
            marks.append({"mint": mint, "slot": m.slot, "virtual_token_reserves": str(vt),
                          "virtual_quote_reserves": str(vq), "real_token_reserves": str(rt),
                          "real_quote_reserves": str(rq)})
        batch = {"type": "batch", "seq": seq, "slot": slot, "events": evs, "marks": marks,
                 "fills": list(undelivered),
                 "account": {"cash_lamports": str(cash),
                             "positions": [{"mint": m, "token_amount": str(p[0]),
                                            "cost_lamports": str(p[1])}
                                           for m, p in sorted(positions.items())]}}
        undelivered.clear()
        eq = equity()
        peak = max(peak, eq)
        if peak > 0:
            max_dd = max(max_dd, (peak - eq) / peak)
        state.apply_batch(batch)
        orders = state.to_orders(strat.on_batch(state, batch))
        state.record_orders(orders)
        for index, order in enumerate(orders):
            reject = None
            amount = order["quote_lamports"] if order["side"] == "buy" else order["token_amount"]
            if index >= 16:
                reject = "max_orders_per_batch"
            elif order["client_id"] in used_ids:
                reject = "duplicate_client_id"
            elif amount == "0":
                reject = "zero_amount"
            elif order["mint"] not in mints:
                reject = "not_in_universe"
            used_ids.add(order["client_id"])
            m = mints.get(order["mint"])
            pending.append({"order": order, "seq": seq, "index": index, "decided": slot,
                            "fill_slot": slot + 2, "reject": reject,
                            "decision": m.reserves() if m else None})
        seq += 1
    while pending:
        p = pending.pop(0)
        if p["fill_slot"] > end_slot:
            push_fill(p, "rejected", "after_end", 0, 0)
        else:
            resolve(p)
    for mint in sorted(list(positions.keys())):
        force_close(mint, "flatten", end_slot)
    wins = sum(1 for t in trips if t["pnl"] > 0)
    return {
        "net_sol": (cash - 10 * SOL) / SOL, "return": (cash - 10 * SOL) / (10 * SOL),
        "max_dd": max_dd, "fills": fills, "rejected": rejected, "failed": failed,
        "reject_reasons": reject_reasons, "trips": len(trips), "wins": wins,
        "winrate": wins / len(trips) if trips else 0.0,
        "coins": len(per_mint), "guardrail_coins": len(guardrail_coins),
        "turnover_sol": turnover / SOL, "fees_sol": fees_paid / SOL,
        "per_mint": {k: v / SOL for k, v in per_mint.items()},
        "trip_list": trips,
    }


def folds(events, n=4):
    """Walk-forward folds by block_time; each fold only mints created inside it."""
    t0 = min(e["block_time"] for e in events)
    span = (max(e["block_time"] for e in events) - t0) / n
    out = []
    for i in range(n):
        lo, hi = t0 + i * span, t0 + (i + 1) * span
        created = {e["mint"] for e in events
                   if e["event"] == "CreateEvent" and lo <= e["block_time"] < hi}
        out.append([e for e in events if e["mint"] in created and e["block_time"] < hi])
    return out


def fmt(name, r):
    return (f"{name}: net {r['net_sol']:+.4f} SOL ret {r['return']*100:+.2f}% dd {r['max_dd']*100:.1f}% "
            f"trips {r['trips']} win {r['winrate']*100:.0f}% fills {r['fills']} coins {r['coins']} "
            f"guard {r['guardrail_coins']} turn {r['turnover_sol']:.2f} fees {r['fees_sol']:.4f} "
            f"rej {r['rejected']} fail {r['failed']}")


if __name__ == "__main__":
    kit = sys.argv[1]
    events, man = load_events(kit)
    print(f"events {len(events)} mints {len({e['mint'] for e in events})}")
    if "--grid" in sys.argv:
        import itertools
        fs = folds(events)
        grids = {
            "mom_stake": [0.3, 0.6, 1.0], "snipe_stake": [0.0, 0.15, 0.25],
            "dip_stake": [0.0, 0.35], "stop_loss": [0.10, 0.16, 0.25],
            "trail": [0.15, 0.22, 0.35], "mom_min_net": [0.4, 0.8, 1.5],
        }
        keys = list(grids)
        results = []
        for combo in itertools.product(*(grids[k] for k in keys)):
            params = dict(zip(keys, combo))
            if params["snipe_stake"] == 0:
                params["snipe_enabled"] = 0
            if params["dip_stake"] == 0:
                params["dip_enabled"] = 0
            nets = [simulate(f, params)["net_sol"] for f in fs]
            nets_sorted = sorted(nets)
            median = (nets_sorted[1] + nets_sorted[2]) / 2
            results.append((median, min(nets), sum(nets), nets, params))
        results.sort(reverse=True, key=lambda x: (x[0], x[1]))
        for median, worst, total, nets, params in results[:15]:
            print(f"median {median:+.4f} worst {worst:+.4f} total {total:+.4f} "
                  f"folds {[round(x,3) for x in nets]} {params}")
        print("... worst 3")
        for median, worst, total, nets, params in results[-3:]:
            print(f"median {median:+.4f} worst {worst:+.4f} total {total:+.4f} "
                  f"folds {[round(x,3) for x in nets]} {params}")
    else:
        params = json.loads(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2].startswith("{") else None
        print(fmt("full-dev", simulate(events, params)))
        print(fmt("full-dev 2xfees", simulate(events, params, fee_mult=2)))
        for i, f in enumerate(folds(events)):
            print(fmt(f"fold{i+1} (6h)", simulate(f, params)))
