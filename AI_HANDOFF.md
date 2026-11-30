# TradeLab Cloud V6.1 — AI Developer Handoff

**Current Revision:** TradeLab Cloud V6.1 (`TradeLab_Cloud_V6_1_MCX` merged onto `ec9dcc0`, backup tag `backup-pre-v6_1-ec9dcc0`), 27 November 2026.  
**Read alongside:** `MCX_V61_IMPLEMENTATION.md`, `FINAL_QA_REPORT.md`, `MCX_LIVE_TEST_REPORT.md`, `WEBSOCKET_TEST_REPORT.md`, `DATA_PRESERVATION_REPORT.md`, `DEPLOYMENT_REPORT.md`.

---

## 1. Cloud V6.1 Architecture & New Modules
- **MCX AI Debate & Independent Scheduler ([`backend/mcx_ai.py`](file:///home/pravin/Documents/Trading/papertrade/backend/mcx_ai.py)):**
  - Dedicated Bull/Bear/Judge Gemini prompts for `CRUDEOIL` futures options (no NIFTY/VIX assumptions, no heuristic fallback when Gemini fails).
  - Fixed `gemini_json` to try `gemini_candidate_models()[:3]`, strip optional markdown fences, and log model/exception details (verified live at `22:52 IST` failing over from `gemini-3.8-flash` `503`/`429` to `gemini-3.5-flash-lite` `200 OK`).
  - Independent `scheduler_loop` and `monitor_loop` running in FastAPI lifespan without interrupting or depending on NSE scheduler state.
  - Risk guardrails: configurable `max_daily_trades` (`0` = no count limit), max 1 open primary MCX position, stop risk `<= 0.25%` cash, daily realized loss limit `<= 1%`, 30m repeat-contract SL cooldown, 1h pause after 3 consecutive SL exits, 5m no-entry before close, expiry-day entry block.
- **MCX Transactional Storage ([`backend/mcx_storage.py`](file:///home/pravin/Documents/Trading/papertrade/backend/mcx_storage.py)):**
  - Uses existing `app_kv` (`AppKVModel`) with transaction-scoped PostgreSQL advisory locks (`pg_advisory_xact_lock`) and SQLite `BEGIN IMMEDIATE` for tests — zero DB schema migrations required.
- **MCX Market, Research & Isolated Paper Wallets ([`backend/mcx_market.py`](file:///home/pravin/Documents/Trading/papertrade/backend/mcx_market.py)):**
  - Primary MCX ledger (`mcx-paper:<uid>`), Champion research wallet (`mcx-champion:<uid>`), Challenger research wallet (`mcx-challenger:<uid>`), no 100-trade truncation, fresh ask for manual entry and fresh bid for square-off.
- **MCX 3-Tab UI ([`frontend/src/components/McxResearch.jsx`](file:///home/pravin/Documents/Trading/papertrade/frontend/src/components/McxResearch.jsx), [`frontend/src/components/McxDebatePanel.jsx`](file:///home/pravin/Documents/Trading/papertrade/frontend/src/components/McxDebatePanel.jsx)):**
  - Tabs: `Option Buy/Sell`, `Chat` (manual debate + persistent MCX Auto-Debate scheduler + Auto-Execute gate + Bull/Bear/Judge + Quant + memory/dates/reports), `History` (paged debate history + Champion/Challenger comparison).

## 2. Verification & Environment Configuration
- **Verified Safe Defaults:** Keep `MCX_AUTO_EXECUTION_ENABLED=false` and `V6_AUTO_EXECUTION_ENABLED=false` until live primary auto-fill tests pass.
- **Verified Live Render Config Values (ready for operator to set on Render when enabling MCX Auto-Debate / Shadow):**
  - `MCX_HISTORICAL_SESSIONS=2026-08-01/2026-11-01/09:00/23:30`
  - `MCX_OPTION_FUTURE_MAP={"2026-12-16":"CRUDEOIL18DEC26FUT","2027-01-15":"CRUDEOIL19JAN27FUT","2027-02-17":"CRUDEOIL19FEB27FUT"}`
  - `MCX_SPECIFICATIONS_VERIFIED=true`, `MCX_CALENDAR_VERIFIED=true`, `MCX_SHADOW_ENABLED=true` (while keeping `MCX_AUTO_EXECUTION_ENABLED=false`).
- **Remaining Limitations:** Render Free can sleep on HTTP inactivity (outbound WS does not prevent spin-down); `scikit-learn` optional for offline `research_ml.py`; live NSE session auto-execution validation pending next NSE open (`09:15–15:30 IST`).

---
## V6.2 Stability Merge (`backup-pre-v62` rollback checkpoint)
- **Merged V6.2 stability candidate** onto `main` while preserving all post-V6.1 production fixes (`3ee403e`, `bce2903`, `c47652c`, `bf279b9` after-hours closing prices).
- **Active instruments:** Restricted new NSE analysis/orders/replay/schedulers to `NIFTY` 50 (`MCX` remains `CRUDEOIL`). Removed `OI & Greeks`, `Strategy Payoff`, quick scalper, hardcoded-lot calculator, and portfolio reset from active UI; retained backend OI/Greeks for AI agents.
- **Safety & Quotas:** Added `api_quota.py` (`_broker_post` gateway + `/api/broker/quota` + `BrokerQuotaPanel.jsx`), `gemini_gateway.py`, `order_integrity.py` (request idempotency & audit), `risk_budget.py`, `CLOUD_PRODUCTION` DB/short-option/auto-execution gates (`V62_AUTO_EXECUTION_VERIFIED=false`).
- **Fixes during merge:** Fixed `HTTP_403` retry loop in `angel_service.py` so rate-limit penalties preserve `HTTP_403` instead of raising `QuotaExceeded`; updated `OptionChain.jsx` badge to show `Market Closed · Closing Prices` when `data_source === 'closed'`.
- **Verified offline tests:** `423 passed, 1 skipped` (`PYTHONPATH=backend:. python3 -m pytest -q backend/tests`), `28 passed` (`node --test frontend/tests/*.test.js`), `vite build` (`1,597` modules) passed.
- **Rollback:** `git checkout backup-pre-v62` (pre-V6.2 commit `bf279b9`). No production DB migrations or wallet resets applied.

---
## V6.2.1 Stability Merge (`backup-pre-v621` rollback checkpoint at `a7838c5`)
- **Merged V6.2.1 stability fixes** onto `main` (`a7838c5`), preserving `HTTP_403`/`HTTP_429` immediate break and `Market Closed · Closing Prices` display.
- **New modules & wiring:** `exit_monitor.py` & `mcx_exit_monitor.py` (tick-triggered durable exit intents), `completed_cache.py` (bounded completed historical candle cache in `app_kv`), `broker_stream.py` (observed candle reconciliation), `token_budget.py` & `/api/gemini/quota` (Gemini input-token reservations), `market_push.py` & `marketStream.js` (browser WS quote streaming with stale protection), manual NSE monetary risk controls, and MCX manual order idempotency.
- **Verified offline tests:** `447 passed, 1 skipped` (`PYTHONPATH=backend:. python3 -m pytest -q backend/tests`), `33 passed` (`node --test frontend/tests/*.test.js`), `vite build` (`1,598` modules) passed.
- **Resilient Polling, Scheduler Slot Diagnostics & Restart Job Recovery (post-`3cd49a7`):**
  - `frontend/src/api.js` (`runDebate`) & `DebateArena.jsx`: added bounded transient polling retries (`maxPollRetries=8`), exponential backoff with jitter, idempotent `request_id` submission + `GET /api/debate/active` recovery, `AbortController` cleanup, and explicit UI states (`Connecting to debate server...`, `Agents deliberating...`, `Temporarily reconnecting...`, `Recovering existing debate...`, `Debate completed`, `Debate failed`).
  - `backend/scheduler.py`: `_claim_slot_status` distinguishes `CLAIMED`, `ALREADY_CLAIMED`, `DATABASE_UNAVAILABLE`, and `CLAIM_TIMEOUT` with an `8.0s` DB timeout, marks completed slots `COMPLETED`, and safely reclaims stale `RUNNING` slots from restarted Render containers without permitting duplicate completed runs.
  - `backend/debate_engine.py` & `main.py`: persists lightweight job metadata in `app_kv` (`debate-jobs-v1`) so `GET /api/debate/job/{job_id}` recovers completed sessions or marks interrupted jobs cleanly across restarts.
  - **Verified full offline tests:** `491 passed, 1 skipped` (`PYTHONPATH=backend:. python3 -m pytest -q backend/tests`), `36 passed, 0 failed` (`node --test frontend/tests/*.test.js`), `vite build` (`1,598` modules, `dist/assets/index-FF7BmtVJ.js`) passed.
- **Safety gates:** `V62_AUTO_EXECUTION_VERIFIED=false`, `V6_AUTO_EXECUTION_ENABLED=false`, `MCX_AUTO_EXECUTION_ENABLED=false`, `NSE_SHADOW_ENABLED=false`, `MCX_SHADOW_ENABLED=false`. No production DB migrations or wallet resets applied.

---
## Gemini Multi-Model Routing, Per-Model Quotas & Circuit Breakers
- **Per-agent models (`config.py`):**
  - Bull & Bear: `gemini-3.1-flash-lite` (fallback `gemini-3.5-flash-lite`)
  - Judge & Daily Report: `gemini-3.5-flash-lite` (fallback `gemini-3.1-flash-lite`)
  - Advanced Review (`report_agent.py`): `gemini-3.8-flash` (fallback `gemini-3.5-flash-lite`)
- **Provisional per-model safety ceilings (`gemini_gateway.py`):**
  - `gemini-3.1-flash-lite` & `gemini-3.5-flash-lite`: `12 RPM`, `200,000 TPM`, `400 RPD`
  - `gemini-3.8-flash`: `4 RPM`, `200,000 TPM`, `15 RPD` (not a mandatory dependency for normal debates)
- **Resilience & Monitoring:** Persistent per-model RPM/TPM/RPD tracking in `app_kv` (`gemini-models-v622:*`), automatic `429`/`503`/timeout circuit breakers, pre-debate quota reservation (`check_debate_quota`), `10m` staggered MCX scheduler, and expanded Gemini monitoring table in `BrokerQuotaPanel.jsx` (`/api/gemini/quota`).
- **Verified offline tests:** `454 passed, 1 skipped` (`PYTHONPATH=backend:. python3 -m pytest -q backend/tests`), `33 passed` (`node --test frontend/tests/*.test.js`), `vite build` (`1,598` modules) passed.
- **Job-Based Async Debate & PT Quota Reset:**
  - Added `POST /api/debate/start` + `GET /api/debate/job/{job_id}` (`debate_engine.py`, `main.py`, `api.js`, `DebateArena.jsx`) to eliminate `90000ms` HTTP timeouts and display live stage progress (`FETCHING_MARKET_DATA`, `VALIDATING_MARKET_DATA`, `RESERVING_QUOTA`, `BULL_ANALYZING`, `JUDGE_EVALUATING`, `SAVING_RESULT`, `COMPLETED`).
  - Replaced global `mcx_storage._lock` with per-key asyncio locks for PostgreSQL (retaining `_sqlite_lock` for SQLite tests) to eliminate Supabase `app_kv` serialization bottlenecks across broker/Gemini/cache locks.
  - Switched Gemini daily RPD rollover to `America/Los_Angeles` (Pacific Time) and added an `18s` bounded deadline inside `gemini_gateway.generate()`. See `PRODUCTION_DEBATE_ROOT_CAUSE_REPORT.md`.
- **Historical Candle Warm-Up, `1h` `60d` Fix & Readiness Monitoring (post-`87be8da`):**
  - Isolated via Render `/api/status` `last_debate_trace` (`job-969d97342358`, `37.03s`, `timings: {}`): debate failed in `FETCHING_MARKET_DATA` (`HTTP 403`) before Gemini was invoked, and `1h` failed `validated_bars()` (`0.85 * 200 = 170` bars) because `15d` of `5m` (~70 `1h` bars) and `30d` of `1h` (~147 `1h` bars) cannot reach `170` bars.
  - Added `60d`/`2mo` support in `angel_service.get_candles_with_meta()` and updated `debate_engine.build_snapshot()` to fetch native `1h` (`60d`) while keeping `15m` aggregated from `5m` (`15d` when `>= 170`, else REST fallback), failing fast before Gemini quota reservation if any timeframe is unavailable.
  - Added paced background `warmup_historical()` (`_historical_warmup_loop()` in `main.py` lifespan), `GET /api/market/historical-readiness`, Historical Candle Readiness table in `BrokerQuotaPanel.jsx`, and `RECORDED SNAPSHOT (OUTDATED)` badge in `DebateArena.jsx` for today snapshots older than `10` minutes.
  - **Verified offline tests:** `456 passed, 1 skipped` (`PYTHONPATH=backend:. python3 -m pytest -q backend/tests`), `33 passed` (`node --test frontend/tests/*.test.js`), `vite build` (`1,598` modules) passed.

## WebSocket-first cache update (integrated & verified offline, based on `f0e1c63`)

- Backup branch `backup-pre-ws-first` and rollback tag `rollback-f0e1c63` created at `f0e1c63`.
- Integrated `TradeLab_WebSocket_First_Updated` (`stream_candles.py`, `completed_cache.py` `series_storage_key`/`merge_series`/`load_series`/`save_series`, `session_calendar.py` NSE 2026 holiday list, `quant_engine.py` `candle_diagnostics`, `angel_service.py` cache-only `ready_market_frames` + `refresh_market_cache` + `warmup_historical` + `historical_readiness` + bounded 403/429 exponential cooldown, `debate_engine.py`/`mcx_ai.py`/`scheduler.py` cache-only readiness, `BrokerQuotaPanel.jsx`, `DebateArena.jsx`).
- Audit fix: rebound `self._series_lock = asyncio.Lock()` inside `AngelService._ensure_loop()`.
- **Verified full offline tests:** `476 passed, 1 skipped` (`PYTHONPATH=backend:. python3 -m pytest -q backend/tests`, including 20 new tests in `test_websocket_first_cache.py`), `33 passed, 0 failed` (`node --test frontend/tests/*.test.js`), `vite build` (`1,598` modules, `dist/assets/index-CvuK8P71.js`) passed.
- **Resilient Polling, Scheduler Slot Diagnostics & Restart Job Recovery (post-`3cd49a7`):**
  - `frontend/src/api.js` (`runDebate`) & `DebateArena.jsx`: added bounded transient polling retries (`maxPollRetries=8`), exponential backoff with jitter, idempotent `request_id` submission + `GET /api/debate/active` recovery, `AbortController` cleanup, and explicit UI states (`Connecting to debate server...`, `Agents deliberating...`, `Temporarily reconnecting...`, `Recovering existing debate...`, `Debate completed`, `Debate failed`).
  - `backend/scheduler.py`: `_claim_slot_status` distinguishes `CLAIMED`, `ALREADY_CLAIMED`, `DATABASE_UNAVAILABLE`, and `CLAIM_TIMEOUT` with an `8.0s` DB timeout, marks completed slots `COMPLETED`, and safely reclaims stale `RUNNING` slots from restarted Render containers without permitting duplicate completed runs.
  - `backend/debate_engine.py` & `main.py`: persists lightweight job metadata in `app_kv` (`debate-jobs-v1`) so `GET /api/debate/job/{job_id}` recovers completed sessions or marks interrupted jobs cleanly across restarts.
  - **Verified full offline tests:** `491 passed, 1 skipped` (`PYTHONPATH=backend:. python3 -m pytest -q backend/tests`), `36 passed, 0 failed` (`node --test frontend/tests/*.test.js`), `vite build` (`1,598` modules, `dist/assets/index-FF7BmtVJ.js`) passed.
- **Safety gates:** `V62_AUTO_EXECUTION_VERIFIED=false`, `V6_AUTO_EXECUTION_ENABLED=false`, `MCX_AUTO_EXECUTION_ENABLED=false`, `NSE_SHADOW_ENABLED=false`, `MCX_SHADOW_ENABLED=false`.

## Unified debate execution, quota preflight, cache-lock & UI contrast (`6449a82` → current)

- Backup branch `backup-pre-perf-ui` and rollback tag `rollback-6449a82` created at `6449a82`.
- Integrated `TradeLab_Debate_Performance_UI_Updated` (`debate_runtime.py`, shared NIFTY manual/scheduled job manager, bounded per-stage/per-agent deadlines, combined-role quota preflight & stable-ID token reconciliation in `gemini_gateway.py`, compact agent prompts/caps, snapshot-then-persist outside `_series_lock` in `angel_service.py`, MCX shared `run` preflight & 120s deadline, and semantic/contrast fixes in `index.css`, `DebateArena.jsx`, `McxDebatePanel.jsx`, `BrokerQuotaPanel.jsx`, `App.jsx`).
- **Verified full offline tests:** `489 passed, 1 skipped` (`PYTHONPATH=backend:. python3 -m pytest -q backend/tests`, including targeted gap recovery & diagnostics tests in `test_websocket_first_cache.py`), `33 passed, 0 failed` (`node --test frontend/tests/*.test.js`), `vite build` (`1,598` modules, `dist/assets/index-Ggr21fpB.js`) passed.
- **Targeted Gap Recovery & Rich Readiness Diagnostics (post-`74dcc75`):**
  - `candle_diagnostics` (`quant_engine.py`) now returns `missing_keys`, `missing_timestamps`, and `invalid_timestamps`.
  - `get_candles_with_meta` (`angel_service.py`) requests only the targeted missing recent window (with small overlap) instead of re-downloading 5 full days when cache coverage is `>= 85%` (e.g. `198/200` after a Render rollover gap).
  - `warmup_historical` prioritizes small recent gaps (`0 < missing <= 15`), and `historical_readiness` / `BrokerQuotaPanel.jsx` distinguish `RECOVERY IN PROGRESS`, `MISSING RECENT CANDLE`, `INVALID CANDLE`, `STALE DATA`, `BROKER COOLDOWN`, and `INSUFFICIENT HISTORY`, displaying exact `missing_timestamps`.
- **Resilient Polling, Scheduler Slot Diagnostics & Restart Job Recovery (post-`3cd49a7`):**
  - `frontend/src/api.js` (`runDebate`) & `DebateArena.jsx`: added bounded transient polling retries (`maxPollRetries=8`), exponential backoff with jitter, idempotent `request_id` submission + `GET /api/debate/active` recovery, `AbortController` cleanup, and explicit UI states (`Connecting to debate server...`, `Agents deliberating...`, `Temporarily reconnecting...`, `Recovering existing debate...`, `Debate completed`, `Debate failed`).
  - `backend/scheduler.py`: `_claim_slot_status` distinguishes `CLAIMED`, `ALREADY_CLAIMED`, `DATABASE_UNAVAILABLE`, and `CLAIM_TIMEOUT` with an `8.0s` DB timeout, marks completed slots `COMPLETED`, and safely reclaims stale `RUNNING` slots from restarted Render containers without permitting duplicate completed runs.
  - `backend/debate_engine.py` & `main.py`: persists lightweight job metadata in `app_kv` (`debate-jobs-v1`) so `GET /api/debate/job/{job_id}` recovers completed sessions or marks interrupted jobs cleanly across restarts.
  - **Verified full offline tests:** `491 passed, 1 skipped` (`PYTHONPATH=backend:. python3 -m pytest -q backend/tests`), `36 passed, 0 failed` (`node --test frontend/tests/*.test.js`), `vite build` (`1,598` modules, `dist/assets/index-FF7BmtVJ.js`) passed.
- **Safety gates:** `V62_AUTO_EXECUTION_VERIFIED=false`, `V6_AUTO_EXECUTION_ENABLED=false`, `MCX_AUTO_EXECUTION_ENABLED=false`, `NSE_SHADOW_ENABLED=false`, `MCX_SHADOW_ENABLED=false`.

## Partial-data analysis readiness (local patch on 3643149)
See `PARTIAL_DATA_ANALYSIS_REPORT.md`. The existing strict validator is retained for execution; cloud NIFTY/MCX can produce analysis-only debates with a reliable 5m and at least one reliable 15m/1h frame. Unavailable frames remain UNKNOWN and partial results persist a permanent execution block; no shadow/auto execution or AI-derived manual order is permitted. Grace windows are analysis-only. Full integration and authenticated production testing remain pending. Keep execution flags disabled.

## Off-market recorded-data testing (extension to partial-data patch)
- NIFTY cloud manual debate uses the latest recorded completed 5m candle when the NSE session is closed; the existing Market hours only toggle can be unchecked for a short scheduled test. MCX manual debate uses its own exact futures-contract cache when its session is closed/unverified. MCX scheduling remains session-gated.
- Recorded test metadata: `data_status=recorded_test`, `data_quality.mode=RECORDED_TEST`, `analysis_only=true`, `recorded_as_of=<actual completed bar end>`, `spot_fresh=false`, `session_active=false`. No live quote/option-chain request for recorded NIFTY; no live MCX quote request. Instrument discovery and background historical recovery may still run. Unknown option prices, OI and VIX are not invented. All three agents remain mandatory and all execution/shadow routes remain blocked.
- The recorded path requires a usable 5m series and at least one broader intraday series; no fabricated data. Latest recorded candle must be within seven days (conservative testing limit), and actual data cutoff is disclosed. Live-session analysis and strict execution gates are unchanged. Stop off-hours scheduler testing after a few cycles to conserve quota.
- **Regression evidence (integrated onto `3643149`, backup `backup-pre-offmarket`, tag `rollback-3643149`):** `524 passed, 1 skipped` (`PYTHONPATH=backend:. python3 -m pytest -q backend/tests`, including `test_analysis_readiness.py`, `test_recorded_market_analysis.py`, `test_v5_debate_integration.py`, `test_mcx_v61.py`), `36 passed, 0 failed` (`node --test frontend/tests/*.test.js`), `vite build` (`1,598` modules, `dist/assets/index-BQZnmLgF.js`) passed. Live off-market production verification pending post-deploy on Render & Vercel.
