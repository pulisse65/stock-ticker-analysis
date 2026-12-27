# Live-promotion sweep — rerunnable analysis

Answers: *which (strategy, ticker, direction) pairs are statistically strong enough to
promote to live trading — in total, or inside specific time-of-day / day-of-week slices?*

First run: 2026-08-21 → verdict in [results/2026-08-21-live-promotion-sweep.md](results/2026-08-21-live-promotion-sweep.md)
(short version: nothing cleared the bar; 10 nominated, 6 adversarially verified, 18/18 skeptic refutes).

Second run: 2026-09-21 → [results/2026-09-21-live-promotion-sweep.md](results/2026-09-21-live-promotion-sweep.md)
(51 sessions; 9 nominated, 6 verified, 17/18 refutes; `purgatory:AAPL:call @09:45–11:30` CONDITIONAL
and confirmed by forward evidence; live TSLA:call decay confirmed — net_f15 +.266 → −.134, paper −$806
since 8/22; the 8/31 paper 25-min morning hold doubled stop-outs → revert; stops = −$13.8k of drain).

Third run: 2026-09-23 → [results/2026-09-23-live-promotion-sweep.md](results/2026-09-23-live-promotion-sweep.md)
(52 sessions, first run with the streak lens; 9 nominated, 6 verified, 17/18 refutes; AAPL:call morning
slipped CONDITIONAL → REJECTED 2/3 — forward record is one hot week and 95% of forward paper P&L came from
the reverted 25-min hold; hot records do not persist platform-wide; only the 2–3-wins bump survives, shallow).

## How to rerun (ask Claude to "rerun the live-promotion sweep")

1. **Pull fresh data** (any python with pandas; writes to `analysis/data/`):

   ```bash
   python analysis/pull_signals.py && python analysis/pull_orders.py && python analysis/streak_lens.py
   ```

2. **Refresh the PLATFORM FACTS block** in `promotion_sweep.workflow.js` — live pairs,
   disabled pairs, skip windows, muted strategies, and plan-scored strategies drift.
   Check `https://tickertracker.dev/purgatory/status` and `LIVE_TRADING_PAIRS` /
   `PURGATORY_DISABLED_PAIRS` / `_STRATEGY_SKIP_WINDOWS` in main.py.

3. **Launch the workflow** (Claude Code Workflow tool):

   ```
   Workflow({scriptPath: "analysis/promotion_sweep.workflow.js",
             args: {dataDir: "<abs path to analysis/data>",
                    python: "<abs path to a python with pandas>",
                    dates: "<e.g. 7/9–9/15 2026, 48 sessions>"}})
   ```

4. Compare the new verdicts against the previous file in `results/`, then write a new
   dated results file there.

## Design (why the answer can be trusted)

- **Data**: every persisted signal (honest filter: `scored_from == 'alerted_at'` only) plus
  every closed paper option round-trip (real fills, realized $).
- **Five parallel lenses**: whole-pair conviction · time-of-day & day-of-week slices ·
  stability/recency (half-splits, week-by-week, cumulative curves) · realized fills
  (P&L, stop-outs, execution drag, outlier concentration) · streak position / momentum
  persistence (`streak_lens.py`, added 2026-09-23 — see below).
- **Candidate bar**: n ≥ 8 honest signals in the slice, win rate ≥ 60 %, Wilson 95 %
  lower bound ≥ 0.45, avg net_f15 > 0.
- **Adversarial verification**: each top candidate faces three independent skeptics told
  to refute — statistics (multiple comparisons, outlier sensitivity), tradability
  (fills, drag, premium vs live caps, whether the gate can even express the slice),
  regime (hot-week concentration, session clustering, recency). Majority refute = dead.
- **Known traps it checks for**: scalper-metric mirage (high win rate, negative net_f15 —
  e.g. MSFT:put), window/dow slices that `LIVE_TRADING_PAIRS` cannot express, paper P&L
  carried by 1–2 outlier trades, edges concentrated in one hot week, pre-8/13 bb_squeeze
  signals in now-skipped windows, orb_ntz generic metrics (plan-scored strategy).

## Standing recommendation from the first run

Promote nothing retroactively. Instead **pre-register** promising slices and judge them on
signals that fire *after* the registration date — forward evidence is immune to the
multiple-comparisons objection. Pre-registered on 2026-08-21:

