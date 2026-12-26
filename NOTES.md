# Pump.fun 6H Paper Sprint — scoring map & research notes

Slug: u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899
Repo: vedreal/pump-sprint-dec26-01 · Deadline 2026-12-26T08:25Z · entry_fee: none (null in requirements, no entry_fee in competition.yaml)

## Scoring (persis kit)
- Harness pumpfun-replay/v2, protocol agent-fun/replay/v2, sandbox no network, entry dijalankan 2x, action log harus identik byte-for-byte (deterministik: no clock/random/env).
- Final: 24 jam data pump.fun (SOL-quoted, non-mayhem bonding curve) yang dikumpulkan SETELAH deadline, belum ada saat entry. Dev/practice: window beku di kit (dataset/, 2026-11-02..03, 1222 mint tersample 1/16, 128058 event, 35 complete).
- Ranking: Net PnL (lamports) tertinggi. Prize hanya jika net PnL > 0 SOL setelah semua fee; top 10 paid ($2.01 total). House bot di posisi paid menahan prize-nya.
- Guardrail (miss = rank di bawah semua yang memenuhi): round trip >= 0.01 SOL di >= 20 coin, max drawdown <= 50%.
- Practice cut: 500 teratas practice board lanjut ke final.
- Modal 10 SOL. Caps: max 5 open positions, max order 100 bps (1%) dari real SOL reserve per batch per mint, max 16 order/batch, no shorts/leverage.
- Latency 2 slot: order diputuskan di slot x, fill di x+2 pada reserves saat itu (plus offset dampak order sendiri). Slippage check vs harga keputusan.
- Fees: protocol 95 bps + creator 30 bps fallback (=1.25% tiap sisi, round trip ~2.5%), base 5000 + priority 100000 lamports per order (0.000105 SOL, filled/failed; rejected gratis), failed tx 200 bps (2% order gagal, tetap bayar tx fee).
- Curve complete -> posisi ditutup harness di reserves final; sisa posisi di-flatten di akhir window.
- Deliverable repo: main.py (python3.13) atau main.ts di root, LICENSE OSI, README 3 badge linked, .makefun/owner.json bila owner GitHub != login terhubung. Vendor SDK python: vendor/makefun_bot.py (byte copy kit, di luar authorship).
- Batas sandbox: 1 CPU, 1024 MB, wall 1800s. Bot harus cepat per batch (128k event/24h dev).

## Implikasi strategi
- Fee round trip 2.5% + impact + 2x tx fee: sinyal harus punya edge > ~3% per trade; churn kecil-kecil pasti kalah. Stake kecil (0.01) tx fee saja 1% per sisi.
- Cap 1% real reserve/batch: posisi besar hanya di curve likuid (rq besar) atau pyramid bertahap antar-batch. rq median mint dev ~3.4 SOL (max), p90 ~27, complete di ~85 SOL.
- Risiko utama: rug/dump creator & bundler, likuiditas hilang (rq -> 0, sell quote > rq ditolak max_order_size / writeoff), harga 0.
- Guardrail 20 coin: kalau sinyal utama jarang, probe 0.011 SOL di curve likuid lalu jual segera (biaya ~2.5%+tx ~0.0005 SOL/probe) jauh lebih murah daripada memaksa trade jelek.
- Variance: ranking absolut PnL + prize hanya PnL>0, tapi drawdown cap 50% dan modal 10 SOL: sizing moderat (maks ~1 SOL/posisi, <=5 posisi), stop per posisi, portfolio loss-stop untuk entry baru.

## Metode backtest (anti overfit)
- Simulator lokal tools/backtest.py mereplikasi model sim kit (latency 2, fee 95+30 bps, tx fee, failed 2%, cap 1% rq, offset impact, force-close complete/flatten, slippage).
- Walk-forward: dev 24h dibagi 4 fold 6 jam (mint yang create di fold itu saja, modal fresh 10 SOL/fold). Parameter dipilih dari fold awal + robustness (median/worst fold), BUKAN PnL full-sample tertinggi; fold akhir jadi out-of-sample check.
- Catat per fold: net PnL, return, max DD, trades/trips, winrate, turnover, fees, guardrail coins.
- Sensitivitas: fee 2x.

## Temuan kunci selama riset
- Posisi rug (rq -> 0) TIDAK bisa dijual (sellable=0) dan mengunci 1 dari 5 slot sampai akhir window. Sniper tanpa cap mengunci 4 slot dalam ~5 jam, bot idle sisa hari. Fix: max 2 snipe konkuren.
- Momentum decay sangat cepat: max_hold 1400 slot = -0.71 SOL full dev; 150 slot jauh lebih baik. Take-profit kecil (6-25%) memotong runner dan kalah; trailing lebar 35% + time stop menang.
- Curve likuid saja (mom_min_rq 8 SOL) memperbaiki median fold; rq tipis = exit tidak muat + rug.
- Dip sleeve negatif di fold (median) -> shipped disabled. Probe-only baseline: -0.014 SOL full dev, guardrail terpenuhi (lantai biaya guardrail).
- Parameter dipilih dari plateau fold-median/worst, bukan puncak: max_hold 110-180, trail 0.35, sl 0.18 (antara 0.12/0.20), buy_slip 1600 (1200/2500 sama-sama ok), snipe age 8, 1 entry/mint.

## Hasil final (simulator lokal, seed failed-tx tetap)
| run | net SOL | return | max DD | trips | winrate | guard coins | turnover | fees |
|---|---|---|---|---|---|---|---|---|
| full dev 24h | +1.356 | +13.6% | 15.7% | 119 | 25% | 119 | 100.3 | 1.294 |
| fold1 6h | +0.109 | +1.1% | 6.9% | 37 | 30% | 37 | 23.7 | 0.308 |
| fold2 6h | +0.055 | +0.6% | 4.8% | 48 | 23% | 48 | 25.8 | 0.336 |
| fold3 6h | -0.416 | -4.2% | 11.4% | 40 | 18% | 40 | 30.7 | 0.397 |
| fold4 6h | +1.638 | +16.4% | 8.3% | 69 | 14% | 69 | 35.6 | 0.465 |
| full dev fee 2x | -1.620 | -16.2% | 20.1% | 96 | 21% | 96 | 72.5 | 1.861 |

- Konsentrasi: top-3 coin +3.02 SOL; net tanpa top-3 = -1.66 SOL. Edge tipis & bergantung runner.
- Seed failed-tx lain (full): +1.30..+1.71 SOL.
- Caveat: fold dipakai untuk seleksi parameter (bukan OOS murni); final window belum ada. Simulator mereplikasi model sim kit tapi bukan grader resmi.
