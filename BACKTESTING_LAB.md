# TradeLab Backtesting Lab

The previously considered May–July period was rejected because the public spot series ended July 2 and June option expiries were missing. February–April is the most recent verified contiguous window from this source. Personal noncommercial source attribution: [thetrademarkk India Index & Options 1-minute OHLC](https://huggingface.co/datasets/thetrademarkk/india-index-options-1m), CC BY-NC 4.0, supplied as-is, option coverage partial. NSE archival sample comparisons do not certify each intraday price. The private normalized sample includes no historical executable quotes or AI decisions, and is not published.

Open **Backtesting Lab** from the terminal header or **/backtesting-lab**. This is a separate research-only page. It does not start the live terminal, Google sign-in, live market polling, brokerage requests, API routes, or a production wallet. All imported JSON, simulation state and results stay in the browser unless the operator explicitly downloads a file. The historical features previously removed from live trading remain removed.

## Data needed (February–April 2026)

The Lab starts **empty**, with no demo or estimated market prices. It requires licensed or operator-authorized historical NIFTY 50 spot candles **and exact NIFTY option contract observations**. A spot-only history or today's option chain is not enough. Do not substitute a current contract for an expired contract, interpolate missing premiums, or infer bid/ask and displayed quantity from OHLC. A source may provide genuine OHLCV/OI but not historical quotes and size; that data is accepted for coverage and clearly labeled research-direction/signal analysis. **Default signal-only data never displays simulated P&L/fills or produces an executable candidate.** The separately opted-in candle-estimated research mode below may report hypothetical candle-price P&L, never quote-backed/executable fills. Partial quote evidence is labeled as an observed subset and is ineligible for comparable candidate selection. No imported market data is committed or published with this release; no actual Gemini historical run has occurred. A private dataset may be imported with no decisions to preview real coverage and quote availability, but replay remains disabled until recorded decisions exist.

Each row is timestamped at the **completed five-minute bar close**, explicitly IST (+05:30), starting at 09:20 and ending at 15:30 on regular trading days. Spot bars, each exact contract's bars, and recorded decisions must be chronological; no duplicate timestamps within a series. Option quote observations must be genuinely observed at the indicated time. Quote timestamps in this format identify the actual same-time observation, not an interpolation or a later observation assigned to an earlier bar.

Input is one JSON file (the UI can also import the offline runner's output envelope containing the same dataset):

- `schema_version`: 1
- `provenance`: exactly `historical_exact_options`
- `source`: identify the real source/edition and coverage, and attest that recorded decisions were generated point-in-time without future information. The Lab checks internal consistency, not the provider's authenticity or the user's data license.
- `spot`: array of objects with `timestamp`, `open`, `high`, `low`, `close` and optional genuine `volume`.
- `contracts`: array with exact historical trading `symbol`, `expiry` (YYYY-MM-DD), `strike`, `option_type` (CE/PE), actual historical integer `lot_size`, and `bars` (timestamp/OHLC; optional genuine `volume`, `oi` / `open_interest`, `bid`, `ask`, `bid_qty`, `ask_qty` where available). Missing observations remain unknown.
- `decisions`: point-in-time records containing `timestamp` (spot evidence's close), `available_at` (when the decision was available, with +05:30), `variant_id`, `verdict` (BUY CE/BUY PE/NO_TRADE), exact `contract`, absolute premium `stop_loss`, `target`, optional `confidence`, `reasoning`, and `research_direction` for signal-only insights. Record NO_TRADE explicitly; omitted decisions are counted as missing, not no-trades. Hypothetical directional proposals are never real orders.

The in-page empty schema template contains no fabricated candles. The fixed study period is 2026-02-01 through 2026-04-30; the calendar expects 60 sessions (February 21, March 19, April 20), including the special NSE 1 February budget Sunday and excluding exchange holidays 3/26/31 March and 3/14 April (NSE F&O circulars FAOP71777 and FAOP72352). Actual imported dates and all 75 expected completed 5-minute closes per session are compared with this calendar. Entire omitted dates and missing bars mark stages incomplete/ineligible. Historical data import can be inspected before any AI replay; no fabricated decisions.

## Three chronological stages (original quote-backed mode)

1. **February — discovery / baseline:** assess predeclared variants on February only.
2. **March — comparison:** pick the comparable candidate with the highest March net P&L (then lower drawdown and deterministic identifier tie break); complete point-in-time decisions, resolved outcomes and trades in both earlier partitions are required. A missing, incomplete, signal-only, or inconclusive candidate blocks selection instead of manufacturing results.
3. **April — untouched holdout:** evaluate the frozen winner once only. Do not pick a new winner using April or tune a variant on its results. Reimporting a different dataset creates a new fingerprint; repeated holdout tuning invalidates the independence of the study.

Each stage uses a fresh research-only ₹5,000 wallet. One long option lot at a time; ₹2,000 maximum estimated all-in position cost, ₹700 conservative planned risk/daily gross-loss budget, 2% maximum spread, no negative research cash. At the next exact five-minute observation after a decision (and only after its availability time), a simulated BUY uses observed ask and one adverse ₹0.05 tick; a SELL uses observed bid and one adverse tick. Displayed quantity for the applicable side is required. No invented liquidity or partial or intrabar fills. Stops and targets are checked on observed five-minute bids; gaps in quotes or incomplete exit evidence are unresolved, not fabricated. Existing NIFTY paper trade-charge model is reproduced as an **estimate** with the currently coded April 2026 rates. A gap can lose more than planned. Real fills, exact exchange queue, profitability, and intrabar drawdown cannot be guaranteed. This isolated research wallet is intentionally cash-constrained and does not mirror live continuous-paper deficit accounting.

Results include separate stage/variant metrics: net P&L, trades, wins, fees, expectancy, profit factor, realized-equity drawdown, rejected/unresolved/missing decisions, and observed quote evidence. Browser worker progress can be paused at the last completed checkpoint; download the versioned result/checkpoint and reload the identical dataset to resume. No result promotes a strategy or changes the live Judge.

## Optional standalone runner

Run the local Node 24+ CLI from a checkout, with Python 3 available **only to parse source AST constants**. No live backend process, auth, DB, or broker is imported. Offline replay of existing point-in-time decisions can run without any API credentials:

```sh
node scripts/backtesting_lab.mjs --input /path/to/authorized-historical-with-decisions.json --output /path/to/local-result.json --checkpoint /path/to/local-replay-checkpoint.json
```

For future **operator-authorized** AI generation from explicit historical data without decisions, the isolated CLI can generate research hypotheses using the current source Bull/Bear/Judge system prompts and their default model roles (default Bull/Bear 3.1 Flash-Lite, Judge 3.5 Flash-Lite, source-only fingerprint). It constructs historical completed-bar EMA/RSI/ATR, available multi-timeframe aggregates, range and exact observed contracts. Missing 1m/VWAP/market-wide OI/PCR/VIX/Greeks are marked unavailable rather than fabricated. Genuine supplied option close/volume/OI and OI changes are explicitly described as a bounded observed contract subset, not executable prices or the whole-market PCR. It does not duplicate the live app's entire market snapshot, adaptive learning, or execution path. The explicitly versioned historical adapter requires Judge's recorded `verdict=NO_TRADE`; only its valid research_direction and exact supplied quote/stop/target become a hypothetical simulator proposal.

The optional runner must be deliberately invoked by the operator with their **own separately configured free-tier project and key file**, never the live PaperTrade key or automatic environment variables. Keep these outside the repository, and keep the key file private (mode 0600). It never prints the key or returns raw HTTP error payloads. Do not enable a billing plan. Historical inputs sent to the provider must be authorized for that use. No real provider request has been tested in this release.

Prepare a private quota configuration with actual measured values from the provider dashboard, not guessed example limits. Required fields:

- `isolated_project_confirmed`: true, and `free_tier_confirmed`: true (operator attestations, not a programmatic billing check).
- `measurement_source`: `manual_provider_quota`; `measured_at`: fresh timestamp within 30 minutes.
- `remaining_by_model` and `reserve_by_model`: integer available requests and protected reserve **for each current primary model**; reserve at least 1, measured remaining must cover reserve.
- `max_total_requests`: explicit 3–300 per invocation; `max_requests_per_minute`: explicit 1–12; actual remaining quota minus reserve may further restrict either model.
- `decision_latency_seconds`: explicit historical latency assumption, 1–299 seconds.
- `variants`: two to four predeclared objects, each `id` and `judge_advice` (at most 800 characters); one `baseline` must have empty advice. Advice may only describe research considerations, not change strategy/risk limits or bypass validation.

The runner never measures quota itself, never uses live credentials, rejects real requests weekdays 08:45–16:00 IST, counts each attempted role request, paces sequentially, uses only one Bull/Bear/Judge call per decision/variant, and has no fallback or retries. It reserves enough remaining requests for all three roles before starting a debate. A provider error or invalid response stops rather than inventing a decision. At clean quota boundaries it saves a local checkpoint; resume requires a newly measured provider allowance after the previous attempts. An interrupted request is marked pending and cannot automatically be retried. An exclusive checkpoint lock prevents duplicate concurrent workers. Operator-provided quota values are attestations; shared-provider consumption by unrelated jobs cannot be known, so use a separate project and reserve conservatively. In the original quote-backed mode, training variants are generated only for February and March before selecting the winner; only the frozen winner is generated for April. The separate estimated mode instead stops after a baseline-only February discovery and requires an explicit review/freeze before March. If comparison has no eligible winner, no April Gemini requests are made.

```sh
node scripts/backtesting_lab.mjs --generate-gemini --confirm-isolated-key \
  --input /path/to/authorized-historical.json \
  --config /path/to/measured-quota-and-variants.json \
  --key-file /path/to/private-isolated-lab-key.txt \
  --checkpoint /path/to/local-ai-job-checkpoint.json \
  --output /path/to/local-ai-result.json
```

This mode is not launched by the production website and never contacts Angel One. No background job or additional production quota requests were introduced. Stop if genuine data, permission, isolated quota, or safe market window is unavailable. The user must explicitly authorize any future real historical/provider run.

## Separate opt-in estimated candle-price mode (not executable)

The default quote-backed and signal-only modes remain unchanged. A historical input may explicitly declare `evaluation_mode: "CANDLE_ESTIMATE"` and `minute_volume_unit: "contracts_quantity"` to opt into a separate research estimate. Supply each known exact-expiry/strike/side contract's genuine chronological `minute_bars` arrays `[completed_IST_minute_close, open, high, low, close, recorded_traded_quantity]` alongside the completed five-minute decision-context bars. Never infer bid/ask, displayed size, OI, or absent minute observations. The current private sample uses source quantity corroborated by official NSE 16 March 2026 bhavcopy (235/235 matched full-day source quantities equal exchange lots × 65), and withholds unverified OI. Volume does not establish executable liquidity, depth or queue availability; using completed-minute volume is ex-post evidence, not known at that minute's open. Source is CC BY-NC 4.0, educational as-is; sample daily OHLC differs in some cases from official exchange values. No real performance, fill, or profitability claims.

Research entry uses the next **full observed minute open** not earlier than decision availability, plus adverse slippage of max(1%, ₹0.05) rounded against the research position; a missing minute or recorded quantity below one lot is unresolved. Exit checks genuine subsequent minute OHLC, stop first if stop and target both touched (intrabar ordering unknown), adverse actual open through the stop if gap, target price without favorable gap credit, time exit by 15:15, adverse slippage on exits and estimated charges. Missing/insufficient minute evidence where required invalidates the estimate; never jump a gap. A gap may exceed planned ₹700 risk. Price thresholds/estimates are not proof of a fill, and no separate quote/spread assumptions are fabricated. Research cash cap/one position and gross daily risk policy are preserved. Estimate metrics and winner are visibly CANDLE_ESTIMATED only; never compare or promote them as QUOTE_BASED.

The explicit estimated stage protocol differs from the original quote mode:

1. February baseline only (21 × 70 decisions × 3 roles = 4,410 requests). Complete/eligible discovery is exported for weakness and loss review, then stop. No March or April model calls.
2. Freeze newly reviewed improvement advice and compare baseline and predeclared candidate on March only (19 × 70 × 2 × 3 = 7,980 for one candidate). Comparison cannot begin without completed eligible discovery, an explicit review confirmation, and unchanged source/role configuration; the same exact data and February decisions are checked again. Changes to frozen candidate advice are prohibited after comparison starts.
3. Only the frozen eligible March winner is evaluated once in April (20 × 70 × 3 = 4,200). If comparison has no comparable candidate, stop with no April model calls.

Total 16,590 role requests for one candidate (11,060 combined Bull/Bear model, 5,530 Judge), before failures. This is an estimate of request count, not a measured remaining quota. Small explicit runs, measured per-model quota/reserve, no fallback or retries, and no live shared key remain required. Any discovery with unresolved/missing data or no eligible research trades is exported for review rather than silently progressing. Each stage starts a separate ₹5,000 research wallet and no result auto-promotes a live strategy.

For optional operator-authorized real provider generation from the same immutable dataset, use the existing isolated CLI command, and include in quota config `research_phase: "DISCOVERY"`, exactly one baseline variant with empty advice. It stops with a discovery-only result. Then a new fresh quota config with `research_phase: "COMPARE_HOLDOUT"`, `discovery_reviewed: true`, baseline plus one or more predeclared improvement candidates, the **same checkpoint**, unchanged latency/model/data and a fresh output filename. The candidate freeze is persisted before March calls. No live key, actual provider permission or billing is implied by this implementation; none were used in tests. For the large minute dataset the standalone runner is recommended: browser import max 100 MiB for explicit estimate mode (50 MiB strict original mode), and holding raw input plus parsed data can consume substantial memory. Private market data is never included in production or transmitted automatically.

## Verification

- Engine unit tests use **test-only** internal fixtures; production parser rejects synthetic provenance.
- Runner tests inject fake provider responses and assert request/quota behavior without remote calls.
- Frontend builds and tests must pass; backend regression uses the repository's test-only temporary SQLite fixture with broker and Gemini credentials disabled.
