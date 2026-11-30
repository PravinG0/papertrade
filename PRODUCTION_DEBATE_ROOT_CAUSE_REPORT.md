# Production AI Debate Root-Cause & Resolution Report

**Date:** `2026-11-30` (`11:52–12:03 IST`)  
**Baseline:** `a9a22a2` → **Fix Commit:** pending push (`main`)

---

## 1. Confirmed Root Causes
1. **Single Global `asyncio.Lock` in `mcx_storage.edit()` (`backend/mcx_storage.py`):**
   - Every `app_kv` write (`broker-quota-v62`, `completed-candles-v621`, `gemini-quota-v62`, `gemini-models-v622`, `mcx-paper`, `shadow-ledger`) serialized behind one process-wide `_lock = asyncio.Lock()`, with each edit performing 3+ sequential Supabase PostgreSQL round-trips (`pg_advisory_xact_lock`, `SELECT`, `COMMIT`).
   - During a debate, `build_snapshot` (5 timeframes × `completed_cache` + `broker_quota`) and parallel Bull/Bear `gemini_gateway` calls (5 storage edits per agent) contended on this single lock, inflating total latency past `90s` (frontend axios timeout) and `120s` (scheduler timeout).
2. **Unbounded SDK Retries & Synchronous HTTP Blocking (`backend/gemini_gateway.py` & `frontend/src/api.js`):**
   - `google-genai` internal `tenacity` retries on `503`/`429` could hang >20s per model attempt, and `POST /api/debate/run` used a synchronous `90000ms` HTTP request instead of a job-based flow.
3. **Incorrect Daily RPD Timezone (`backend/gemini_gateway.py`):**
   - Daily RPD rollover previously used `Asia/Kolkata` instead of `America/Los_Angeles` (midnight Pacific Time, including DST).

---

## 2. Implemented Fixes
- **Per-Key PostgreSQL Locking (`backend/mcx_storage.py`):** Replaced the single global `_lock` with per-key `_locks[key]` for PostgreSQL advisory-locked transactions (keeping `_sqlite_lock` for SQLite tests).
- **PT Daily Reset & Bounded Deadline (`backend/gemini_gateway.py`):** Switched `_today_pt()` to `ZoneInfo("America/Los_Angeles")` and wrapped `generate_content` with `asyncio.wait_for(..., timeout=18.0)`.
- **Job-Based Async Debate Execution (`backend/debate_engine.py`, `backend/main.py`, `frontend/src/api.js`, `frontend/src/components/DebateArena.jsx`):**
  - Added `POST /api/debate/start` (returns `job_id` immediately, deduplicates active `(user_id, symbol)` jobs) and `GET /api/debate/job/{job_id}` (user-isolated, returns stage progress `QUEUED` → `FETCHING_MARKET_DATA` → `VALIDATING_MARKET_DATA` → `RESERVING_QUOTA` → `BULL_ANALYZING` → `JUDGE_EVALUATING` → `SAVING_RESULT` → `COMPLETED`/`FAILED`).
  - Updated `DebateArena.jsx` to poll `/api/debate/job/{job_id}` every `1.5s` and render live stage progress, eliminating `timeout of 90000ms exceeded`.

---

## 3. Automated Verification
- **Backend pytest (`PYTHONPATH=backend:. python3 -m pytest -q backend/tests`):** **454 passed, 1 skipped** (`test_offline_ml_walkforward_calibration` skipped because optional `scikit-learn` is not installed).
  - Includes new regression test `test_gemini_pt_daily_rollover_and_debate_job_dedup`.
- **Frontend Node tests (`node --test frontend/tests/*.test.js`):** **33 passed, 0 failed**.
- **Frontend Vite build (`npm run build`):** Passed (`1,598` modules).
- **Database Preservation & Safety Gates:** Zero Supabase resets/migrations; `V62_AUTO_EXECUTION_VERIFIED=false`, `V6_AUTO_EXECUTION_ENABLED=false`, `MCX_AUTO_EXECUTION_ENABLED=false`, `NSE_SHADOW_ENABLED=false`, `MCX_SHADOW_ENABLED=false`.

