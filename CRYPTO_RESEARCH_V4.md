# Crypto V4 · Stage 4 research · 13 December 2026

**Keep paper policy unchanged.** No comparison establishes an improvement on unseen data. The old ledger lost 197.19 USDT across 192 closes. Gross profit of 211.88 covered only 52% of 409.07 in fees. Recorded funding was zero and actual funding history is incomplete. These totals describe historical trades across two desks and do not represent a shared portfolio or current VM2 performance.

## Evidence

The requested 30 days end at 07:44 UTC on 7 October 2026. Local futures data spans 28 September 17:43 to 7 October 13:13 IST. Each symbol has 11,304 of 12,691 possible minutes inside that span. After alignment, timing, price and volume checks, BTC has 11,297 usable minutes and ETH 11,295 out of 43,200 requested per symbol. Only three BTC and two ETH UTC days are complete. No candle finality record, execution mode, historical book or reliable order receipts establish current execution quality. The alternative latest database failed integrity checks.

Ten nonmarket records were excluded. Both fee legs were used because the old aggregate fee field can omit the exit fee. Results use recorded sides, with conflicts retained for accounting only.

| Strategy | Closes | Wins | Net USDT | Interpretation |
|---|---:|---:|---:|---|
| S1 | 19 | 4 | −44.26 | All 19 signal texts say long on recorded shorts |
| S2 | 22 | 11 | −11.90 | 14 short texts on longs. Median hold 30 min versus today's 5 min cap |
| S3 | 0 | — | — | All 22,584 derivative states show zero liquidation notional. Feed completeness unknown |
| S4 | 62 | 21 | −176.13 | Shorts −136.24, longs −39.89 |
| S5 | 0 | — | — | Four reconstructed breakouts below |
| SH1 | 53 | 24 | +54.01 | BTC +115.13, ETH −61.13 |
| SH2 | 2 | 0 | −13.29 | Insufficient observations |
| SH3 | 0 | — | — | No outcome evidence |
| SH4 | 34 | 11 | −5.62 | Loss despite positive gross returns |

The 33 side discrepancies cannot establish a current dispatcher fault. Legacy candidates lack a typed side. Do not reverse their P&L. SH1 loses 20.13 without its best IST entry day, 1 October, and loses 62.28 with twice the recorded fees. Today's regime filter alone excludes 30 range and eight downtrend longs, leaving 15 observations worth +1.07. This retrospective filter cannot reproduce today's pipeline.

## Matched replay

Results are mean basis points per entry notional. A pair uses the same event in both scenarios. Overlapping events across symbols are skipped until both paths exit. Missing paths reserve the maximum horizon. Each row is independent.

| Comparison in baseline / alternative order | Events | Overlap | Missing | Pairs | Base cost bps | Stress bps |
|---|---:|---:|---:|---:|---:|---:|
| S5 ATR / fixed exits | 4 | 0 | 1 | 3 | −42.79 / −27.69 | −53.82 / −38.70 |
| SH1 next minute / one minute later | 53 | 26 | 4 | 23 | −8.16 / −2.99 | −20.69 / −15.73 |
| S4 unmatched accepts 300 / 120 min | 481 | 440 | 6 | 35 | −18.94 / −12.97 | −31.80 / −24.97 |
| SH4 unmatched accepts 300 / 120 min | 368 | 331 | 5 | 32 | −5.88 / −3.09 | −18.60 / −15.03 |

Reserving the full horizon even after early exits changes SH1 to +3.39 / +4.73 across 19 pairs and −8.66 / −7.33 under stress. Selection alone changes the sign. S5 then has one pair. S4 and SH4 remain negative. Unmatched accepts lack a linked position and reliable block reason. They cannot establish missed executable profits.