- `purgatory:TSLA:put` restricted to 09:45–10:30 ET
- `purgatory:QQQ:put` restricted to Mon–Thu
- *(added 2026-08-31)* `purgatory:AAPL:call` in the morning (09:45–11:30 ET): flagged by three
  independent lenses — best fill book (+$1,151, zero stop-outs, not outlier-dominated), and
  80–82% positive-net hit rates at 15m/25m holds in both morning windows across 8–9 sessions
  (n=10–11 each) despite a mediocre generic win rate (its moves are consistently positive but
  small, so the +0.10%-in-30min threshold underrates it). Judge on post-8/31 signals.
- *(added 2026-10-06)* `purgatory:MSTR:call` and `purgatory:SPCX:call`, **whole pairs, no window**
  (MSTR's 09:45–10:30 slice was rejected 3/3 on 9/23 — do not re-slice). Records at registration,
  from the live leaderboard on 10/6 (honest rows):

  | pair | all-time n / wr / Wilson / net_f15 | last-30d n / wr / Wilson / net_f15 | paper fills all / 30d | stops |
  |---|---|---|---|---|
  | MSTR:call | 32 / .69 / .51 / +.093 | 18 / .61 / .39 / −.016 | 31 fills +$571 / 18 fills +$323 | 1 |
  | SPCX:call | 21 / .76 / .55 / +.028 | 11 / .73 / .43 / +.285 | 20 fills +$26 / 10 fills +$291 | 5 |

  Both clear the bar all-time and fail it on the 30-day window (MSTR cooling, SPCX was auto-muted for
  most of September). **Judge on signals with bar_time ≥ 2026-10-07 only**, at ≥15 forward signals,
  requiring: forward Wilson ≥ .45 and net_f15 > 0 (mean AND median); ≥8 fills at the 15-min hold
  with positive total and no single fill above 50% of it; trailing-two-week net_f15 > 0 at judgement.
  If the live account carries another pair at the time, remember the breaker is account-wide.

Revisit either after ~10–15 forward signals with positive paper fills.

**10/6 update:** AAPL:call morning passed its gate at n=15 (11W/1L/3F, Wilson .48; 15 fills +$1,852, 10 at the
15-min hold +$1,225, 2 stops) — thin: median net_f15 −.013, one 9/30 fill = 52% of P&L, 15-min fills ex-9/30
= +$1 on 8, AAPL +5.7% since registration, mirror AAPL:put 4/5/3. Owner activated it live the same evening
via the new `@09:45-11:30` window gate (PR #35; GOING_LIVE.md). MSTR:call / SPCX:call pre-registered (above).

**9/23 update:** AAPL:call forward 9 sig 8W/0L/1F, 9 fills +$919, 0 stops — but 6 of 8 wins in 9/1–9/3 and
$627 of the P&L from 25-min legs; judgement extended to ≥15 forward signals with ≥8 fills at the 15-min hold
and net_f15 > 0 over the trailing two weeks. Optional new pre-registration 9/23: `purgatory:SMCI:call` (24 sig
.708/.508/+.157, fills +$644), judged on post-9/23 signals.

**9/21 update:** AAPL:call forward 8 sig 7W/0L/1F, 8 fills +$771, 0 stops — passes the bar on forward
evidence alone (n=8 exactly; revisit at ~15). TSLA:put morning forward 6 sig 5/1/0 but fills +$118
with ex-top-2 −$273 — not confirming. QQQ:put has fired once since 8/21 — untestable.

**Paper morning-hold experiment (started 2026-08-31):** hold-horizon curves showed morning
signals keep developing past the 15-min exit (TSLA calls before 10:30 ET: net favorable
+0.384% @15m → +0.542% @30m, n=17; pooled purgatory morning improves; midday decays).
Paper legs entered before 10:30 ET held 25 min (`PAPER_MORNING_HOLD_MINUTES`) from 8/31 to
9/21; live kept 15 everywhere. **Reverted to 15 on 2026-09-21** — the 9/21 sweep found the extra
10 minutes added no underlying edge (net_f15 +.049 vs net_f25 +.042) and doubled the morning
stop-out rate (18% → 35%). Any retest should make the stop hold-aware first. Decision rule: after ~15–20 paired morning TSLA-call trades, compare
the paper-25m legs vs live-15m legs (and vs each leg's own f15/f25) — hold duration is
derivable from `entry_filled_at` → `exit_filled_at`. Only then consider changing the live hold.

## Streak lens (added 2026-09-23)

Question: *can you catch a pair as its hot streak starts and ride it before it turns?*
`analysis/streak_lens.py` answers it deterministically from `signals.csv` (+ `orders.csv`) and
writes `data/streak_lens.md`, `data/streak_persistence.csv`, `data/streak_pairs.csv`, which the
sweep's fifth lens and the regime skeptic read. Method: for every signal of every pair with ≥15
honest signals, measure the pair's state *before* the signal (trailing-10 win rate, consecutive
wins, EWMA half-life 8) and compare with that signal's outcome and the next five. A momentum effect
must beat the pair's **own** base rate (`excess_vs_base`), not the platform's. Wilson lower bounds
sit next to every cell.

**First read (632 signal-states, 52 pairs, data through 9/22):**

| state before the signal | purgatory next-signal wr | vs own base | all strategies | vs own base |
|---|---|---|---|---|
| trailing-10 ≥ 80 % ("hot") | 62 % (n=73) | −0.05 | 57 % (n=89) | −0.09 |
| EWMA momentum > +.15 | 53 % (n=74) | −0.02 | 47 % (n=148) | −0.06 |
| 2 consecutive wins | 82 % (n=33, Wilson 0.66) | +0.18 | 72 % (n=71, Wilson 0.60) | +0.12 |
| 3 consecutive wins | 76 % (n=29, Wilson 0.58) | +0.10 | 72 % (n=53, Wilson 0.58) | +0.10 |
| 6+ consecutive wins | 55 % (n=20, Wilson 0.34) | −0.12 | 50 % (n=26, Wilson 0.32) | −0.16 |

Hot regimes (trailing-10 ≥ 80 %) that have ended lasted a median 10.5 signals before falling below
60 % (8 ended / 18). Reading: a hot *record* and the leaderboard's EWMA momentum do not persist —
they are descriptions of the past. The one bump is *early* in a streak (2–3 wins), fading by 6+;
cells are thin, so this is a **pre-registered hypothesis to re-test on each rerun**, not a rule.
Decision rule: the lens may only nominate pairs that already clear the candidate bar on their own
and sit in the early phase; the regime skeptic treats "late" (6+) or past-median-lifespan as
grounds to refute. `purgatory:AAPL:call` on 9/23: 19 signals into its regime, phase none (1 win) —
its stronger structure is time-of-day (30 morning signals, 23W/0L/7F; all 3 losses outside
09:45–11:30), tracked by the pre-registration above.

## Bullseye daily-prediction track (started 2026-09-06)

Separate from the intraday sweep: a friend's daily BUY/HOLD/SELL classifier (bullseye,
gradient-boosted over 40 daily bars, 5-session horizon) is measured on the platform before
any paper equity book is built on it. Setup, quirks, and run modes: `BULLSEYE_SETUP.md`.
Live view: the **Bullseye** tab, or `GET /purgatory/external-predictions?days=90` — the
`summary` block carries accuracy, direction hit, always-HOLD and majority-class baselines,
per-call precision, confusion matrix, per-ticker accuracy.

**Baseline read (backfill of 2026-07-09 → 2026-08-28, 384 scored rows, 11 tickers, all
`backfilled=true`):**

| metric | value |
|---|---|
| accuracy (label match) | 49.5% |
| always-HOLD baseline | 25.3% |
| majority-class baseline | 37.5% |
| direction hit | 58.3% |
| BUY precision / median move | 47.8% / +1.34% (n=226) |
| SELL precision / median move | 52.1% / −1.14% (n=94) |
| HOLD precision | 51.6% (n=64) |

Per ticker (n=37 each): AAPL 65%, SMCI 59%, MSFT 54%, IWM/MSTR/TSLA 51%, AVGO 49%,
AMZN 41%, QQQ 35%, INTC 32%.

Read with care: every row is backfilled and the model's training cut-off is unknown, so
some dates may sit inside its training set; the early 200-row read (acc 51.5%, SELL 63%)
softened as the sample grew; and the low always-HOLD baseline says this window had large
moves, which flatters a model that leans BUY/SELL. Verdict: beats both naive baselines,
roughly half the calls are wrong — *worth watching, not worth trading yet.*

**Decision rule for Stage 2 (paper equity swing book):** judge only on forward rows
(daemon output, `backfilled=false`, use the tab's forward-only toggle) after ≥ 3 weeks
(~150 rows). Proceed if forward accuracy clears the always-HOLD and majority baselines by a
margin that survives a Wilson 95% lower bound, and BUY/SELL median realized moves keep their
sign. Otherwise leave it as a measurement feed.

**Rerun / extend:**
- Backfill more history (insert-once, safe to repeat):
  `~/Downloads/bullseye-main/.venv/bin/python bullseye_runner.py backfill --days 120`
- Scoring is automatic (scan loop, 30-min throttle, 200 rows/pass, completed sessions
  only). Off-hours, `curl -X POST https://tickertracker.dev/purgatory/scan` forces a pass.
- Runner output was verified identical to `app.py -p TICKER DATE -j` on the same DB, so the
  platform scores the model exactly as shipped (incl. its `return_1d ≡ 0` and yield-curve
  ≡ 0 inference quirks — see `BULLSEYE_SETUP.md`).

## Stop-rule study (started 2026-09-22)

The 9/21 sweep's biggest structural finding: 98 stop exits = −$13.8k vs 412 hold exits = +$14.9k.
Fills alone can't say what a different stop would have done (a stopped option's later price is never
observed), so the platform now records the option quote path on every open paper position (every
scan already quotes it for the stop check → `purgatory_orders.raw.quote_path`) and, after a stop,
keeps quoting the contract until the original hold deadline (`raw.shadow`, with `hold_mid`).

`GET /purgatory/stop-study?days=30` replays thresholds 10/15/20/25/30/40/50% and *no stop* over the
real paths; the Trading tab shows it as "Stop-rule study". Trading behaviour is unchanged (the live
and paper stop is still `ALPACA_TRADING_STOP_LOSS_PCT` = 30 — one knob for both accounts, which is
why the study is shadow-tracked rather than an A/B on the paper account).

**Decision 2026-10-03 — stop moved to 15%.** The study cleared its 60-trade gate with 144 replayable
paper trades over 30 days (9/3–10/2; 272 trades in the window, 144 with a complete quote path):

| rule | 30-day replay total | worst trade | stopped |
|---|---|---|---|
| 10% | −$2,077 | −$154 | 94 |
| **15%** | **−$2,002** | **−$154** | 66 |
| 20% | −$2,590 | −$162 | 53 |
| 30% (was current) | −$2,905 | −$200 | 32 |
| no stop | −$2,783 | −$314 | 0 |

15% is the only rule that beats 30% on both the total and the worst-trade column (10% ties on worst
with a slightly worse total). Every row is negative because the book lost money in that window; the
rule changes how much. Caveat: quotes are sampled once per scan (~4 min), so thresholds tighter than
the realized stop are evaluated on a coarse grid and look slightly better than a tick-level stop
would. `ALPACA_TRADING_STOP_LOSS_PCT` default is now 15 (one knob, paper and live; live was halted and
auto-disabled at the time, so the change is paper-only in effect). Shadow tracking continues, so the
20–50% and no-stop rows stay replayable after the switch; the 10% row is now the coarse one.
Re-read after ~3 weeks on the new stop (≈10/24): the realized stop/hold split should move toward the
15% replay row; if it does not, that is evidence against the replay's coarse-grid optimism.

Read with care: paths are one sample per scan (~4 min), so thresholds tighter than 30% are evaluated
on a coarse grid (a 15% stop that would have fired between samples is missed); a "no stop" total
ignores the tail risk a stop exists to cap — look at the *Worst* column, not just the total.
Decision rule: at least ~60 replayable trades (≈3 weeks) before comparing rules; prefer the rule with
the best total that does not materially worsen the worst trade; retest the 25-min morning hold only
once the stop rule is settled.

## Hold-length study (added 2026-10-13, shadow-tracked)

**Question.** The hold is one fixed knob (15 min, paper + live). Longer holds
looked better on AAPL-call morning *underlying* moves (+0.13% at 15 → +0.30%
at 30 min, n=15) but that gain sits entirely in the three hot weeks, and the
8/31 25-min paper experiment doubled stop-outs. The option itself after the
exit was never observed — until now.

**Mechanism.** After ANY exit (hold or stop) the scan keeps quoting the
contract until entry + `HOLD_STUDY_MINUTES` (30) → `raw.hold_study.samples`.
`GET /purgatory/hold-study?days=30[&strategy=&ticker=&direction=&morning=1]`
replays exits at 15/20/25/30 min on the merged real quote path
(quote_path + shadow + hold_study), with the current 15% stop applied along
it. Every row is scored on the same trade set (a trade counts only when each
hold has a sample within ±5 min). Mid-to-mid, no drag. Per-pair rows at ≥5
usable trades. Live behaviour unchanged.

**Pre-registered decision rule.** Read at ≥60 usable paper trades platform-wide
(≈2 weeks at the 10/12 volume) and, separately, at ≥15 usable
`purgatory:AAPL:call` morning trades. Pick the hold with the best total that
does not worsen `worst` by more than 25% versus the 15-min row **and** does
not raise `stopped` by more than 50%. If no longer hold clears both, keep
15. A change applies to paper first (`ALPACA_TRADING_HOLD_MINUTES`, one knob);
live follows only after two further weeks of paper at the new hold with
positive total. Re-read ≈ 2026-10-27.

## 90-day read and direction switch (2026-10-21)

Asked by the owner after the third live AAPL-call fill stopped out (live −$184
on 3 trades → breaker halted). Full data package, tables and the external
review brief live in `analysis/handoff/2026-10-21/`.

**Findings (paper, 7/24–10/21, 1,117 round-trips).**
- Hold exits +$24.5k on 800 trades, stop exits −$34.4k on 317 → net −$9.9k.
  "Hold exits are profitable" is survivorship: the stop column already holds
  every trade that fell 15%. The honest counterfactual is the stop study's
  **no stop** row.
- Stops realize −24.7% of notional on a 15% rule (median −22.5%): the check
  runs once per scan and the exit sells at the bid. ≈$40 per stop past the
  line, ≈$13k of the 90-day loss.
- Purgatory calls +$3.4k vs puts −$7.3k. Per-pair replay (new filters,
  after the deadline-cap fix below): purgatory calls 15% +$2,114 vs no-stop
  +$1,614 on 110 replayable trades; puts lose under every rule (15%
  −$2,412, no-stop −$3,837). The 15% rule is the best or within noise of
  the best on every slice.
- Longer holds are worse: hold study at 309 usable trades, 15 min −$3,534,
  30 min −$4,921 with more stops.
- The 10/9 widening to `vwap_reclaim,market_wave` lost −$6.0k in 8 sessions
  (26–27% fill win rate). Reverted to `STRATEGIES_TRADING=purgatory` 10/21.
- AAPL call: Aug +$1,278 (83%), Sep +$2,031 (71%), Oct −$379 (1/8, 4 stops).
  Paper and live agree it went cold the week it went live.
- MSTR call (purgatory): 43 fills +$1,178, 51% wr, 1 stop in 90 days; signal
  record 45 at 71% (Wilson .57). Pre-registered forward read (bar ≥ 10/7):
  n=13 of 15, 10W/2L/1F, Wilson .50, net_f15 +.46 / +.26, 12 fills +$607,
  top fill 36%. Clears every criterion except n. Re-read Fri 2026-10-23.

**Changes shipped.** PR #55 `GET /purgatory/stop-study?strategy=&ticker=&direction=`;
PR #56 `TRADING_DIRECTIONS` env (default `call,put`; `call` stops placing put
orders on paper and live while puts stay scored as signals), `?detail=1`
per-trade audit rows with a `disagree` flag, dashboard strategy/direction
selects on the stop-rule card.

