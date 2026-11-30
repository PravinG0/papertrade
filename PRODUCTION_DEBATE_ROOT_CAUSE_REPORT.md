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