S5 used the current structural evaluator on contiguous available hours with a synthetic 1 bp spread and unknown regime. Of 125 eligible hours, 95 lacked compression, 25 failed volume and one lacked a breakout. Three BTC longs and one ETH short qualified. Compare 1.5 / 3.5 ATR against 75 / 180 bp stop and target over 24 hours. SH1 uses old entries with 75 / 200 bp and 240 minutes. S4 and SH4 use 60 / 160 bp. Entry is strictly after the timestamp at the next minute open. Stops take priority within ambiguous bars, gaps fill at worse opens, targets are capped and ratchets apply next minute. Positions close at the time cap.

Each leg costs 4 bp taker plus an assumed 1.5 bp for spread and impact on that leg's value. Stress doubles costs and subtracts 5 bp per crossed eight-hour boundary. Base excludes funding. Neither scenario simulates queue position, mark triggers, breaker state or portfolio admission.

## Reproduction and next validation

Run from the repository with the project environment active.

```sh
python -m scripts.strategy_research_v4 data/crypto_research_vm2.db --end-ms 1791359040000 --legacy-unverified
```

Snapshot SHA-256 `f3b4658d19c5ad200650aff2bae8098cef54ef5db4cd195489befe535e99bc6b`. Legacy mode allows diagnostic classification only. No raw data is tracked.

Obtain a consistent VM2 snapshot including typed sides, final candles, book events, funding, marks, rejection reasons and fills. Verify the deployed revision. Freeze these comparisons before reviewing a fresh 30-day window. Use the first 20 days for diagnostics and reserve the last 10 untouched, excluding paths crossing the split. Extend the sample if sparse. Report day-level uncertainty, direction, regime, drawdown, fee sensitivity and both isolated 10,000 USDT desks. Reproduce the earlier 68-day S5 study independently before relying on it. Keep portfolio selection pending.

## Stage 5 · Portfolio selection diagnostic

**Retain existing paper routing.** Neither simultaneous participation nor a stricter single position across both desks has demonstrated a repeatable advantage. The diagnostic uses the same snapshot and command above. See the JSON field `portfolio_capacity`.

| Scenario | Desk | Events | Blocked | Missing | Complete | Observed USDT | Stress USDT |
|---|---|---:|---:|---:|---:|---:|---:|
| S5 alone | Quant | 4 | 0 | 1 | 3 | −12.84 | −16.14 |
| SH1 alone | Superhuman | 53 | 25 | 4 | 24 | −16.38 | −46.79 |
| Shared exposure rules | Quant | 4 | 3 | 1 | 0 | Unknown | Unknown |
| Shared exposure rules | Superhuman | 53 | 27 | 3 | 23 | −10.75 | −40.06 |
| One position across desks | Quant | 4 | 3 | 1 | 0 | Unknown | Unknown |
| One position across desks | Superhuman | 53 | 29 | 3 | 21 | +2.18 | −24.43 |

No trading returns zero per desk. Each scenario uses 1,000 USDT of unlevered exposure per entry for comparison and a separate static 10,000 USDT collateral budget per desk. Totals cover completed paths only. Unknown outcomes can change their sign. No capital is pooled.

Use reconstructed S5 breakouts and historical SH1 position timestamps, each with its Stage 4 baseline exits. These SH1 observations are already selected by the historical system. This test does not establish which signals today's SH1 would generate. Process decisions chronologically, breaking ties by symbol, strategy and side. Reuse the shared exposure check, including the same-symbol lock and same-direction BTC/ETH lock. Release capacity on the exit minute boundary. Reserve through maximum hold when data is missing. This differs from the Stage 4 paired study where the later of two exits determined release.

Both joint scenarios block one S5 event on symbol and two on correlated direction. The only remaining S5 path is incomplete. There is no basis to grant S5 priority or relax shared limits. Observed SH1 net improvement under the single-position scenario is 12.93 USDT, but both stress results are negative. No scenario ranks strategies by future returns.

This isolates capacity effects. It does not reconstruct dynamic sizing, mark-to-market equity, cooldowns, circuit breakers, live fills or registry approvals. No risk policy was changed. Before selecting a policy, repeat on complete contemporaneous signals from both desks, with exact admission checks and the untouched validation interval described above.
