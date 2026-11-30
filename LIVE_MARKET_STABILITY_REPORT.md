# TradeLab Cloud V6.2.1 — Live Market Stability Report

**Baseline Commit:** `89a8de7` (`main`)  
**Session Date & Window Observed:** `2026-11-30` (`09:16–09:27 IST`, active NSE + MCX session)  
**Environment:** Production Render (`papertrade-1-uv24.onrender.com`) + Vercel (`papertrade-ebon.vercel.app`) + Supabase PostgreSQL (`is_postgres: true`), supplemented by isolated local verification (`sqlite+aiosqlite:////tmp/tradelab_v621_live_verify.db`, `CLOUD_PRODUCTION=false`, `BROKER_STREAM_ENABLED=false` to keep Render's production WebSocket undisturbed).

---

## 1. Automated Baseline (Pre-Live & Post-P0/P1 Fixes)
- **Backend pytest (`PYTHONPATH=backend:. python3 -m pytest -q backend/tests`):** `451 passed, 1 skipped` (`test_offline_ml_walkforward_calibration` skipped when optional `scikit-learn` is not installed).
- **Frontend Node tests (`node --test frontend/tests/*.test.js`):** `33 passed, 0 failed`.
- **Frontend production build (`npm run build`):** Passed (`1,598` modules).

---

## 1b. P0/P1 Production Bugs Identified & Fixed (`2026-11-30 09:30–09:50 IST`)
1. **P0 — Historical REST `Invalid Token` (`angel_service.py`):** SmartAPI returned `{"status": false, "errorcode": "", "message": "Invalid Token"}` without `AG8001`, and `authenticate(force_refresh=True)` was blocked by `_auth_cooldown`. Added `"invalid token"` / `"token"+"expired"` detection in `get_candles_with_meta()` and `fetch_quotes()` and reduced `force_refresh=True` guard to `10s` (still gated by `api_quota` `'auth'` bucket). Regression test: `test_historical_invalid_token_message_forces_auth_refresh`.
2. **P0 — Candlestick Chart Running Bar & Polling (`TradingChart.jsx`, `App.jsx`):** Added WebSocket `spotPrice`-driven running-bar updates (`candleSeriesRef.current.update`) with live `EMA20`/`EMA50`/`VWAP` recalculation and increased REST candle poll interval to `30s` live / `300s` closed.
3. **P0 — AI Debate `Slot already claimed` (`scheduler.py`):** Failed or timed-out debates previously left the interval slot claimed in `app_kv`, blocking retries until the next interval. Added `_release_slot()` on `TimeoutError`/`Exception`/`CancelledError`. Regression test: `test_scheduler_releases_slot_when_debate_fails`.
4. **P0 — Wallet Display Flash (`App.jsx`, `Header.jsx`):** Removed fake `₹10,00,000` / `₹0.00` initial state; Header now displays `—` until `/api/trading/state` loads.
5. **P1 — UI States (`DebateArena.jsx`, `OptionChain.jsx`, `App.jsx`):** Historical debates from prior dates now display `RECORDED LIVE` instead of `LIVE DATA`; `Auto-Execute Judge Trades` is forced unchecked & disabled when `v6_auto_execution_enabled === false`; removed Basket UI from `OptionChain.jsx`.

---

## 2. Live Production Render Observations (`09:16:38` → `09:26:54 IST`)

| Metric | `09:16:38 IST` | `09:17:29 IST` | `09:20:55 IST` | `09:26:54 IST` |
|---|---|---|---|---|
| `status` / `data_source` | `ONLINE` / `live` | `ONLINE` / `live` | `ONLINE` / `live` | `ONLINE` / `live` |
| `angel_one_connected` | `true` | `true` | `true` | `true` |
| `market_open` | `true` | `true` | `true` | `true` |
| `vix` | `15.76` | `15.71` | `15.69` | `15.72` |
| `broker_stream.connected` | `true` | `true` | `true` | `true` |
| `broker_stream.subscribed` | `46` | `44` | `44` | `44` |
| `broker_stream.ticks` | `22,561` | `26,001` | `40,291` | `64,856` |
| `last_tick_age_seconds` | `0.0s` | `0.03s` | `0.26s` | `0.03s` |
| `p95_transport_seconds` | `1.097s` | `1.233s` | `1.223s` | `1.131s` |
| `rest_requests` | `272` | `272` (+0) | `274` (+2) | `276` (+4 total) |
| `broker_stream.error` | `null` | `null` | `null` | `null` |
| `keep_alive.total_pings` | `56` (`HTTP 200`) | — | — | — |

- **WebSocket throughput:** `+42,295` ticks in `10m16s` (~68.7 ticks/sec) with only `+4` REST requests across the entire window.
- **Safety flags on Render:** `v6_auto_execution_enabled: false`, `allow_short_options: false`, `mcx_research_enabled: true`, `available_indices: ["NIFTY"]`.

---

## 3. Isolated Live Broker, Gemini & Paper-Accounting Verification
Executed against live Angel One SmartAPI & Gemini APIs with an isolated `/tmp` SQLite DB (production Supabase untouched):

1. **Angel One Auth & NIFTY Spot (`get_spot_indices`):** `auth_ok: true` (`0.483s`), `NIFTY` live LTP `25819.4` (`source: "live"`, `exch_ts: 2026-11-30T09:20:39+05:30`).
2. **NIFTY Option Chain (`get_option_chain`):** `data_source: "live"`, `spot_price: 25819.4`, `atm_strike: 25800`, `vix: 15.7`, `expiry: 2026-12-01` (`lot_size: 65` updated from scrip master), `11` rows in `1.294s`.
3. **MCX Crude Oil (`select_contracts` + `get_token_quotes`):** `session_open: true`, `selected_future: CRUDEOIL18DEC26FUT`, `future_ltp: 7839.0` (`exch_ts: 30-Nov-2026 09:20:39`), `392` options resolved in `0.962s`.
4. **Historical Candles & Quota Protection (`get_candles_with_meta`):**
   - `09:20:41 IST`: SmartAPI `POST /historical/v1/getCandleData` returned **`HTTP 403`** from the secondary local IP while Render held the active client session.
   - `angel_service` preserved `error_code: "HTTP_403"` (did not mask with `QuotaExceeded`), penalized `historical` quota (`cooldown_seconds: 14.04s`, `rate_errors: 1`), and returned `error_code: "RATE_LIMIT_COOLDOWN"` in `0.0s` on the immediate second call without hitting Angel One again.
   - Because local `getCandleData` was in cooldown, local `debate_engine.run_debate("NIFTY")` cleanly aborted with `"Angel One historical API cooldown active (6s remaining)."` without calling Gemini.
5. **Broker Quota Accounting (`broker_quota`):** `auth: 1/12 (60s)`, `quote: 3/55 (60s)`, `historical: 1/120 (60s), rate_errors: 1`.
6. **Manual Paper Order, Duplicate Exit & Wallet Accounting (isolated SQLite):**
   - `place_order` BUY `65` `NIFTY01DEC2625550CE @ ₹304.20` → `EXECUTED`.
   - `exit_position` @ `₹334.62` → `SUCCESS` (`realized_pnl: +1879.43`, `cash_balance: 982106.43`, `historical_balance_difference: 0.0`).
   - Duplicate `exit_position` on same `position_id` → `ERROR` (duplicate settlement prevented).
   - *Note:* Direct `PaperEngine.place_order()` calls do not check `request_id`; HTTP route idempotency is enforced at `POST /api/trading/order` and `POST /api/mcx/paper/order` in `backend/main.py` (verified in `test_v62_stability.py` and `test_v621_stability.py`).
7. **Gemini Gateway & Token Budget:**
   - First probe (`09:20:56 IST`): `gemini-3.8-flash` returned `503 UNAVAILABLE` (`This model is currently experiencing high demand`).
   - Failover probe (`09:21:35 IST`): `gemini-3.8-flash` succeeded (`Text: 'OK'`), `gemini_quota` recorded `86400s: 1/300` (the internal `google-genai` tenacity retry exceeded the `60s` rolling window before completion).

---

## 4. Database Preservation & Safety Gates
- **Production Supabase:** Zero writes, zero wallet resets, zero schema migrations, all existing records preserved.
- **Auto-execution & Shadow Trading:** Kept **disabled** (`V62_AUTO_EXECUTION_VERIFIED=false`, `V6_AUTO_EXECUTION_ENABLED=false`, `MCX_AUTO_EXECUTION_ENABLED=false`, `NSE_SHADOW_ENABLED=false`, `MCX_SHADOW_ENABLED=false`).

---

## 5. Remaining Limitations / Pending Live Checks
- **Authenticated browser E2E during live session:** Interactive UI clicks (manual NSE/MCX order placement via `OrderModal` / `McxResearch`, `BrokerQuotaPanel` live numbers, Bull/Bear/Judge UI debate run, and candlestick chart WS updates) require a signed-in browser session on `https://papertrade-ebon.vercel.app`.
- **Intraday square-off (`15:15 IST`) & post-NSE MCX session (`15:30–23:55 IST`):** Not yet reached during this `09:16–09:27 IST` window.
- **Render Free uptime:** Render Free instances can spin down on HTTP inactivity; `keep_alive` pings every 10m (`56` pings observed) mitigate spin-down but do not guarantee zero-downtime monitoring.