**Replay defect found and fixed the same day (PRs #57, #58).** `detail=1`
showed the replay counting (a) the sample taken at the hold deadline as a
stop and (b) quotes recorded after the position had already closed, some
of them garbage (MSTR 4.60 → 0.73). Paths are now capped at the hold
deadline. Before the fix the replay claimed no-stop beat 15% on calls by
~$2.6k; after it, 15% is best. Corrected table:
`analysis/handoff/2026-10-21/REPLAY_RESULTS.md`. Lesson: read the
per-trade disagree rows before quoting any counterfactual.

**Not changed, on purpose.** The stop knob stays at 15%: after the fix it
is the best rule on every slice. Live stays halted by the breaker.
Recommended next setting (owner's call): `TRADING_DIRECTIONS=call`.

**External review (2026-10-22).** An independent quant review of the
handoff package reproduced every table and found three errors in the brief
(win-label definition, a six-row merge error in the headline table, stop
slippage pooled across the 30%→15% rule change) plus two ledger defects
now fixed in PR #59 (prior-close sizing → 15-lot fills; close-by-symbol
sharing one exit across overlapping entries). Files:
`analysis/handoff/2026-10-21/EXTERNAL_REVIEW_chatgpt_sol.md` and
`REVIEW_RESPONSE.md`.

**MSTR:call pre-registration, hardened 2026-10-22 (supersedes the 10/06
wording for this pair).** One read only, at the close of the first session
on which there are ≥ 15 honest `purgatory:MSTR:call` signals with bar_time
≥ 2026-10-07. Endpoint: fixed 15-minute, `f15 ≥ +0.05`; a missing `f15`
counts as a non-win and stays in the denominator. Pass requires Wilson
lower bound ≥ .45 on that endpoint, net_f15 mean and median > 0, ≥ 8 paper
fills positive at the 15-minute hold with the largest < 50% of the total,
and no fill held outside 14–16 minutes counted as a 15-minute fill. If it
fails, it fails; no re-reads, no substitute window or threshold. The
reviewer's stricter quote-ledger protocol (section 4 of the review) is the
proposed follow-on validation and is not adopted until the owner decides.

**MSTR:call pre-registered read — DONE 2026-10-23 (first session with n ≥ 15; no re-read).**
17 honest forward signals (bar ≥ 10/07). Hardened rule (fixed-15 endpoint,
missing f15 = non-win): 10/17 = 58.8%, Wilson lower .360 < .45 → **FAIL**.
net_f15 mean +.185 / median +.189 (16 observed) passed; trailing-2wk +.132
passed. Fills: 15, +$448, 8 positive, 2 stops, largest $220 = 49% of total
(passes <50% by $4); clean 14–16-min holds 9, 5 positive, +$436. Under the
original 10/06 wording (stored 30-min-best label) it would have passed:
13W/2L/2F, Wilson .527 — which is exactly the gap the 10/22 review flagged.
The four 10/23 signals were all stored "win"/"flat" with negative f15. Not
promotable under the binding rule. Any further test is the reviewer's
quote-ledger protocol, owner's decision.

**Hold-length study — pre-registered read DONE 2026-10-27.** 377 usable
paper trades platform-wide (gate 60): 15 min −$4,303 / 141 stops, 20 min
−$5,479 / 156, 25 min −$4,793 / 171, 30 min −$6,150 / 183, worst −$562 on
every row. No longer hold clears the rule (every one raises `stopped` and
loses more). **Decision: keep 15 minutes.** The AAPL-morning leg never
became readable (1 usable of 7: the sampler's ±5-min match rarely lands for
those entries). Study stays on as shadow data; no further reads scheduled.

**Week 10/19–10/23 retro (2026-10-27).** Paper −$4,406 on 235 (prior week
−$4,550 on 248). The two widened strategies were still trading until the
10/21 revert: vwap_reclaim −$1,397, market_wave −$2,053. Purgatory-only
since 10/22: 34 trades −$776; calls 24 trades 21% wr 17 stops −$1,044,
puts 10 trades +$268. October paper month −$8,827; all-time −$9,274. Live
halted at −$184. AAPL call auto-muted again. `TRADING_DIRECTIONS` still
`call,put`. Sizing fix held: zero entries above $750 since 10/22 (prior
week max $4,380). RSS 267 MB, scan 6 s.

**Week 11/2–11/6 retro (2026-11-08).** Paper −$2,844 on 98 (prior week
−$1,049 on 95; purgatory only, both weeks). 40 stops (41%) = −$3,651 at a
realized −20.8% mean on the 15% rule; 58 hold exits +$807 (50% wr). Realized
−$2,844 vs −$1,472 at mid → −$1,372 of spread drag (median entry spread 3.5%).
Calls −$1,971/50 (22% wr), puts −$873/48. Worst days Fri 11/6 −$1,419 (18 of
25 stopped) and Wed 11/4 −$901 (12 stops). No pair above +$120; AAPL call
0/4 −$299. Paper month Oct final −$10,347; Nov −$2,844 after 5 sessions;
all-time −$12,668. Live halted since 10/21 (−$184), no trades. Sizing cap
held (max debit $760). `TRADING_DIRECTIONS` still `call,put`. RSS 229 MB,
scan 6.8 s. Daily summary still reports 66% "wins" on the 30-min-best label
while fills ran 16% — the label gap noted 10/22 remains.

Swing book week 2: equity $8,687 (−13.1%) vs SPY −4.8% and equal-weight
universe −12.4% since 10/28. 11/2 rebalance sold QCOM @168.20 (−$172) and
INTC @64.04 (−$663), bought TSLA 5 @409.98 and IWM 7 @281.35. Fail-closed
hook fired once, Monday, no spurious Slack. Only AAPL and MSFT are eligible
for 11/9 → the rule sells TSLA/QQQ/IWM and sits ~60% cash. Read stays
2027-01-25.

**Entry execution A/B pre-registered 2026-11-08 (Task 2 of plan_2026-11-08).**
Hypothesis: market entries pay the spread (median 3.5%); a limit at the quote
mid, cancelled after one scan interval if unfilled, cuts execution drag
without selecting for falling contracts. Paper only; live stays market.
Knobs `ENTRY_ORDER_TYPE=limit_mid`, `ENTRY_LIMIT_TTL_S=45`. Baseline = the
market-order entries in the same `GET /purgatory/entry-study?days=` window
(leave the window long enough to include the last market-only sessions).
Read once, at ≥150 limit_mid entries or 10 sessions, whichever first.
Pass = (a) limit_mid `drag_per_trade` ≤ 0.6 × market `drag_per_trade`,
(b) `fill_rate_pct` ≥ 60, (c) `missed_hypothetical_per_entry` (what the
cancelled entries would have returned at the limit price, 15-min mid from
the hold-study path) ≤ limit_mid `at_mid_per_trade` + $10 — i.e. the
trades we miss are not systematically the good ones. Pass → `limit_mid`
becomes the paper default; a separate decision for live. Fail → back to
market, record why. Not a P&L test: at-mid P&L was still −$1,472 the week
this was designed, so the A/B can only narrow the loss.

**Stop slippage read 2026-11-08 (Task 3a).** 289 stops 10/05–11/06: realized
+4.2 pts past the 15% line = overshoot at the check +3.1 + half-spread +2.1
− fill residual 1.0 (paper fills beat the bid; live won't). The 4-min→1-min
scan change on 10/16 did NOT reduce overshoot (purgatory medians +1.7 → +2.7,
controlling for premium) — 31% of 1-min-era stops fell >20% inside one scan
and carry 75% of the overshoot dollars. Faster/native stops: NO-GO. Detail in
`analysis/research/stops/README.md`.

**Earnings join 2026-11-08 (Task 4).** Purgatory fills −5…−1 sessions before
a report: 65, −$2,002, 20% wins; reaction day 15, −$518. But 48/65 fall in the
10/22–11/06 selloff; session-matched vs other tickers the same days: −$25.8 vs
−$13.9 per trade, worse on 8/14 sessions, p≈0.4. Not separable from regime; no
filter installed; re-run after the Q4 season. `analysis/research/earnings/`.

**Post-earnings drift backtest 2026-11-08 (Task 5, rules frozen before the
run in `analysis/research/earnings/EARNINGS_DRIFT.md`).** S&P 100, z ≥ 2
reaction, buy next open, sell 10th close, 10 bps: n 1,104, +1.03%/trade net,
+0.38% over same-ticker random entries (t 2.22), hit 58.5% (Wilson 55.6%),
positive in 11/11 years, +0.96% ex-TSLA, watchlist +2.45%. PASS 5/5. Edge is
small and the level is mostly the names' own (survivorship) drift. Task 6 =
paper book pre-registration, on the owner's go.

**Five-week read 11/9–12/11 (2026-12-13).** Paper intraday −$3,641 on 301
fills (prior five weeks 10/5–11/6: −$5,461 on 418). Per fill −$12.1 vs
−$13.1 — the smaller loss is mostly 28% fewer fills (limit cancellations),
not a better trade. 135 stops −$11,328 at a realized −20.6% (15% rule,
unchanged); 166 hold exits +$7,687 (57% wins). At-mid −$2,348. Calls
−$3,069/113 (24% wins), puts −$572/188 (+$143 at mid) while SPY fell 8.7%
from 10/28: direction of the tape again, mirrored from Aug–Sep. Signal label
said "win" on 183 of the 301; 85 of those made money as fills. Nov −$4,565,
Dec to date −$1,920, all-time paper −$16,309 on 1,763. Live halted since
10/21, no live trades. By ET hour, two independent five-week windows agree
only on the afternoon: 14:00–16:00 was −$2,272/59 then −$1,385/56 (at mid
−$1,121 and −$1,109). 10:00 was positive at mid in both (+$2,263/166,
+$1,672/109) but only positive realized in the second; 12:00 flipped sign
(+$1,216/52 then −$1,040/32) and 11:00 lost in both but was flat at mid in
the first. Nothing adopted — a pre-registered afternoon cutoff is
the one candidate with out-of-window support.

**Entry execution A/B — pre-registered read DONE 2026-12-13: FAIL on (c).**
Read late (459 limit_mid entries / 24 sessions against a 150 / 10 trigger;
the first 10 sessions give the same answer on drag: −$5.54/trade).
(a) drag per trade −$4.30 vs market −$13.78 → 0.31×, PASS (≤0.6×).
(b) fill rate 65.6%, PASS (≥60). (c) the 158 cancelled entries would have
returned +$33.47 each at the limit price (15-min mid, no stop) against a
threshold of `at_mid_per_trade` + $10 = +$2.20 → FAIL by a wide margin. The
filled set's own no-stop replay is −$12.7/trade, so the gap is ~$46 per
entry: a limit at mid fills when the contract is coming back to us and
misses when it runs. Rough market-order counterfactual on the same 459
signals: filled trades ≈ $9.5 worse each (−$2.9k), missed trades ≈ +$18 each
after paying both half-spreads (+$2.9k) → about the same total. Limit entries
cut the spread bill and gave it back in selection. Registered consequence:
back to market (`ENTRY_ORDER_TYPE=market`, Render env — Paul's switch).
Caveats: the market baseline is 69 fills from 11/4–11/6, not concurrent; the
missed-trade figure has no stop and no exit spread. Task 2b (limit-at-mid
hold exits) is not proposed: the same selection problem applies on the way
out, and exit-side drag is now the larger piece (−$10.35/trade on holds).

**PEAD book defect found 2026-12-13.** `_maybe_run_pead` assigned
`_pead_exit_done_mem` without `global`, so the exit check raised
UnboundLocalError on every scan at/after 15:50 ET from the first session.
The scan loop caught it and only logged, so nothing surfaced. Effect: TGT
(bought 11/19 @167.00, due out 12/3) is still open; the on-rule exit was the
12/3 close 175.95 (+5.4%, +$107), it marks 164.30 on 12/11. Fixed with a
regression test that injects the clock (the old hook tests ran on a weekend
and never reached the branch); hook crashes now post one Slack warning a
day. Also: DE (reported 11/25 pre-market, z 2.41 on today's data) was never
flagged on 11/26 or 11/27 and the scan rows did not keep the evaluated
events, so the cause cannot be reconstructed — scan rows now store every
event with its reaction session, z and skip reason. Deviations are logged in
`PEAD_BOOK.md`. The suite itself had been crashing since mid-November
(stop-study fixtures with fixed October dates aged out of a 30-day window);
fixtures are now relative to today. 294 pass.

**Swing book at week 7 (2026-12-13).** Equity $8,344 (−16.6%) vs SPY −8.7%
and the universe equal-weight −20.4% since 10/28 (on 11/8: −13.1%, −4.8%,
−12.4%). The regime gate left it with two to four of five slots filled each
week (42% cash now), which is why it fell less than its universe after 11/8.
Read stays ≈ 2027-01-25.

**PEAD book pre-registered 2026-11-08** — see `PEAD_BOOK.md` (S&P 100 minus
the swing universe, z ≥ 2 reaction → buy next open, $2k slots × 5, sell 10th
close, paper stock; read at 50 closed trades or 2027-05-08).

**Swing book pre-registered 2026-10-27** — see `SWING_BOOK.md` (weekly
cloud regime + 12-week momentum, top 5 equal weight, paper stock, read after
13 weeks ≈ 2027-01-25). Backtest basis in
`analysis/research/ichimoku_bb/swing_momentum.py`.

---

# Supabase egress harness (`analysis/egress/`)

Why it exists: on 2026-12-27 the Supabase org (free plan, ~5 GB egress a month, shared with other
projects) went over quota and this app was the source. The scan loop was re-reading order rows with
their full `raw` several times a minute. The fix is in `main.py` (search "Supabase egress discipline");
this folder is how the before/after was measured and how to re-measure after any change to a
Supabase read in the scan loop or a polled endpoint.

- `fake_supabase.py` — in-memory PostgREST stand-in. Applies the filters, projections (`alias:col->key`),
  paging and `returning=minimal`, and records the JSON bytes each request would have returned, by
  table and calling function. No network, no credentials.
- `synth.py` — synthetic tables sized like production (≈5,000 order rows at ≈4 KB, ≈8,900 signals).
- `measure_egress.py` — replays one market day (450 one-minute scan passes with signals, fills,
  stops, limit entries, swing/PEAD hooks) plus dashboard page loads and polling, and prints the
  ranked per-call-site table.

```bash
.venv/bin/pip install time-machine        # dev-only, not in requirements.txt
.venv/bin/python analysis/egress/measure_egress.py                      # day + dashboard, ranked table
.venv/bin/python analysis/egress/measure_egress.py --entry market       # ENTRY_ORDER_TYPE=market instead of limit_mid
.venv/bin/python analysis/egress/measure_egress.py --root /path/to/other/checkout --json out.json
```

Proving a read change did not change behavior: run the same day on two checkouts with `--dump` and
compare the files — tables, every broker call in order, and the dashboard responses must be
byte-identical (set `DASH_SLOW_CACHE_TTL_S=0 LEADERBOARD_CACHE_TTL_S=0` on the new side so the
deliberately longer stats/leaderboard TTLs do not show up as a difference):

```bash
git archive main | tar -x -C /tmp/base
.venv/bin/python analysis/egress/measure_egress.py --root /tmp/base --scenario day --dump /tmp/base.json
DASH_SLOW_CACHE_TTL_S=0 LEADERBOARD_CACHE_TTL_S=0 .venv/bin/python analysis/egress/measure_egress.py --scenario day --dump /tmp/new.json
cmp /tmp/base.json /tmp/new.json
```

The live process counts the real thing: `GET /healthz?sb=1` returns requests, bytes as received on
the wire and decoded bytes since the process started, by table and calling function. The harness
numbers are uncompressed JSON; the meter shows whether the gateway compresses.

Unit tests for each narrowed read (same rows as the old read, same failure behavior): `test_egress.py`.