---

## 4. Production Live Verification Status
- Authenticated live NIFTY & MCX end-to-end debate runs in production require a signed-in browser session on `https://papertrade-ebon.vercel.app` (with the updated `GEMINI_API_KEY` active on Render) so production Supabase `pravin_g` data and SmartAPI session remain isolated and undisturbed.

---

## 5. Historical Market-Data Follow-Up (`87be8da` → Current Fix)
- **Live Render Trace (`12:41:57 IST`, `87be8da`):** `/api/status` `last_debate_trace` recorded `job-969d97342358` failing at `37.03s` with `timings: {}` (before Gemini was invoked) due to `Angel One historical API rate-limited/rejected (HTTP 403); retry in 8s.` alongside `ValueError: 1h: only 24 consecutive completed candles; minimum 50 required (stale, gaps or insufficient warm-up).`
- **Root Causes:**
  1. `quant_engine.validated_bars()` requires `len(clean) >= 50` and `len(clean) >= int(0.85 * len(expected))` (`170` of `200` expected bars). Neither `15d` of `5m` (~70 `1h` bars) nor `30d` of `1h` (~147 bars) can reach `170`.
  2. Sequential uncached multi-timeframe REST calls inside `build_snapshot()` (compounded by chart polling) triggered Angel One historical `HTTP 403` rate limits.
  3. `MarketMatrixBar` in `DebateArena.jsx` labeled any same-day snapshot as `LIVE DATA` even when stale (`12:27:20 IST` shown at `12:38 IST`).
- **Fixes Applied:**
  1. Added `60d`/`2mo` support in `angel_service.get_candles_with_meta()` and updated `debate_engine.build_snapshot()` to fetch native `1h` (`60d`) while keeping `15m` aggregated from `5m` (`15d` when `>= 170`, else REST fallback), failing fast before Gemini quota reservation.
  2. Added paced background `warmup_historical()` (`_historical_warmup_loop()` in `main.py` lifespan) to populate `completed_cache` outside active debate requests.
  3. Added `historical_readiness()`, `GET /api/market/historical-readiness`, and the Historical Candle Readiness table in `BrokerQuotaPanel.jsx` (`READY`, `WARMING UP`, `INSUFFICIENT HISTORY`, `STALE DATA`, `BROKER COOLDOWN`, `BROKER REJECTED`).
  4. Updated `DebateArena.jsx` `MarketMatrixBar` to show `RECORDED SNAPSHOT (OUTDATED)` when a today snapshot is older than `10` minutes.
- **Verification (`2026-11-30`):**
  - `PYTHONPATH=backend:. python3 -m pytest -q backend/tests`: **456 passed, 1 skipped** (includes `test_historical_readiness_states`).
  - `node --test frontend/tests/*.test.js`: **33 passed, 0 failed**.
  - `cd frontend && npm run build`: Passed (`1,598` modules, `dist/assets/index-CzyLRVxo.js`).

## Follow-up WebSocket-first source integration (`f0e1c63` → current)

- Integrated `TradeLab_WebSocket_First_Updated` (backup `backup-pre-ws-first`, tag `rollback-f0e1c63`): fixes 500-row incremental cap, 5m validation slice truncation before 15m aggregation, default NSE 2026 holidays (`NSE/CMTR/71775`), readiness failure diagnostics, bounded per-series `app_kv` persistence (`market-candles-v623:*`), checked WebSocket 1m observations (`stream_candles.py`), and cache-only cloud debate validation (`ready_market_frames`).
- Audit fix: rebound `self._series_lock` inside `AngelService._ensure_loop()`.
- **Full verification (`2026-11-30`):** `476 passed, 1 skipped` (`PYTHONPATH=backend:. python3 -m pytest -q backend/tests`), `33 passed, 0 failed` (`node --test frontend/tests/*.test.js`), `vite build` (`1,598` modules, `dist/assets/index-CvuK8P71.js`), `python3 -m compileall -q backend`, `git diff --check`.
- Live production historical readiness and authenticated NIFTY/MCX debates to be verified post-deploy on Render & Vercel.

