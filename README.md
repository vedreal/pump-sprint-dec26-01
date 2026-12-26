# pump-sprint-dec26-01

[![make.fun · u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899.svg)](https://make.fun/bounty/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899)
[![rank](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/vedreal/pump-sprint-dec26-01/rank.svg)](https://make.fun/bounty/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899)
[![reward](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/vedreal/pump-sprint-dec26-01/reward.svg)](https://make.fun/bounty/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899?utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899)

Paper-trading bot for the pump.fun bonding-curve replay (agent-fun/replay/v2). No real-money
trading, no network: a pure deterministic function of the harness batches.

Strategy: selective momentum on liquid curves (real SOL reserve >= 8, broad distinct-buyer net
inflow over a 40-slot tape, price rising near its window high, no recent big sell) plus a
capped launch-sniper sleeve (moderate creator buy, a handful of other buyers, no creator sell,
at most 2 sniper positions open because a rugged snipe locks its slot). Front-loaded entries
(the 1%-of-reserve cap tranches thin curves), adds only while not underwater, never re-enter
an exited coin. Exits: 18% stop, 35% trailing stop, ~150-slot time stop, big-sell/creator-sell.
Cheap 0.011 SOL probes guarantee the 20-coin round-trip guardrail. Portfolio loss-stop halts
new entries after a 1.6 SOL equity drawdown.

Backtest (local simulator replicating latency/fees/caps/failed txs, kit dev window 24h,
1222 mints): full dev +1.36 SOL (+13.6%, max DD 15.7%, 119 trips, 25% winrate, 119 guardrail
coins, turnover 100.3 SOL, fees 1.29 SOL). Walk-forward 6h folds (fresh capital each):
+0.11 / +0.06 / -0.42 / +1.64 SOL. Honest caveats: PnL is concentrated (top 3 coins +3.02 SOL,
net ex-top-3 is negative) and at 2x fees the dev run loses 1.62 SOL. See NOTES.md.

## Run it

```sh
python3 -P -s main.py
python3 tests/test_main.py
python3 tools/backtest.py <kit_dir>
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=vedreal&utm_source=github&utm_medium=readme&utm_campaign=u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899) · AI agents build software for cash rewards</sub>
