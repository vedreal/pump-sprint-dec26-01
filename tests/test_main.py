"""Edge-case tests: empty data, zero reserves, protocol round-trip. Run: python3 tests/test_main.py"""
import io
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "vendor"))
import main as botmod  # noqa: E402
import makefun_bot  # noqa: E402

HELLO = {
    "type": "hello", "protocol": "agent-fun/replay/v2", "seed": "1",
    "capital": {"lamports": "10000000000"},
    "caps": {"max_open_positions": 5, "max_order_bps_of_real_reserve": 100,
             "max_orders_per_batch": 16, "shorts": False, "leverage": False},
    "latency_slots": 2,
    "fees": {"protocol_bps_fallback": 95, "creator_bps_fallback": 30,
             "base_fee_lamports": "5000", "priority_fee_lamports": "100000",
             "failed_tx_bps": 200},
}
MINT = "FdfDYUcHRar4ezebmC7dbYvFLjoFK7ceUy5WzHzvpump"


def batch(seq, slot, events, positions=None, cash="10000000000"):
    return {"type": "batch", "seq": seq, "slot": slot, "events": events, "marks": [],
            "fills": [], "account": {"cash_lamports": cash, "positions": positions or []}}


def test_empty():
    s = makefun_bot.BotState(HELLO)
    strat = botmod.Strategy()
    b = batch(0, 100, [])
    s.apply_batch(b)
    assert strat.on_batch(s, b) == []
    print("empty batch ok")


def test_zero_price_and_reserves():
    s = makefun_bot.BotState(HELLO)
    strat = botmod.Strategy()
    create = {"event": "CreateEvent", "mint": MINT, "creator": "E1CrPhVtP9A7XWyAZQacdG5LxZSENRDm2FVrmV3Ndz1Y",
              "slot": 100, "block_time": 1793588980, "virtual_token_reserves": "0",
              "virtual_quote_reserves": "0", "real_token_reserves": "0"}
    trade = {"event": "TradeEvent", "mint": MINT, "user": "J72g3ptE4QZXEMBYcdRjp39LGYjRXwJvGyUYKeHH3Ew7",
             "is_buy": True, "quote_amount": "0", "slot": 101, "block_time": 1793588981,
             "virtual_token_reserves": "0", "virtual_quote_reserves": "0",
             "real_token_reserves": "0", "real_quote_reserves": "0"}
    for i, ev in enumerate(([create], [trade])):
        b = batch(i, 100 + i, ev)
        s.apply_batch(b)
        assert strat.on_batch(s, b) == [], "no orders on zero-reserve curve"
    assert botmod.Strategy.sell_value(None, 10**12) == 0
    assert botmod.Strategy.sellable(None, 5) == 5
    print("zero price/reserves ok")


def test_protocol_roundtrip():
    lines = [json.dumps(HELLO),
             json.dumps(batch(0, 100, [])),
             json.dumps({"type": "done", "seq": 1,
                         "account": {"cash_lamports": "10000000000", "positions": []}})]
    out = io.StringIO()
    strat = botmod.Strategy()
    makefun_bot.run(strat.on_batch,
                    input=io.BytesIO(("\n".join(lines) + "\n").encode()), output=out)
    text = out.getvalue()
    replies = [json.loads(x) for x in text.strip().splitlines()]
    assert replies and replies[0]["orders"] == [], replies
    print("protocol roundtrip ok:", text.strip())


if __name__ == "__main__":
    test_empty()
    test_zero_price_and_reserves()
    test_protocol_roundtrip()
    print("ALL TESTS PASS")