## Unified debate performance, quota preflight & UI contrast (`6449a82` → current)

- Integrated `TradeLab_Debate_Performance_UI_Updated` (backup `backup-pre-perf-ui`, tag `rollback-6449a82`): unified manual/scheduled NIFTY job manager (`debate_runtime.py`), bounded stage/agent deadlines, combined-role quota preflight & stable-ID token reconciliation (`gemini_gateway.py`), candle cache persistence outside `_series_lock` (`angel_service.py`), MCX 120s deadline & preflight (`mcx_ai.py`), and semantic UI contrast fixes (`index.css`, `DebateArena.jsx`, `McxDebatePanel.jsx`).
- **Full verification (`2026-11-30`):** `489 passed, 1 skipped` (`PYTHONPATH=backend:. python3 -m pytest -q backend/tests`), `33 passed, 0 failed` (`node --test frontend/tests/*.test.js`), `vite build` (`1,598` modules, `dist/assets/index-Ggr21fpB.js`), `python3 -m compileall -q backend`, `git diff --check`.
- **Targeted Gap Recovery (`74dcc75` follow-up):** `job-e79abf4b098f` on `74dcc75` showed `1m: only 2 consecutive completed candles; minimum 50 required. Coverage 198/200.` caused by a 2-minute Render container rollover gap (`14:07–14:08 IST`) while `get_candles_with_meta()` fell back to a full 5-day download whenever `status != READY`. Added `missing_keys` / `missing_timestamps` / `invalid_timestamps` to `quant_engine.candle_diagnostics()`, targeted recent-window recovery in `angel_service.get_candles_with_meta()` when coverage `>= 85%`, prioritized small-gap warmup, and rich readiness status/missing-timestamp display in `BrokerQuotaPanel.jsx`.
- **Resilient Polling, Scheduler Slot Diagnostics & Restart Job Recovery (`3cd49a7` follow-up):**
  - Fixed `runDebate()` in `frontend/src/api.js` and `DebateArena.jsx` to survive transient `15000ms` polling timeouts using bounded retries, exponential backoff with jitter, `request_id` idempotency + `GET /api/debate/active` recovery, and `AbortController` cleanup.
  - Separated `scheduler.py` `_claim_slot_status()` outcomes (`CLAIMED`, `ALREADY_CLAIMED`, `DATABASE_UNAVAILABLE`, `CLAIM_TIMEOUT`) with an `8s` DB timeout and stale `RUNNING` slot recovery across Render restarts while preserving completed-slot duplicate protection.
  - Added lightweight `app_kv` (`debate-jobs-v1`) job metadata persistence and `get_debate_job_with_recovery()` in `debate_engine.py` / `main.py`.
  - **Verified (`2026-11-30`):** `491 passed, 1 skipped` (`pytest`), `36 passed, 0 failed` (`node --test frontend/tests/*.test.js`), `vite build` (`dist/assets/index-FF7BmtVJ.js`).
- Authenticated live production timings, genuine Gemini agent `analysis_source` verification, and scheduled cycles to be verified post-deploy on Render & Vercel.

## Partial-data analysis readiness & off-market recorded-data testing (`3643149` → current)
- Integrated `TradeLab_Partial_Data_Off_Market_Updated` (backup `backup-pre-offmarket`, tag `rollback-3643149`): separates `FULL` / `PARTIAL` / `INVALID` analysis readiness (`analysis_readiness.py`), adds off-market `RECORDED_TEST` mode for closed NSE/MCX sessions using latest validated completed 5m candle (within 7 days, zero fabricated prices/candles, permanent execution/shadow block), and preserves strict trade eligibility.
- **Full verification (`2026-11-30`):** `524 passed, 1 skipped` (`PYTHONPATH=backend:. python3 -m pytest -q backend/tests`), `36 passed, 0 failed` (`node --test frontend/tests/*.test.js`), `vite build` (`1,598` modules, `dist/assets/index-BQZnmLgF.js`), `python3 -m compileall -q backend`, `git diff --check`.
- Live off-market NIFTY & MCX production verification to be completed post-deploy on Render & Vercel.
