"""
Angel One SmartAPI Client and Market Data Service.

Provides:
- Native SmartAPI authentication with dynamic TOTP login (`pyotp`).
- Real-time batch quote fetching (/market/v1/quote/ with mode FULL).
- Historical candlestick fetching (/historical/v1/getCandleData) for 1m, 5m, 15m, 1D.
- Full TradeLab option chain generator with Black-Scholes Greeks, PCR, and Max Pain.
- Asynchronous Scrip Master resolution and high-fidelity fallback generators.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import random
import time
from datetime import date, datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx

from config import INDEX_CONFIG, get_session_bounds, is_trading_day, normalize_index_symbol, settings
from broker_stream import BrokerStream, fresh as fresh_stream_quote
from api_quota import (broker_quota, retry_after, QuotaExceeded,
                       response_classification, safe_request_id, DENIAL_CLASSES)
from config import ACTIVE_INDEX_SYMBOLS
from mcx_market import configured_mcx_bounds
from mcx_pause import allow_rest_exchange, filter_quote_exchanges, McxRestPaused
from greeks import BlackScholesEngine, calculate_max_pain, calculate_pcr
from scrip_master import Contract, scrip_master

logger = logging.getLogger("angel_service")
logging.basicConfig(level=logging.INFO)

IST = ZoneInfo("Asia/Kolkata")

# Angel One Interval translation
INTERVAL_MAP: dict[str, str] = {
    "1m": "ONE_MINUTE",
    "3m": "THREE_MINUTE",
    "5m": "FIVE_MINUTE",
    "10m": "TEN_MINUTE",
    "15m": "FIFTEEN_MINUTE",
    "30m": "THIRTY_MINUTE",
    "1h": "ONE_HOUR",
    "60m": "ONE_HOUR",
    "1d": "ONE_DAY",
    "1D": "ONE_DAY",
}


class AngelService:
    """Service interfacing with Angel One SmartAPI with fallback and caching."""

    _instance: Optional[AngelService] = None

    def __init__(self) -> None:
        self.api_key = settings.ANGEL_API_KEY
        self.client_code = settings.ANGEL_CLIENT_CODE
        self.pin = settings.ANGEL_PIN
        self.totp_secret = settings.ANGEL_TOTP_SECRET

        self._jwt_token: Optional[str] = None
        self._refresh_token: Optional[str] = None
        self._feed_token: Optional[str] = None
        self._token_expiry_epoch: float = 0.0
        self._auth_lock = asyncio.Lock()
        self._last_auth_attempt: float = 0.0
        self._auth_cooldown: float = 5.0

        self._client: Optional[httpx.AsyncClient] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

        # In-memory caches
        self._candle_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._completed_candles = {}
        self._series_restored = set()
        self._series_lock = asyncio.Lock()
        self._series_dirty = set()
        self._series_persisted = {}
        self._series_saving = set()
        self._series_backfill_attempts = {}
        self._series_updated = {}
        self._series_broker_fetched = {}
        self._requested_futures = {}
        self._mcx_active_futures = {}
        self._last_valid_candles: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._quote_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._spot_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._scrip_master: dict[str, Any] = {}
        self._scrip_download_task: Optional[asyncio.Task] = None

        # Historical candle rate-limiting, deduplication, and cooldown state
        self._candle_lock = asyncio.Lock()
        self._last_candle_ts: float = 0.0
        self._candle_min_interval: float = 2.0
        self._candle_cooldown_until: float = 0.0
        self._candle_cooldown_reason = "rate_limit"
        # Exact MCX 1m slots only; transient local empty-result cooldown.
        self._mcx_minute_retry_after: dict[tuple[str,int],float] = {}
        self._candle_inflight: dict[str, asyncio.Task] = {}

        # Live-quote plumbing (SmartAPI allows ~1 quote request / second)
        self._quote_lock = asyncio.Lock()
        self._last_quote_ts: float = 0.0
        self._tok_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._last_live_ok: float = 0.0
        self._oi_baseline: dict[str, tuple[str, float]] = {}
        self.vix: Optional[float] = None
        # tokens somebody asked for recently: token -> (exchange, last_requested_epoch)
        self._watch: dict[str, tuple[str, float]] = {}
        self._refresher: Optional[asyncio.Task] = None
        self.stream = BrokerStream(self, settings.BROKER_STREAM_ENABLED, settings.BROKER_STREAM_MAX_SUBSCRIPTIONS)
        # Register the NIFTY candle accumulator before any subscription can
        # receive ticks. Startup warmup deliberately waits before restoring
        # history; that must not make us discard an otherwise complete minute.
        # Tracking only registers an observation key, not a network request.
        nifty = INDEX_CONFIG["NIFTY"]
        self.stream.completed_observations.track((nifty["exchange"], str(nifty["token"])))
        self._rest_quote_cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
        self._fallback_lock = asyncio.Lock()
        self._quote_cooldown_until = 0.0
        self._rest_requests = 0
        self._rest_attempts = {}
        self.quota, self.quota_key = broker_quota(self.client_code, settings.CLOUD_PRODUCTION)

    @classmethod
    def get_instance(cls) -> AngelService:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def is_configured(self) -> bool:
        """Verify whether all required credentials are present."""
        return bool(
            self.api_key
            and self.client_code
            and self.pin
            and self.totp_secret
        )

    def _ensure_loop(self) -> None:
        """Bind HTTP client to active running event loop."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._loop != loop:
            self._loop = loop
            self._auth_lock = asyncio.Lock()
            self._candle_lock = asyncio.Lock()
            self._quote_lock = asyncio.Lock()
            self._fallback_lock = asyncio.Lock()
            self._series_lock = asyncio.Lock()
            self._series_saving = set()
            self._candle_inflight = {}
            if self._client is not None and not self._client.is_closed:
                self._client = None

    async def get_http_client(self) -> httpx.AsyncClient:
        """Acquire an active AsyncClient."""
        self._ensure_loop()
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=10.0)
        return self._client

    async def _broker_post(self, url, *, json, headers, priority=False, pre_send=None):
        bucket = ('auth' if 'loginByPassword' in url else
                  'historical' if 'getCandleData' in url else 'quote')
        if bucket == 'historical' and not allow_rest_exchange(json.get('exchange')):
            raise McxRestPaused('MCX historical REST paused for NIFTY-only test')
        if bucket == 'quote' and 'exchangeTokens' in json:
            exchanges=filter_quote_exchanges(json['exchangeTokens'])
            if not exchanges: raise McxRestPaused('MCX quote REST paused for NIFTY-only test')
            json={**json,'exchangeTokens':exchanges}
        await self.quota.acquire(bucket, priority=priority)
        client = await self.get_http_client()
        # Historical NIFTY preflight is rechecked after any quota/storage
        # await. A cancelled reservation is conservatively retained; no
        # request or broker-attempt log is produced on cancellation.
        if pre_send is not None and not pre_send():
            return None
        started = time.time()
        if bucket == "quote":
            self._rest_requests += 1
        try:
            response = await client.post(url, json=json, headers=headers)
        except Exception:
            logger.warning("ANGEL_REST_ATTEMPT category=%s request_at=%.6f status=network_error classification=transport_error",
                           bucket, started)
            raise
        classification, code = response_classification(response)
        retry = retry_after(response.headers, default=0)
        has_retry = bool(response.headers.get("Retry-After") or response.headers.get("retry-after"))
        logger.info("ANGEL_REST_ATTEMPT category=%s request_at=%.6f status=%d classification=%s broker_code=%s retry_after_seconds=%s request_id_prefix=%s",
                    bucket, started, response.status_code, classification, code or "-",
                    str(round(retry, 1)) if has_retry and retry else "-", safe_request_id(response.headers) or "-")
        if bucket != "historical" and classification in DENIAL_CLASSES:
            until, _ = await self.quota.penalize(bucket, retry_after(response.headers),
                                                  reason=classification, adaptive=True)
            if bucket == "quote":
                self._quote_cooldown_until=max(self._quote_cooldown_until,until)
        return response

    def _historical_cooldown_code(self):
        return "BROKER_FORBIDDEN_COOLDOWN" if self._candle_cooldown_reason.startswith("forbidden_") else "RATE_LIMIT_COOLDOWN"

    def _historical_cooldown_message(self):
        return (f"Angel One historical API hold ({self._candle_cooldown_reason}; "
                f"{max(0,math.ceil(self._candle_cooldown_until-time.time()))}s remaining).")

    async def _hold_historical(self, response, classification):
        # Mirror locally before durable write. If persistence fails the local
        # hold still prevents a retry storm and quota acquisition fails closed.
        minimum=max(retry_after(response.headers),300. if classification.startswith("forbidden_") else 15.)
        self._candle_cooldown_until=max(self._candle_cooldown_until,time.time()+minimum)
        self._candle_cooldown_reason=classification
        until, reason=await self.quota.penalize("historical",minimum,reason=classification,adaptive=True)
        if until >= self._candle_cooldown_until:
            self._candle_cooldown_reason=reason
        self._candle_cooldown_until=max(self._candle_cooldown_until,until)

    async def quota_status(self):
        if settings.CLOUD_PRODUCTION:
            from mcx_storage import read
            return self.quota.summary(await read(self.quota_key, dict))
        return self.quota.summary(self.quota.state)

    async def close(self) -> None:
        """Cleanly close streaming and underlying HTTP client."""
        await self.stream.close()
        if self._refresher:
            self._refresher.cancel()
            await asyncio.gather(self._refresher, return_exceptions=True)
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    def _base_headers(self) -> dict[str, str]:
        """Generate base SmartAPI request headers."""
        return {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-UserType": "USER",
            "X-SourceID": "WEB",
            "X-ClientLocalIP": "127.0.0.1",
            "X-ClientPublicIP": "157.51.15.74",
            "X-MACAddress": "fe80::216e:6507:4b83:3797",
            "X-PrivateKey": self.api_key,
        }

    async def authenticate(self, force_refresh: bool = False) -> bool:
        """Authenticate with Angel One SmartAPI using TOTP."""
        if not self.is_configured():
            logger.warning("Angel One credentials are missing or incomplete in config.")
            return False

        self._ensure_loop()
        async with self._auth_lock:
            now = time.time()
            if not force_refresh and self._jwt_token and now < self._token_expiry_epoch:
                return True

            cooldown = 10.0 if force_refresh else self._auth_cooldown
            if now - self._last_auth_attempt < cooldown:
                logger.debug("Authentication cooldown active, skipping attempt.")
                return bool(self._jwt_token and now < self._token_expiry_epoch)

            self._last_auth_attempt = now

            try:
                import pyotp  # required for live authentication, not offline market-data validation
                totp_code = pyotp.TOTP(self.totp_secret).now()
                payload = {
                    "clientcode": self.client_code,
                    "password": self.pin,
                    "totp": totp_code,
                }
                client = await self.get_http_client()
                resp = await self._broker_post(
                    "https://apiconnect.angelone.in/rest/auth/angelbroking/user/v1/loginByPassword",
                    json=payload,
                    headers=self._base_headers(),
                )

                if resp.status_code != 200:
                    logger.warning("Angel One login returned HTTP %s", resp.status_code)
                    return False

                data = resp.json()
                if data.get("status") is True:
                    token_data = data.get("data", {})
                    self._jwt_token = token_data.get("jwtToken")
                    self._refresh_token = token_data.get("refreshToken")
                    self._feed_token = token_data.get("feedToken")
                    # Tokens valid for ~24 hours; refresh after 12h
                    self._token_expiry_epoch = now + (12 * 3600)
                    logger.info("Angel One SmartAPI login successful")
                    return True
                else:
                    logger.warning("Angel One login failed: classification=%s code=%s", *response_classification(resp))
                    return False
            except Exception as exc:
                logger.error("Exception during Angel One authentication (%s)", type(exc).__name__)
                return False

    # ── Live quote plumbing ──────────────────────────────────────────────────

    @property
    def data_source(self) -> str:
        """'live' when Angel One quotes were fetched in the last 30s, else 'simulated'."""
        return "live" if (time.time() - self._last_live_ok) < settings.BROKER_QUOTE_MAX_AGE_SECONDS else ("stale" if self.is_configured() else "unavailable")

    @staticmethod
    def _nse_is_open(now_dt: Optional[datetime] = None) -> bool:
        now_dt = now_dt or datetime.now(tz=IST)
        if not is_trading_day(now_dt):
            return False
        start_t, end_t = get_session_bounds(now_dt)
        return start_t <= now_dt.time() <= end_t

    @classmethod
    def _exchange_is_open(cls, exchange: str, now_dt: Optional[datetime] = None) -> bool:
        now_dt = now_dt or datetime.now(tz=IST)
        if str(exchange or "").upper() == "MCX":
            bounds = configured_mcx_bounds(now_dt)
            return bool(bounds and bounds[0] <= now_dt.time() <= bounds[1])
        return cls._nse_is_open(now_dt)

    async def fetch_quotes(self, exchange_tokens: dict[str, list[str]], *, priority=False, allow_closed: bool = False) -> dict[str, dict[str, Any]]:
        """Throttled SmartAPI FULL-mode quote call. Returns {symbolToken: item}. Never raises."""
        exchange_tokens = filter_quote_exchanges(exchange_tokens)
        if not exchange_tokens or not await self.authenticate():
            return {}
        async with self._quote_lock:
            if time.time() < self._quote_cooldown_until:
                return {}
            wait = self._last_quote_ts + 1.05 - time.time()
            if wait > 0:
                await asyncio.sleep(wait)
            headers = self._base_headers()
            headers["Authorization"] = f"Bearer {self._jwt_token}"
            try:
                client = await self.get_http_client()
                resp = await self._broker_post(
                    "https://apiconnect.angelone.in/rest/secure/angelbroking/market/v1/quote/",
                    json={"mode": "FULL", "exchangeTokens": exchange_tokens},
                    priority=priority,
                    headers=headers,
                )
                self._last_quote_ts = time.time()
                if resp.status_code != 200:
                    logger.warning("Quote API HTTP %s", resp.status_code)
                    if resp.status_code == 401:
                        self._token_expiry_epoch = 0.0
                    if resp.status_code in (403, 429):
                        self._quote_cooldown_until = max(self._quote_cooldown_until, time.time() + self._parse_retry_after(resp, 15.0))
                    return {}
                data = resp.json()
                if data.get("status") is not True:
                    classification, broker_code = response_classification(resp)
                    logger.warning("Quote API rejected: classification=%s code=%s", classification, broker_code)
                    if classification == "auth_expired":  # token invalid / expired
                        self._token_expiry_epoch = 0.0
                        self._jwt_token = None
                    return {}
                out: dict[str, dict[str, Any]] = {}
                now = time.time()
                for item in (data.get("data") or {}).get("fetched") or []:
                    tok = str(item.get("symbolToken", ""))
                    matches = [ex for ex, tokens in exchange_tokens.items() if tok in tokens]
                    ex = str(item.get("exchange") or (matches[0] if len(matches) == 1 else "")).upper()
                    if ex not in matches:
                        continue
                    item = dict(item, exchange=ex, _transport="rest")
                    if self._quote_is_current(item, settings.BROKER_QUOTE_MAX_AGE_SECONDS):
                        item.pop("_market_closed", None)
                    elif allow_closed and not self._exchange_is_open(ex) and self._quote_is_current(item, 7 * 86400):
                        item["_market_closed"] = True
                    else:
                        continue
                    out[tok] = item
                    self._rest_quote_cache[(ex, tok)] = (now, item)
                if any(not q.get("_market_closed") for q in out.values()):
                    self._last_live_ok = now
                return out
            except Exception as exc:
                self._last_quote_ts = time.time()
                logger.warning("Quote fetch failed: %s", type(exc).__name__)
                return {}

    @classmethod
    def _quote_is_current(cls, item, max_age):
        """An HTTP response receipt time is not an exchange timestamp."""
        try:
            dt = cls._parse_exchange_quote_time(item)
            age = (datetime.now(tz=IST) - dt).total_seconds() if dt else float("inf")
            price = float(item.get("ltp") or 0)
            return math.isfinite(price) and price > 0 and -2 <= age <= max_age
        except (TypeError, ValueError, AttributeError, OverflowError):
            return False

    def stream_status(self):
        return {**self.stream.status(), "rest_requests": self._rest_requests,
                "rest_fallback_enabled": settings.BROKER_REST_FALLBACK,
                "quote_max_age_seconds": settings.BROKER_QUOTE_MAX_AGE_SECONDS}

    async def get_token_quotes(self, items: list[tuple[str, str]], ttl: float = 4.0, *, priority=False, allow_closed: bool = False, websocket_only: bool = False) -> dict[str, dict[str, Any]]:
        """Stream first, bounded paced REST recovery only for missing fresh quotes.
        Legacy callers return a token-keyed map; refuse ambiguous tokens across exchanges.
        When allow_closed=True and NSE is closed, also accept real broker closing quotes for display.
        websocket_only excludes REST cache and recovery for routine open-position MTM.
        """
        self._ensure_loop()
        items = list(dict.fromkeys((str(ex).upper(), str(tok)) for ex, tok in items if tok))
        token_exchanges = {}
        for ex, tok in items:
            token_exchanges.setdefault(tok, set()).add(ex)
        items = [(ex, tok) for ex, tok in items if len(token_exchanges[tok]) == 1]
        if not items or not self.is_configured():
            return {}
        if self.stream.enabled:
            self.stream.watch(items)
        max_age = settings.BROKER_QUOTE_MAX_AGE_SECONDS
        result = {}
        def lookup():
            missing = []
            for ex, tok in items:
                ex_open = self._exchange_is_open(ex)
                ex_closed_ok = allow_closed and not ex_open
                effective_max_age = 7 * 86400 if ex_closed_ok else max_age
                ex_ttl = max(ttl, 300.0) if ex_closed_ok else max(min(ttl, 10.0), 2.0)
                q = self.stream.get(ex, tok, max_age=max_age) if self.stream.enabled else None
                if q is None and not websocket_only:
                    cached = self._rest_quote_cache.get((ex, tok))
                    if (
                        cached
                        and not (ex_open and cached[1].get("_market_closed"))
                        and time.time() - cached[0] < ex_ttl
                        and self._quote_is_current(cached[1], effective_max_age)
                    ):
                        q = cached[1]
                if q is not None and not (ex_open and q.get("_market_closed")) and self._quote_is_current(q, max_age):
                    q_copy = q.copy()
                    q_copy.pop("_market_closed", None)
                    result[tok] = q_copy
                elif q is not None and ex_closed_ok and self._quote_is_current(q, effective_max_age):
                    q_copy = q.copy()
                    q_copy["_market_closed"] = True
                    result[tok] = q_copy
                else:
                    result.pop(tok, None)
                    missing.append((ex,tok))
            return missing
        missing = lookup()
        if missing and not websocket_only and self.stream.enabled and self.stream.connected:
            # Give newly subscribed contracts a chance to receive their first tick.
            await asyncio.sleep(.25)
            missing = lookup()
        if missing and not websocket_only and (not self.stream.enabled or settings.BROKER_REST_FALLBACK):
            async with self._fallback_lock:
                missing = lookup()  # a concurrent reader may already have recovered them
                now = time.time()
                # A missing closing snapshot should not cause endless broker
                # login attempts on legacy tabs. Allow a closing-data retry
                # every 5 minutes, but retain the 2s live recovery cadence.
                self._rest_attempts = {k:v for k,v in self._rest_attempts.items() if now-v<300}
                missing = [k for k in missing if
                    allow_rest_exchange(k[0]) and (self._exchange_is_open(k[0]) or allow_closed) and
                    now-self._rest_attempts.get(k,0)>=(2.0 if self._exchange_is_open(k[0]) else 300.0)]
                for i in range(0, min(len(missing),100), 50):
                    group = {}
                    for ex,tok in missing[i:i+50]:
                        group.setdefault(ex, []).append(tok)
                        self._rest_attempts[(ex,tok)] = time.time()
                    await self.fetch_quotes(group, priority=priority, allow_closed=allow_closed)
                lookup()
        if any(not q.get("_market_closed") for q in result.values()):
            self._last_live_ok = time.time()
        # Bound idle REST cache per exchange: closed-display quotes keep 300s, live exchanges keep 60s, and stale closed quotes are evicted on reopen.
        now = time.time()
        self._rest_quote_cache = {
            k: v for k, v in self._rest_quote_cache.items()
            if not (self._exchange_is_open(k[0]) and v[1].get("_market_closed"))
            and (now - v[0]) < (300.0 if (not self._exchange_is_open(k[0]) and v[1].get("_market_closed")) else 60.0)
        }
        return result

    # ── Spot Indices ─────────────────────────────────────────────────────────

    async def get_spot_indices(self, *, websocket_only=False) -> list[dict[str, Any]]:
        """Fetch real-time spot indices quotes for NIFTY, BANKNIFTY, FINNIFTY, SENSEX (+ India VIX)."""
        now = time.time()
        exchange_tokens: dict[str, list[str]] = {"NSE": ["99926017"], "BSE": []}  # 99926017 = India VIX
        token_to_sym: dict[str, str] = {}
        for sym_key in ACTIVE_INDEX_SYMBOLS:
            spec = INDEX_CONFIG[sym_key]
            exchange_tokens[spec["exchange"]].append(spec["token"])
            token_to_sym[spec["token"]] = sym_key

        quotes_by_sym: dict[str, dict[str, Any]] = {}
        fetched = await self.get_token_quotes(
            [(e, t) for e, toks in exchange_tokens.items() for t in toks],
            ttl=300.0 if not self._nse_is_open() else 4.0,
            allow_closed=not websocket_only,
            **({"websocket_only": True} if websocket_only else {}),
        )
        vix_item = fetched.get("99926017")
        if vix_item and float(vix_item.get("ltp") or 0) > 0:
            self.vix = round(float(vix_item["ltp"]), 2)

        for tok, item in fetched.items():
            sym_key = token_to_sym.get(tok)
            if not sym_key:
                continue
            ltp = float(item.get("ltp") or 0.0)
            if ltp <= 0:
                continue
            close_val = float(item.get("close") or ltp)
            net_chg = float(item.get("netChange") or round(ltp - close_val, 2))
            pct_chg = float(
                item.get("percentChange")
                or (round((net_chg / close_val) * 100, 2) if close_val > 0 else 0.0)
            )
            entry = {
                "symbol": sym_key,
                "name": INDEX_CONFIG[sym_key]["name"],
                "trading_symbol": item.get("tradingSymbol", INDEX_CONFIG[sym_key]["trading_symbol"]),
                "token": tok,
                "exchange": INDEX_CONFIG[sym_key]["exchange"],
                "ltp": round(ltp, 2),
                "open": round(float(item.get("open") or ltp), 2),
                "high": round(float(item.get("high") or ltp), 2),
                "low": round(float(item.get("low") or ltp), 2),
                "close": round(close_val, 2),
                "net_change": round(net_chg, 2),
                "percent_change": round(pct_chg, 2),
                "timestamp": datetime.now(tz=IST).isoformat(),
                "exchange_timestamp": (exchange_time.isoformat() if (exchange_time := self._parse_exchange_quote_time(item)) else None),
                "source": "closed" if item.get("_market_closed") else "live",
                "transport": item.get("_transport", "rest"),
            }
            quotes_by_sym[sym_key] = entry
            self._spot_cache[sym_key] = (now, entry)

        result = []
        for sym_key in ACTIVE_INDEX_SYMBOLS:
            if sym_key in quotes_by_sym:
                result.append(quotes_by_sym[sym_key])
                continue
            cached = self._spot_cache.get(sym_key)
            if cached and cached[1].get("source") in ("live", "stale", "closed"):
                # Keep the last REAL price (flagged closed/stale) rather than inventing one.
                stale = cached[1].copy()
                stale["source"] = "closed" if (cached[1].get("source") == "closed" and not self._nse_is_open()) else "stale"
                result.append(stale)
            elif cached and now - cached[0] < 30.0:
                result.append(cached[1].copy())
            elif settings.ALLOW_SIMULATED_TRADING and not self.is_configured():
                result.append(self._generate_fallback_spot(sym_key))
            else:
                spec = INDEX_CONFIG[sym_key]
                result.append({"symbol": sym_key, "name": spec["name"], "ltp": None,
                               "net_change": None, "percent_change": None,
                               "exchange_timestamp": None, "source": "unavailable"})
        return result

    def _generate_fallback_spot(self, symbol: str) -> dict[str, Any]:
        """Generate realistic synthetic spot data when offline or markets closed."""
        spec = INDEX_CONFIG.get(symbol, INDEX_CONFIG["NIFTY"])
        base = spec["default_spot"]
        # Micro variation
        jitter = random.uniform(-0.15, 0.25)
        ltp = round(base * (1.0 + jitter / 100.0), 2)
        net_chg = round(ltp - base, 2)
        pct_chg = round((net_chg / base) * 100, 2)

        return {
            "symbol": spec["symbol"],
            "name": spec["name"],
            "trading_symbol": spec["trading_symbol"],
            "token": spec["token"],
            "exchange": spec["exchange"],
            "ltp": ltp,
            "open": round(base - 15.0, 2),
            "high": round(max(ltp, base + 45.0), 2),
            "low": round(min(ltp, base - 35.0), 2),
            "close": base,
            "net_change": net_chg,
            "percent_change": pct_chg,
            "timestamp": datetime.now(tz=IST).isoformat(),
            "source": "simulated",
        }

    async def get_spot_price(self, symbol: str = "NIFTY", *, websocket_only=False) -> float:
        """Fetch spot price for a given index symbol."""
        sym_norm = normalize_index_symbol(symbol)
        spots = await self.get_spot_indices(**({"websocket_only": True} if websocket_only else {}))
        for s in spots:
            if s["symbol"] == sym_norm:
                if s.get("ltp") and s.get("source") == "live":
                    return float(s["ltp"])
                if settings.ALLOW_SIMULATED_TRADING and not self.is_configured() and s.get("ltp"):
                    return float(s["ltp"])
                raise ValueError(f"Fresh spot quote unavailable for {sym_norm}")
        raise ValueError(f"Spot quote unavailable for {sym_norm}")

    # ── Historical Candles ───────────────────────────────────────────────────

    @staticmethod
    def _candle_ttl(angel_interval: str) -> float:
        """Interval-aware cache TTL (seconds) to avoid redundant SmartAPI historical calls."""
        return {
            "ONE_MINUTE": 55.0,
            "THREE_MINUTE": 60.0,
            "FIVE_MINUTE": 60.0,
            "TEN_MINUTE": 180.0,
            "FIFTEEN_MINUTE": 300.0,
            "THIRTY_MINUTE": 450.0,
            "ONE_HOUR": 600.0,
            "ONE_DAY": 1800.0,
        }.get(angel_interval, 60.0)

    @staticmethod
    def _parse_retry_after(resp: httpx.Response, default_sec: float = 10.0) -> float:
        """Respect the broker's entire cooldown, including HTTP-date format."""
        return retry_after(resp.headers, default_sec)

    @staticmethod
    def _parse_and_validate_candles(
        raw: Any,
        one_day: bool = False,
        angel_interval: str = "FIVE_MINUTE",
    ) -> list[dict[str, Any]]:
        """Validate timestamps, OHLC bounds, finite values, and monotonic ordering."""
        if not isinstance(raw, list):
            return []
        parsed: list[dict[str, Any]] = []
        for row in raw:
            if not isinstance(row, (list, tuple)) or len(row) < 5:
                continue
            ts_str, o, h, l, c = row[0], row[1], row[2], row[3], row[4]
            vol = row[5] if len(row) > 5 else 0
            try:
                dt = datetime.fromisoformat(str(ts_str))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=IST)
                t = int(dt.timestamp())
                o_f, h_f, l_f, c_f, v_f = float(o), float(h), float(l), float(c), float(vol or 0)
            except (ValueError, TypeError):
                continue

            if not (
                math.isfinite(o_f)
                and math.isfinite(h_f)
                and math.isfinite(l_f)
                and math.isfinite(c_f)
                and math.isfinite(v_f)
            ):
                continue
            if o_f <= 0 or h_f <= 0 or l_f <= 0 or c_f <= 0 or v_f < 0:
                continue
            if h_f < max(o_f, c_f) or l_f > min(o_f, c_f):
                continue

            parsed.append({
                "time": t,
                "open": round(o_f, 2),
                "high": round(max(h_f, o_f, c_f), 2),
                "low": round(min(l_f, o_f, c_f), 2),
                "close": round(c_f, 2),
                "volume": int(v_f),
            })

        if not parsed:
            return []

        # Enforce strictly ascending unique timestamps
        parsed.sort(key=lambda item: item["time"])
        deduped: list[dict[str, Any]] = []
        last_time = -1
        for item in parsed:
            if item["time"] > last_time:
                deduped.append(item)
                last_time = item["time"]

        if deduped and one_day and angel_interval != "ONE_DAY":
            last_day = datetime.fromtimestamp(deduped[-1]["time"], tz=IST).date()
            deduped = [
                c for c in deduped
                if datetime.fromtimestamp(c["time"], tz=IST).date() == last_day
            ]
        return deduped

    @staticmethod
    def _merge_candles(
        existing: list[dict[str, Any]],
        incoming: list[dict[str, Any]],
        one_day: bool = False,
        angel_interval: str = "FIVE_MINUTE",
    ) -> list[dict[str, Any]]:
        """Merge incremental tail candles onto existing validated history without duplicates."""
        by_time: dict[int, dict[str, Any]] = {int(c["time"]): c.copy() for c in existing if c.get("time") is not None}
        for c in incoming:
            if c.get("time") is not None:
                by_time[int(c["time"])] = c.copy()
        merged = [by_time[k] for k in sorted(by_time)]
        if merged and one_day and angel_interval != "ONE_DAY":
            last_day = datetime.fromtimestamp(merged[-1]["time"], tz=IST).date()
            merged = [
                c for c in merged
                if datetime.fromtimestamp(c["time"], tz=IST).date() == last_day
            ]
        from completed_cache import FRAME_LIMITS
        return merged[-FRAME_LIMITS.get(angel_interval, 8000):]

    @staticmethod
    def _assess_candle_freshness(
        candles: list[dict[str, Any]],
        angel_interval: str = "FIVE_MINUTE",
        exchange: str = "NSE",
    ) -> tuple[bool, Optional[int], Optional[str], Optional[str]]:
        """Return (is_fresh, last_epoch, last_candle_ist, stale_reason)."""
        if not candles:
            return False, None, None, "No candles returned."
        last_epoch = int(candles[-1]["time"])
        last_dt = datetime.fromtimestamp(last_epoch, tz=IST)
        last_ist = last_dt.strftime("%Y-%m-%d %H:%M IST")
        now_dt = datetime.now(tz=IST)
        age_sec = now_dt.timestamp() - last_epoch
        if age_sec < -2:
            return False, last_epoch, last_ist, "Future candle timestamp."


        # If market is currently open (Mon-Fri 09:20..15:30 IST), intraday candles should be recent
        in_session = (
            now_dt.weekday() < 5
            and (now_dt.hour, now_dt.minute) >= (9, 20)
            and (now_dt.hour, now_dt.minute) <= (15, 30)
        )
        if exchange == "MCX":
            bounds = configured_mcx_bounds(now_dt)
            in_session = bool(bounds and bounds[0] <= now_dt.time() < bounds[1])
        if in_session and angel_interval != "ONE_DAY":
            max_live_age = 1800.0 if angel_interval in ("ONE_MINUTE", "THREE_MINUTE", "FIVE_MINUTE") else 3600.0
            if age_sec > max_live_age:
                return False, last_epoch, last_ist, f"Latest intraday candle is {int(age_sec // 60)}m old ({last_ist})."
        elif age_sec > 5 * 86400:
            return False, last_epoch, last_ist, f"Latest candle is stale ({last_ist})."

        return True, last_epoch, last_ist, None

    async def get_candles_with_meta(
        self,
        symbol: str = "NIFTY",
        interval: str = "5m",
        range_period: str = "5d",
        contract: Optional[Contract] = None,
    ) -> dict[str, Any]:
        """Fetch historical candles with rate-limiting, deduplication, retries, and freshness metadata."""
        if contract is not None and contract.exchange == "MCX":
            sym_norm = "CRUDEOIL"
            spec = {"exchange": "MCX", "token": contract.token}
        else:
            sym_norm = normalize_index_symbol(symbol)
            spec = dict(INDEX_CONFIG.get(sym_norm, INDEX_CONFIG["NIFTY"]))
        if contract is not None:
            spec["exchange"] = contract.exchange
            spec["token"] = contract.token

        angel_interval = INTERVAL_MAP.get(interval.lower(), INTERVAL_MAP.get(interval, "FIVE_MINUTE"))
        cache_key = f"{spec['exchange']}_{spec['token']}_{angel_interval}_{range_period.lower()}"
        if contract is not None:
            cache_key += f"_{contract.symbol}_{contract.expiry}"
        from completed_cache import FRAME_SPANS
        span_days={'1d':1,'today':1,'5d':5,'10d':10,'15d':15,'1mo':30,'30d':30,'60d':60,'2mo':60,'1y':365,'1year':365}.get(range_period.lower(),5)
        canonical = interval.lower() in FRAME_SPANS and (contract is None or (contract.exchange=='MCX' and contract.option_type=='FUT'))
        if settings.CLOUD_PRODUCTION and self.is_configured() and canonical and span_days<=int(FRAME_SPANS[interval.lower()][:-1])*(365 if FRAME_SPANS[interval.lower()].endswith('y') else 1):
            # Share validated history across chart ranges. The chart gets the requested date slice.
            await self.refresh_market_cache(symbol,contract,restore=False,persist=False)
            rows=self._analysis_rows(symbol,contract).get(interval.lower(),[])
            now_dt=datetime.now(IST)
            # Intraday 1d charts need today's rows, or the latest session on a closed day.
            if rows and range_period.lower() in ('1d','today') and angel_interval!='ONE_DAY':
                last_day=datetime.fromtimestamp(rows[-1]['time'],IST).date()
                rows=[r for r in rows if datetime.fromtimestamp(r['time'],IST).date()==last_day]
            else:
                rows=[r for r in rows if datetime.fromtimestamp(r['time'],IST).date()>=now_dt.date()-timedelta(days=span_days)]
            from completed_cache import current
            bounds=self._market_identity(symbol,contract)[2]
            if rows and current(rows,datetime.now(IST),angel_interval,bounds):
                return self._cache_meta(rows)
            # Charts must not compete with the background backfill. Return recorded data explicitly.
            return dict(self._cache_meta(rows),source='stale' if rows else 'unavailable',error='Historical cache warming or stale',reason='Historical cache warming or stale',error_code='CACHE_NOT_READY')
        ttl = self._candle_ttl(angel_interval)
        now = time.time()
        use_completed = settings.CLOUD_PRODUCTION and self.is_configured() and range_period.lower() not in ('1d','today')
        if use_completed:
            from completed_cache import current, MINUTES
            from mcx_market import historical_mcx_bounds
            from config import get_session_bounds
            bounds_fn = historical_mcx_bounds if spec['exchange']=='MCX' else get_session_bounds
            entry = self._completed_candles.get(cache_key)
            if entry and angel_interval in MINUTES and current(entry[1],datetime.now(IST),angel_interval,bounds_fn):
                last_ist=datetime.fromtimestamp(entry[1][-1]['time'],IST).strftime('%Y-%m-%d %H:%M IST')
                return {'candles':[c.copy() for c in entry[1]],'source':'cached','last_candle_ist':last_ist,
                        'cached_age_seconds':round(max(0,now-entry[0]),1),'error':None,'error_code':None,'reason':None,'completed_only':True}

        if not use_completed and cache_key in self._candle_cache:
            c_time, c_candles = self._candle_cache[cache_key]
            age = max(0.0, now - c_time)
            if age < ttl and c_candles and cache_key in self._last_valid_candles:
                fresh, _, last_ist, reason = self._assess_candle_freshness(c_candles, angel_interval, spec["exchange"])
                return {
                    "candles": [c.copy() for c in c_candles],
                    "source": ("cached" if fresh else "stale") if self.is_configured() else "simulated",
                    "last_candle_ist": last_ist,
                    "cached_age_seconds": round(age, 1),
                    "error": reason,
                    "error_code": None if fresh else "STALE_CANDLES",
                    "reason": reason,
                }

        self._ensure_loop()
        inflight = self._candle_inflight.get(cache_key)
        if inflight is not None and not inflight.done():
            res = await asyncio.shield(inflight)
            return {**res, "candles": [c.copy() for c in res.get("candles", [])]}

        task = asyncio.create_task(
            self._fetch_candles_singleflight(
                sym_norm=sym_norm,
                spec=spec,
                interval=interval,
                angel_interval=angel_interval,
                range_period=range_period,
                cache_key=cache_key,
                contract=contract,
            )
        )
        self._candle_inflight[cache_key] = task
        def cleanup(done):
            if self._candle_inflight.get(cache_key) is done:
                self._candle_inflight.pop(cache_key, None)
            if not done.cancelled():
                done.exception()  # retrieve any exception even if original waiter disconnected
        task.add_done_callback(cleanup)
        try:
            res = await asyncio.shield(task)
            return {**res, "candles": [c.copy() for c in res.get("candles", [])]}
        finally:
            if task.done() and self._candle_inflight.get(cache_key) is task:
                self._candle_inflight.pop(cache_key, None)

    _MCX_MINUTE_RETRY_SECONDS = 15 * 60
    _MCX_MINUTE_RETRY_MAX_SLOTS = 800

    def _mcx_minute_plan(self, key, rows, now, bounds, *, allow_observed, pending_slots=()):
        """Plan only actual gap slots and prune local cooldowns by exact key."""
        from completed_cache import missing_confirmation_window
        clock=time.monotonic()
        retry=self._mcx_minute_retry_after
        for item,expiry in list(retry.items()):
            if expiry<=clock:
                retry.pop(item,None)
        deferred={slot for (series,slot) in retry if series==key}
        plan=missing_confirmation_window(rows,now,'ONE_MINUTE',bounds,
                 allow_observed=allow_observed,known_history_only=True,
                 newest_minute_gap=True,deferred_slots=deferred|set(pending_slots))
        for slot in deferred-plan['missing_slots']:
            retry.pop((key,slot),None)
        return plan

    def _defer_mcx_minute_response(self, key, rows, now, bounds, target_slots, *, allow_observed):
        # Called only for an HTTP 200 / broker-success response. Defer only
        # requested slots still missing after validation/merge, never a valid
        # candle or unrelated gap. The next regular warmup can try other gaps.
        plan=self._mcx_minute_plan(key,rows,now,bounds,allow_observed=allow_observed)
        unresolved=set(target_slots)&plan['missing_slots']
        retry=self._mcx_minute_retry_after
        expiry=time.monotonic()+self._MCX_MINUTE_RETRY_SECONDS
        for slot in unresolved:
            retry[(key,slot)]=expiry
        while len(retry)>self._MCX_MINUTE_RETRY_MAX_SLOTS:
            retry.pop(min(retry,key=retry.get),None)
        if unresolved:
            logger.info("MCX_MINUTE_RECOVERY_DEFERRED unresolved_slots=%d retry_after_sec=%d",
                        len(unresolved),self._MCX_MINUTE_RETRY_SECONDS)

    async def _fetch_candles_singleflight(
        self,
        sym_norm: str,
        spec: dict[str, Any],
        interval: str,
        angel_interval: str,
        range_period: str,
        cache_key: str,
        contract: Optional[Contract],
    ) -> dict[str, Any]:
        """Singleflight worker for historical candles with rate limiting, retries, and stale fallback."""
        one_day = range_period.lower() in ("1d", "today")

        def _stale_or_unavailable(reason: str, error_code: Optional[str] = None) -> dict[str, Any]:
            if cache_key in self._last_valid_candles:
                c_time, prev_candles = self._last_valid_candles[cache_key]
                if prev_candles:
                    _, _, last_ist, _ = self._assess_candle_freshness(prev_candles, angel_interval, spec["exchange"])
                    return {
                        "candles": [c.copy() for c in prev_candles],
                        "source": "stale",
                        "last_candle_ist": last_ist,
                        "cached_age_seconds": round(max(0.0, time.time() - c_time), 1),
                        "error": reason,
                        "error_code": error_code,
                        "reason": reason,
                    }
            return {
                "candles": [],
                "source": "unavailable",
                "last_candle_ist": None,
                "cached_age_seconds": None,
                "error": reason,
                "error_code": error_code,
                "reason": reason,
            }

        if not allow_rest_exchange(spec.get('exchange')):
            return _stale_or_unavailable('MCX historical REST paused for NIFTY-only test.', 'MCX_REST_PAUSED')

        if not self.is_configured():
            if contract is not None or not settings.ALLOW_SIMULATED_TRADING:
                return _stale_or_unavailable("Angel One credentials are not configured for historical candles.")
            fallback = self._generate_fallback_candles(sym_norm, interval=interval, count=80)
            _, _, last_ist, _ = self._assess_candle_freshness(fallback, angel_interval, spec["exchange"])
            return {
                "candles": fallback,
                "source": "simulated",
                "last_candle_ist": last_ist,
                "cached_age_seconds": 0.0,
                "error": None,
                "error_code": None,
                "reason": None,
            }

        # Restore only broker-completed derived evidence. Storage failures fall back to REST.
        use_completed=settings.CLOUD_PRODUCTION and not one_day
        if use_completed:
            from completed_cache import load, current, completed, MINUTES, load_series
            from mcx_market import historical_mcx_bounds
            from config import get_session_bounds
            bounds_fn=historical_mcx_bounds if spec['exchange']=='MCX' else get_session_bounds
            if angel_interval not in MINUTES: use_completed=False
        precise_mcx = bool(use_completed and self._canonical_key(cache_key) and self._mcx_future(sym_norm,contract))
        if precise_mcx and (spec.get('exchange') != 'MCX' or str(spec.get('token')) != str(contract.token)
                            or cache_key not in self._market_keys('CRUDEOIL',contract).values()
                            or contract.expiry < datetime.now(IST).date().isoformat()
                            or not configured_mcx_bounds(datetime.now(IST))):
            return _stale_or_unavailable('Exact unexpired MCX future and verified session calendar required.', 'MCX_CONTRACT_OR_CALENDAR')
        if use_completed and cache_key not in self._completed_candles:
            try:
                stored=await load_series(cache_key) if self._canonical_key(cache_key) else await load(cache_key)
                if stored:
                    rows=completed(stored['rows'],datetime.fromtimestamp(stored['fetched'],IST),angel_interval,bounds_fn)
                    if rows:
                        entry=(stored['fetched'],rows)
                        self._last_valid_candles[cache_key]=entry
                        self._completed_candles[cache_key]=entry
                        if current(rows,datetime.now(IST),angel_interval,bounds_fn) and not self._canonical_key(cache_key):
                            return {'candles':[c.copy() for c in rows],'source':'cached',
                                    'last_candle_ist':datetime.fromtimestamp(rows[-1]['time'],IST).strftime('%Y-%m-%d %H:%M IST'),
                                    'cached_age_seconds':round(max(0,time.time()-entry[0]),1),'error':None,'error_code':None,'reason':None,'completed_only':True}
            except Exception:
                if precise_mcx and not self._last_valid_candles.get(cache_key):
                    return _stale_or_unavailable('MCX durable history unavailable; cannot establish cold cache.', 'HISTORY_CACHE_UNAVAILABLE')
                logger.warning('Completed candle cache read failed; using broker historical path')
        # Respect active broker rate-limit cooldown
        cooldown_rem = self._candle_cooldown_until - time.time()
        if cooldown_rem > 0:
            return _stale_or_unavailable(
                self._historical_cooldown_message(),
                error_code=self._historical_cooldown_code(),
            )

        now_dt = datetime.now(tz=IST)
        days = 5
        if one_day:
            days = 5
        elif range_period.lower() in ("5d",):
            days = 5
        elif range_period.lower() in ("10d", "15d"):
            days = 15
        elif range_period.lower() in ("1mo", "30d"):
            days = 30
        elif range_period.lower() in ("60d", "2mo"):
            days = 60
        elif range_period.lower() in ("1y", "1year"):
            days = 365

        if angel_interval == "ONE_DAY" and days < 30:
            days = 60

        if spec["exchange"] == "MCX":
            start_t = settings.MCX_SESSION_OPEN
            bounds = configured_mcx_bounds(now_dt)
            end = datetime.combine(now_dt.date(), bounds[1], IST) if bounds else now_dt
        else:
            from config import get_session_bounds
            bounds=get_session_bounds(now_dt)
            start_t=bounds[0].strftime('%H:%M') if bounds else '09:15'
            end=datetime.combine(now_dt.date(),bounds[1],IST) if bounds else now_dt
        full_from_date = (now_dt - timedelta(days=days)).strftime("%Y-%m-%d ") + start_t
        to_date = min(now_dt, end).strftime("%Y-%m-%d %H:%M")

        # Incremental tail fetch when we already have validated candles >= 20
        prev_entry = self._completed_candles.get(cache_key) if use_completed else None
        prev_entry = prev_entry or self._last_valid_candles.get(cache_key)
        incremental_from: Optional[str] = None
        targeted_gap = False
        target_slots = set()
        precise_nifty = bool(use_completed and self._canonical_key(cache_key) and self._nifty_underlying(sym_norm,contract))
        precise_history = precise_nifty or precise_mcx
        mcx_minute=precise_mcx and angel_interval=='ONE_MINUTE'
        allow_observed=(self._allows_nifty_paper_ws(sym_norm,contract) or
                        (precise_mcx and self._allows_observed_analysis(sym_norm,contract)))
        if precise_history:
            from completed_cache import missing_confirmation_window
            if precise_mcx:
                prev_entry,plan=self._mcx_ws_recovery_plan(cache_key,angel_interval,contract,now_dt,allow_observed)
            elif precise_nifty and allow_observed:
                prev_entry,plan=self._nifty_ws_recovery_plan(cache_key,angel_interval,now_dt)
            else:
                plan=missing_confirmation_window(prev_entry[1] if prev_entry else [],now_dt,angel_interval,bounds_fn,
                                                 allow_observed=allow_observed,known_history_only=precise_mcx)
            if not plan['seed']:
                target_slots=plan['slots']
                if not target_slots:
                    # No missing confirmed slots. Do not even authenticate for a
                    # needless broker historical request.
                    return self._cache_meta(prev_entry[1] if prev_entry else [])
                incremental_from=plan['from'].strftime("%Y-%m-%d %H:%M")
                to_date=plan['to'].strftime("%Y-%m-%d %H:%M")
                targeted_gap=True
            elif precise_mcx:
                # A genuinely cold exact contract gets only a verified-calendar
                # bounded seed, not an arbitrary year or unverified dates.
                target_slots=plan['slots']
                if not target_slots:
                    return _stale_or_unavailable('No verified completed MCX slots available.', 'MCX_CALENDAR_UNAVAILABLE')
                full_from_date=plan['from'].strftime("%Y-%m-%d %H:%M")
                to_date=plan['to'].strftime("%Y-%m-%d %H:%M")
        if not precise_history and prev_entry and len(prev_entry[1]) >= 20 and angel_interval != "ONE_DAY" and not one_day:
            last_candle_dt = datetime.fromtimestamp(prev_entry[1][-1]["time"], tz=IST)
            overlap_dt = last_candle_dt - timedelta(hours=2)
            enough_history=True
            targeted_from: Optional[datetime] = None
            if self._canonical_key(cache_key):
                from quant_engine import candle_diagnostics
                from completed_cache import FRAME_INTERVALS, MINUTES
                frame=next((f for f,i in FRAME_INTERVALS.items() if i==angel_interval),None)
                if frame:
                    # Assess history at the last known candle, not wall-clock freshness.
                    cutoff=last_candle_dt+timedelta(minutes=MINUTES[angel_interval],seconds=2)
                    diag=candle_diagnostics(prev_entry[1],cutoff,frame,bounds_fn)
                    enough_history=diag['status']=='READY'
                    if angel_interval=='FIVE_MINUTE': enough_history &= len(prev_entry[1])>=600
                    if not enough_history and len(prev_entry[1]) >= 50:
                        live_diag = candle_diagnostics(prev_entry[1], now_dt - timedelta(seconds=2), frame, bounds_fn)
                        if live_diag['coverage'] >= int(0.85 * live_diag['expected']) and live_diag.get('missing_keys'):
                            earliest_gap = min(k for k in live_diag['missing_keys'] if isinstance(k, (int, float)))
                            pad_mins = max(10, MINUTES[angel_interval] * 2)
                            gap_dt = datetime.fromtimestamp(earliest_gap, tz=IST) - timedelta(minutes=pad_mins)
                            if gap_dt < now_dt:
                                targeted_from = gap_dt
            if overlap_dt < now_dt and enough_history:
                incremental_from = overlap_dt.strftime("%Y-%m-%d %H:%M")
            elif targeted_from is not None:
                incremental_from = targeted_from.strftime("%Y-%m-%d %H:%M")

        # After a restart a known durable historical hold must not cause an
        # otherwise unnecessary login. Other live-data paths have their own
        # independent auth/quote budgets; this is not a global login denial.
        if not self._jwt_token or time.time() >= self._token_expiry_epoch:
            try:
                hold=await self.quota.active_hold("historical")
            except Exception:
                return _stale_or_unavailable("Historical quota state unavailable; not requesting broker data.", "QuotaExceeded")
            if hold:
                delay,self._candle_cooldown_reason=hold
                self._candle_cooldown_until=max(self._candle_cooldown_until,time.time()+delay)
                return _stale_or_unavailable(self._historical_cooldown_message(),self._historical_cooldown_code())
        if not await self.authenticate():
            return _stale_or_unavailable("Angel One authentication failed; unable to fetch historical candles.", error_code="AUTH_FAILED")

        from_date = incremental_from or full_from_date
        last_reason = f"Historical candle data for {sym_norm} is unavailable."
        last_code: Optional[str] = None
        max_attempts = 3

        for attempt in range(max_attempts):
            headers = self._base_headers()
            headers["Authorization"] = f"Bearer {self._jwt_token}"
            payload = {
                "exchange": spec["exchange"],
                "symboltoken": spec["token"],
                "interval": angel_interval,
                "fromdate": from_date,
                "todate": to_date,
            }

            try:
                async with self._candle_lock:
                    if time.time() < self._candle_cooldown_until:
                        return _stale_or_unavailable(self._historical_cooldown_message(), self._historical_cooldown_code())
                    wait = self._candle_min_interval - (time.time() - self._last_candle_ts)
                    if wait > 0:
                        await asyncio.sleep(wait)
                    if time.time() < self._candle_cooldown_until:
                        return _stale_or_unavailable(self._historical_cooldown_message(), self._historical_cooldown_code())
                    # The WS collector may have finalized a candle while this
                    # request waited for auth/serialization. Re-plan from its
                    # current validated buffer immediately before broker REST.
                    requested_at=time.time()
                    def recheck_nifty():
                        nonlocal prev_entry,target_slots,targeted_gap,from_date,to_date,requested_at
                        prev_entry,latest_plan=self._nifty_ws_recovery_plan(cache_key,angel_interval,datetime.now(IST))
                        if not latest_plan['seed']:
                            target_slots=latest_plan['slots']
                            if not target_slots:
                                logger.info("NIFTY_HISTORICAL_SKIPPED timeframe=%s reason=websocket_filled_or_completion_pending",angel_interval)
                                return False
                            targeted_gap=True
                            from_date=latest_plan['from'].strftime("%Y-%m-%d %H:%M")
                            to_date=latest_plan['to'].strftime("%Y-%m-%d %H:%M")
                            payload.update(fromdate=from_date,todate=to_date)
                        requested_at=time.time()
                        return True
                    def recheck_mcx():
                        nonlocal prev_entry,target_slots,targeted_gap,from_date,to_date,requested_at
                        prev_entry,latest_plan=self._mcx_ws_recovery_plan(cache_key,angel_interval,contract,datetime.now(IST),allow_observed)
                        target_slots=latest_plan['slots']
                        if not target_slots:
                            logger.info('MCX_HISTORICAL_SKIPPED timeframe=%s reason=websocket_filled_or_completion_pending',angel_interval)
                            return False
                        targeted_gap=not latest_plan['seed']
                        from_date=latest_plan['from'].strftime('%Y-%m-%d %H:%M')
                        to_date=latest_plan['to'].strftime('%Y-%m-%d %H:%M')
                        payload.update(fromdate=from_date,todate=to_date)
                        requested_at=time.time()
                        return True
                    ws_check = (recheck_nifty if precise_nifty and allow_observed else
                                recheck_mcx if precise_mcx and allow_observed else None)
                    if ws_check is not None and not ws_check():
                        return self._cache_meta(prev_entry[1] if prev_entry else [])
                    self._last_candle_ts = time.time()
                    requested_at=time.time()
                    resp = await self._broker_post(
                        "https://apiconnect.angelone.in/rest/secure/angelbroking/historical/v1/getCandleData",
                        json=payload,
                        headers=headers,
                        **({'pre_send':ws_check} if ws_check is not None else {}),
                    )
                    if resp is None and ws_check is not None:
                        return self._cache_meta(prev_entry[1] if prev_entry else [])
                    if precise_history:
                        logger.info(
                            "%s_HISTORICAL_REQUEST timeframe=%s mode=%s from_ist=%s to_ist=%s "
                            "target_slots=%s cached_rows=%d http_status=%d request_at=%.6f",
                            "MCX" if precise_mcx else "NIFTY", angel_interval,
                            ("missing_only" if self._allows_nifty_paper_ws(sym_norm,contract) or (precise_mcx and self._allows_observed_analysis(sym_norm,contract)) else "missing_or_unconfirmed") if targeted_gap else "cold_seed",
                            from_date, to_date, len(target_slots) if targeted_gap or precise_mcx else "unknown",
                            len(prev_entry[1]) if prev_entry else 0, resp.status_code, requested_at,
                        )
                    classification, broker_code=response_classification(resp)
                    if classification in DENIAL_CLASSES:
                        await self._hold_historical(resp,classification)

                if resp.status_code == 401:
                    last_code = "HTTP_401"
                    last_reason = "Angel One historical session expired (HTTP 401); renewing token."
                    logger.warning("Historical candles 401 for %s; forcing token refresh", sym_norm)
                    self._token_expiry_epoch = 0.0
                    self._jwt_token = None
                    if await self.authenticate(force_refresh=True) and attempt < max_attempts - 1:
                        continue
                    break

                if classification in DENIAL_CLASSES:
                    last_code = f"HTTP_{resp.status_code}" if resp.status_code in (403,429) else self._historical_cooldown_code()
                    last_reason = (f"Angel One historical API rejected (HTTP {resp.status_code}; "
                                   f"{classification}; code={broker_code or '-'}). {self._historical_cooldown_message()}")
                    self._last_candle_error=last_reason
                    break

                if resp.status_code >= 500:
                    last_code = f"HTTP_{resp.status_code}"
                    last_reason = f"Angel One historical API server error (HTTP {resp.status_code})."
                    logger.warning("Historical candles HTTP %s for %s (attempt %d/%d)", resp.status_code, sym_norm, attempt + 1, max_attempts)
                    if attempt < max_attempts - 1:
                        await asyncio.sleep((0.4 * (2 ** attempt)) + random.uniform(0.05, 0.25))
                        continue
                    break

                if resp.status_code != 200:
                    last_code = f"HTTP_{resp.status_code}"
                    last_reason = f"Angel One historical API returned HTTP {resp.status_code}."
                    logger.warning("Historical candles unexpected HTTP %s for %s", resp.status_code, sym_norm)
                    break

                data = resp.json()
                if data.get("status") is not True:
                    last_code = broker_code or "BROKER_ERROR"
                    last_reason = f"Angel One historical error ({last_code}; {classification})."
                    if classification == "auth_expired":
                        self._token_expiry_epoch = 0.0
                        self._jwt_token = None
                        if await self.authenticate(force_refresh=True) and attempt < max_attempts - 1:
                            continue
                    break

                parsed = self._parse_and_validate_candles(data.get("data"), one_day=one_day, angel_interval=angel_interval)
                if precise_history:
                    raw_rows = data.get("data")
                    logger.info(
                        "%s_HISTORICAL_RESPONSE timeframe=%s request_at=%.6f received_rows=%s valid_rows=%d",
                        "MCX" if precise_mcx else "NIFTY", angel_interval, requested_at, len(raw_rows) if isinstance(raw_rows, list) else "unknown",
                        len(parsed),
                    )
                if not parsed and incremental_from is not None and not targeted_gap:
                    # Incremental tail returned empty; fall back to full range once
                    incremental_from = None
                    from_date = full_from_date
                    if attempt < max_attempts - 1:
                        continue

                if not parsed:
                    if mcx_minute:
                        entry=self._completed_candles.get(cache_key) or prev_entry
                        self._defer_mcx_minute_response(cache_key,entry[1] if entry else [],datetime.now(IST),
                                                        bounds_fn,target_slots,allow_observed=allow_observed)
                    last_code = "EMPTY_CANDLES"
                    last_reason = f"Angel One returned empty or invalid historical candles for {sym_norm}."
                    break

                if use_completed:
                    # Never promote a previously captured partial bar merely because time elapsed.
                    from completed_cache import completed, save, current, merge_series, save_series
                    incoming=completed(parsed,datetime.fromtimestamp(requested_at,IST),angel_interval,bounds_fn)
                    old=self._completed_candles.get(cache_key)
                    if precise_history:
                        from completed_cache import candle_slot
                        old=old or prev_entry
                        # Ignore incidental adjacent bars returned by the broker.
                        # Also protect confirmed rows that arrived from another
                        # cache/aggregation path while the request was running.
                        confirmed={candle_slot(r,angel_interval) for r in completed(
                            old[1] if old else [],datetime.fromtimestamp(requested_at,IST),angel_interval,bounds_fn)
                            if 'websocket' not in r.get('provenance','')}
                        incoming=[r for r in incoming if candle_slot(r,angel_interval) not in confirmed
                                  and (not (targeted_gap or precise_mcx) or candle_slot(r,angel_interval) in target_slots)]
                        if (targeted_gap or mcx_minute) and not incoming:
                            if mcx_minute:
                                self._defer_mcx_minute_response(cache_key,old[1] if old else [],datetime.now(IST),
                                                                bounds_fn,target_slots,allow_observed=allow_observed)
                            logger.info(
                                "%s_HISTORICAL_MERGE timeframe=%s request_at=%.6f accepted_slots=0 new_slots=0 confirmed_existing_slots=0",
                                "MCX" if precise_mcx else "NIFTY", angel_interval, requested_at,
                            )
                            return _stale_or_unavailable('No new requested confirmed candles returned; retaining cached history.', 'COMPLETED_BAR_PENDING')
                    candles=merge_series(old[1] if old else [],incoming,angel_interval)
                    if not candles: return _stale_or_unavailable('No completed broker candles', 'COMPLETED_BAR_PENDING')
                    snapshot = (requested_at,candles)
                    changed = old is None or old[1] != candles
                    self._completed_candles[cache_key]=snapshot
                    if mcx_minute:
                        self._defer_mcx_minute_response(cache_key,candles,datetime.now(IST),
                                                        bounds_fn,target_slots,allow_observed=allow_observed)
                    if precise_history:
                        existing_slots = {candle_slot(r, angel_interval) for r in old[1]} if old else set()
                        accepted_slots = {candle_slot(r, angel_interval) for r in incoming}
                        logger.info(
                            "%s_HISTORICAL_MERGE timeframe=%s request_at=%.6f accepted_slots=%d new_slots=%d confirmed_existing_slots=%d",
                            "MCX" if precise_mcx else "NIFTY", angel_interval, requested_at, len(accepted_slots),
                            len(accepted_slots - existing_slots), len(accepted_slots & existing_slots),
                        )
                    self._series_broker_fetched[cache_key]=requested_at
                    self.stream.reconcile_completed(spec['exchange'],spec['token'],angel_interval,incoming)
                    # Canonical series are live in memory; only durable recovery
                    # checkpoints go to Supabase. Keep dirty state across saves,
                    # and coordinate with the websocket aggregation checkpoint.
                    if self._canonical_key(cache_key):
                        if changed or cache_key not in self._series_persisted:
                            self._series_dirty.add(cache_key)
                        if (cache_key in self._series_dirty and cache_key not in self._series_saving
                                and requested_at-self._series_persisted.get(cache_key,0)>=300):
                            self._series_saving.add(cache_key)
                            try:
                                await save_series(cache_key,candles,requested_at,angel_interval,broker_fetched=requested_at)
                                self._series_persisted[cache_key]=requested_at
                                if precise_history:
                                    logger.info(
                                        "%s_HISTORICAL_CHECKPOINT timeframe=%s request_at=%.6f saved_series_rows=%d",
                                        "MCX" if precise_mcx else "NIFTY", angel_interval, requested_at, len(candles),
                                    )
                                if self._completed_candles.get(cache_key) is snapshot:
                                    self._series_dirty.discard(cache_key)
                            except Exception:
                                logger.warning('Completed candle cache persistence failed')
                            finally:
                                self._series_saving.discard(cache_key)
                    elif changed:
                        try: await save(cache_key,candles,requested_at)
                        except Exception: logger.warning('Completed candle cache persistence failed')
                    if not current(candles,datetime.now(IST),angel_interval,bounds_fn):
                        self._last_valid_candles[cache_key]=(requested_at,candles)
                        return _stale_or_unavailable('Latest completed broker candle not yet available.', 'COMPLETED_BAR_PENDING')
                elif incremental_from is not None and prev_entry:
                    candles = self._merge_candles(prev_entry[1], parsed, one_day=one_day, angel_interval=angel_interval)
                else:
                    candles = parsed
                is_fresh, _, last_ist, stale_note = self._assess_candle_freshness(candles, angel_interval, spec["exchange"])
                if use_completed: is_fresh=True
                now_ts = time.time()
                self._last_valid_candles[cache_key] = (now_ts, candles)
                for cache in (self._last_valid_candles,self._candle_cache,self._completed_candles):
                    while len(cache)>64: cache.pop(next(iter(cache)))
                if is_fresh:
                    self._candle_cache[cache_key] = (now_ts, candles)
                    return {
                        "candles": candles,
                        "source": "live",
                        "last_candle_ist": last_ist,
                        "cached_age_seconds": 0.0,
                        "error": None,
                        "error_code": None,
                        "reason": None,
                    }
                return {
                    "candles": candles,
                    "source": "stale",
                    "last_candle_ist": last_ist,
                    "cached_age_seconds": 0.0,
                    "error": stale_note,
                    "error_code": "STALE_CANDLES",
                    "reason": stale_note,
                }

            except QuotaExceeded as exc:
                if exc.reason in DENIAL_CLASSES:
                    self._candle_cooldown_until=max(self._candle_cooldown_until,time.time()+exc.delay)
                    self._candle_cooldown_reason=exc.reason
                    last_code=self._historical_cooldown_code()
                    last_reason=self._historical_cooldown_message()
                else:
                    last_code="QuotaExceeded"
                    last_reason="Historical request budget exhausted; waiting for rolling quota."
                self._last_candle_error=last_reason
                break
            except (httpx.TimeoutException, httpx.RequestError) as exc:
                last_code = type(exc).__name__
                last_reason = f"Network timeout/error fetching historical candles for {sym_norm}: {type(exc).__name__}"
                logger.warning("Historical candles network error for %s (attempt %d/%d): %s", sym_norm, attempt + 1, max_attempts, type(exc).__name__)
                if attempt < max_attempts - 1:
                    await asyncio.sleep((0.4 * (2 ** attempt)) + random.uniform(0.05, 0.25))
                    continue
            except Exception as exc:
                last_code = type(exc).__name__
                last_reason = f"Unexpected error fetching historical candles for {sym_norm}: {type(exc).__name__}"
                logger.warning("Error fetching historical candles for %s: %s", sym_norm, type(exc).__name__)
                break

        return _stale_or_unavailable(last_reason, error_code=last_code)

    async def get_candles(
        self,
        symbol: str = "NIFTY",
        interval: str = "5m",
        range_period: str = "5d",
        contract: Optional[Contract] = None,
    ) -> list[dict[str, Any]]:
        """Fetch historical candlestick data from Angel One SmartAPI.

        With `contract` set, returns that option's REAL candles (empty list if unavailable -
        never synthetic), otherwise the index candles.
        """
        meta = await self.get_candles_with_meta(
            symbol=symbol,
            interval=interval,
            range_period=range_period,
            contract=contract,
        )
        return meta.get("candles") or []

    def _generate_fallback_candles(
        self,
        symbol: str,
        interval: str = "5m",
        count: int = 80,
    ) -> list[dict[str, Any]]:
        """Generate realistic synthetic OHLCV candles."""
        spec = INDEX_CONFIG.get(symbol, INDEX_CONFIG["NIFTY"])
        base_price = spec["default_spot"]

        step_seconds = 300
        if "1m" in interval.lower():
            step_seconds = 60
        elif "15m" in interval.lower():
            step_seconds = 900
        elif "1h" in interval.lower() or "60m" in interval.lower():
            step_seconds = 3600
        elif "1d" in interval.lower():
            step_seconds = 86400

        now_sec = int(time.time())
        end_time = (now_sec // step_seconds) * step_seconds
        start_time = end_time - (count * step_seconds)

        candles: list[dict[str, Any]] = []
        cur_price = base_price

        for i in range(count):
            t = start_time + (i * step_seconds)
            drift = math.sin(i * 0.18) * (base_price * 0.0008)
            o = round(cur_price, 2)
            noise = ((i % 5 - 2) * (base_price * 0.0004))
            c = round(cur_price + drift + noise, 2)
            spread = abs(o - c) + (base_price * 0.0005)
            h = round(max(o, c) + spread * 0.6, 2)
            l = round(min(o, c) - spread * 0.6, 2)
            vol = int(random.randint(25000, 150000))

            candles.append({
                "time": t,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": vol,
            })
            cur_price = c

        return candles

    async def get_replay_candles(self, symbol: str, date_str: str) -> list[dict[str, Any]]:
        """Retired playback entry point; never authenticate or request broker candles."""
        return []

    # ── Expiries ─────────────────────────────────────────────────────────────

    # ── Expiries ─────────────────────────────────────────────────────────────

    async def ensure_contracts(self) -> bool:
        """Make sure the real contract table is loaded, and sync lot sizes into INDEX_CONFIG."""
        ok = await scrip_master.ensure_loaded()
        if ok:
            for name, spec in INDEX_CONFIG.items():
                lot = scrip_master.lot_size(name)
                if lot and lot != spec.get("lot_size"):
                    logger.info("Lot size for %s updated from scrip master: %s -> %s", name, spec.get("lot_size"), lot)
                    spec["lot_size"] = lot
        return ok

    def _rule_based_expiries(self, sym_norm: str) -> list[dict[str, Any]]:
        """Fallback only (used when the scrip master is unavailable): weekday-rule expiries."""
        today = datetime.now(tz=IST).date()
        weekday = {"BANKNIFTY": 1, "FINNIFTY": 1, "SENSEX": 3}.get(sym_norm, 1)  # Tue; SENSEX Thu
        expiries: list[dict[str, Any]] = []
        d = today
        while len(expiries) < 6:
            if d.weekday() == weekday:
                is_monthly = (d + timedelta(days=7)).month != d.month
                expiries.append({
                    "date": d.strftime("%Y-%m-%d"),
                    "label": d.strftime("%d-%b-%Y"),
                    "is_nearest": len(expiries) == 0,
                    "type": "Monthly" if is_monthly else "Weekly",
                })
            d += timedelta(days=1)
        return expiries

    def get_expiries(self, symbol: str = "NIFTY") -> list[dict[str, Any]]:
        """Upcoming expiries - the real exchange list when the scrip master is loaded."""
        sym_norm = normalize_index_symbol(symbol)
        real = scrip_master.expiries(sym_norm)[:6]
        if not real:
            return self._rule_based_expiries(sym_norm)
        out: list[dict[str, Any]] = []
        all_exp = scrip_master.expiries(sym_norm)
        for i, iso in enumerate(real):
            d = datetime.strptime(iso, "%Y-%m-%d").date()
            later_same_month = any(e[:7] == iso[:7] and e > iso for e in all_exp)
            out.append({
                "date": iso,
                "label": d.strftime("%d-%b-%Y"),
                "is_nearest": i == 0,
                "type": "Weekly" if later_same_month else "Monthly",
            })
        return out

    # ── Real option quotes ───────────────────────────────────────────────────

    def _pick_contract(self, symbol: str, underlying: str, strike: float, opt: str) -> Optional[Contract]:
        return scrip_master.resolve(symbol, normalize_index_symbol(underlying), strike, opt.upper())

    @staticmethod
    def _parse_exchange_quote_time(item: dict[str, Any]) -> Optional[datetime]:
        from quote_time import parse_exchange_quote_time
        return parse_exchange_quote_time(item)

    def _is_quote_valid_and_fresh(self, token: str, item: Optional[dict[str, Any]], max_age_seconds: float = 15.0):
        if not item:
            return False, None, None
        dt = self._parse_exchange_quote_time(item)
        age = (datetime.now(tz=IST)-dt).total_seconds() if dt else None
        return self._quote_is_current(item, min(max_age_seconds, settings.BROKER_QUOTE_MAX_AGE_SECONDS)), dt, age

    async def get_option_ltps(self, legs: list[dict[str, Any]]) -> dict[str, float]:
        """Live LTP for open positions/orders. Returns {leg['symbol']: ltp}; unresolved legs are omitted."""
        if not legs or not scrip_master.is_loaded:
            return {}
        pairs: dict[str, Contract] = {}
        for leg in legs:
            c = self._pick_contract(leg["symbol"], leg["underlying"], leg["strike"], leg["option_type"])
            if c:
                pairs[leg["symbol"]] = c
        if not pairs:
            return {}
        quotes = await self.get_token_quotes(
            list({(c.exchange, c.token) for c in pairs.values()}), ttl=3.0
        )
        out: dict[str, float] = {}
        for sym, c in pairs.items():
            q = quotes.get(c.token)
            ok, _, _ = self._is_quote_valid_and_fresh(c.token, q, max_age_seconds=10.0)
            if ok and q:
                out[sym] = round(float(q["ltp"]), 2)
        return out

    async def executable_quotes(self, legs, *, entering=False, websocket_only=False):
        """Exact dated contract quotes with verified exchange timestamp, bid/ask, depth if supplied; no LTP fallback."""
        if not legs: return {}
        await self.ensure_contracts()
        pairs = {}
        for leg in legs:
            c = self._pick_contract(leg['symbol'], leg['underlying'], leg['strike'], leg['option_type'])
            if c and c.symbol == leg['symbol']:
                pairs[leg['symbol']] = c
        if not pairs:
            return {}
        tokens = list({(c.exchange,c.token) for c in pairs.values()})
        self.stream.watch(tokens, priority=True)
        quotes = await self.get_token_quotes(tokens, priority=True, **({"websocket_only": True} if websocket_only else {}))
        from order_integrity import compact_depth
        out = {}
        for leg in legs:
            c = pairs.get(leg['symbol'])
            q = quotes.get(c.token) if c else None
            if not q or not self._quote_is_current(q, settings.BROKER_QUOTE_MAX_AGE_SECONDS):
                continue
            stamp = self._parse_exchange_quote_time(q)
            # Never settle using a quote observed before the trade was created.
            from adaptive_memory import parse_time
            entered = parse_time(leg.get('created_at') or leg.get('entry_time') or leg.get('entered_at') or leg.get('timestamp'))
            if entered and (not stamp or stamp < entered): continue
            buy = (leg.get('side','BUY') == 'BUY') == entering
            book = q.get('depth') or {}
            buy_levels = book.get('buy') or []
            sell_levels = book.get('sell') or []
            try:
                bid = float((buy_levels or [{}])[0].get('price') or 0)
                ask = float((sell_levels or [{}])[0].get('price') or 0)
            except (ValueError, TypeError, OverflowError, AttributeError, IndexError):
                continue
            if math.isfinite(bid) and math.isfinite(ask) and 0 < bid <= ask:
                bid_qty = int(buy_levels[0]['quantity']) if buy_levels and buy_levels[0].get('quantity') else None
                ask_qty = int(sell_levels[0]['quantity']) if sell_levels and sell_levels[0].get('quantity') else None
                out[leg.get('id') or leg.get('order_id') or leg['symbol']] = {
                    'symbol': c.symbol,
                    'expiry': getattr(c, 'expiry', None),
                    'bid': round(bid, 2),
                    'ask': round(ask, 2),
                    'ltp': round(float(q['ltp']), 2) if q.get('ltp') is not None and math.isfinite(float(q['ltp'])) else None,
                    'bid_qty': bid_qty,
                    'ask_qty': ask_qty,
                    'depth_top': compact_depth(book),
                    'exchange_timestamp': stamp.isoformat() if stamp else None,
                    'receipt_timestamp': q.get('receipt_timestamp'),
                    'quote_transport': q.get('_transport'),
                    'executable_price': ask if buy else bid,
                }
        return out

    async def executable_prices(self, legs, *, entering=False, websocket_only=False):
        """Exact dated contract, executable side, verified exchange timestamp; no LTP fallback."""
        quotes = await self.executable_quotes(legs, entering=entering, websocket_only=websocket_only)
        return {k: v['executable_price'] for k, v in quotes.items()}

    async def get_option_quote(
        self, underlying: str, strike: float, option_type: str, expiry: Optional[str] = None, *, websocket_only=False
    ) -> Optional[dict[str, Any]]:
        """Fresh live quote (symbol, ltp, bid, ask, lot size) for one contract; None if unavailable/stale."""
        if websocket_only and not scrip_master.is_loaded:
            return None
        if not websocket_only:
            await self.ensure_contracts()
        name = normalize_index_symbol(underlying)
        exps = scrip_master.expiries(name)
        if not exps:
            return None
        if expiry is not None and expiry not in exps:
            return None
        iso = expiry if expiry is not None else exps[0]
        c = scrip_master.contract(name, iso, int(strike), option_type.upper())
        if not c:
            return None
        q = (await self.get_token_quotes([(c.exchange, c.token)], ttl=1.0, **({"websocket_only": True} if websocket_only else {}))).get(c.token)
        ok, exch_dt, age_sec = self._is_quote_valid_and_fresh(c.token, q, max_age_seconds=10.0)
        if not ok or not q:
            return None
        depth = q.get("depth") or {}
        buy_levels = depth.get("buy") or []
        sell_levels = depth.get("sell") or []
        bid = float((buy_levels[0]).get("price") or 0) if buy_levels else 0.0
        ask = float((sell_levels[0]).get("price") or 0) if sell_levels else 0.0
        from order_integrity import compact_depth
        depth_top = compact_depth(depth)
        bid_qty = int(buy_levels[0]["quantity"]) if buy_levels and buy_levels[0].get("quantity") else None
        ask_qty = int(sell_levels[0]["quantity"]) if sell_levels and sell_levels[0].get("quantity") else None
        return {
            "symbol": c.symbol,
            "expiry": c.expiry,
            "ltp": round(float(q["ltp"]), 2),
            "bid": round(bid, 2),
            "ask": round(ask, 2),
            "bid_qty": bid_qty,
            "ask_qty": ask_qty,
            "depth_top": depth_top,
            "lot_size": c.lot_size,
            "exchange_timestamp": exch_dt.isoformat() if exch_dt else None,
            "receipt_timestamp": q.get("receipt_timestamp"),
            "quote_transport": q.get("_transport"),
            "quote_age_seconds": age_sec,
        }

    def _oi_change(self, token: str, oi: float) -> float:
        """OI change versus the first OI this server saw today (Angel's quote API has no day-change)."""
        today = datetime.now(tz=IST).date().isoformat()
        base = self._oi_baseline.get(token)
        if not base or base[0] != today:
            self._oi_baseline[token] = (today, oi)
            return 0.0
        return oi - base[1]

    async def _live_chain_rows(
        self,
        sym_norm: str,
        expiry_iso: str,
        spot: float,
        strikes_count: int,
        lot_size: int,
        t_years: float,
        *, websocket_only=False,
    ) -> Optional[list[dict[str, Any]]]:
        """Build option-chain rows from real Angel One quotes. None => fall back to simulation."""
        all_strikes = scrip_master.strikes(sym_norm, expiry_iso)
        if not all_strikes:
            return None
        atm_idx = min(range(len(all_strikes)), key=lambda i: abs(all_strikes[i] - spot))
        lo = max(0, atm_idx - strikes_count)
        hi = min(len(all_strikes), atm_idx + strikes_count + 1)
        wanted = all_strikes[lo:hi]
        atm_strike = all_strikes[atm_idx]

        contracts: dict[tuple[int, str], Contract] = {}
        for k in wanted:
            for ot in ("CE", "PE"):
                c = scrip_master.contract(sym_norm, expiry_iso, k, ot)
                if c:
                    contracts[(k, ot)] = c
        if not contracts:
            return None

        quotes = await self.get_token_quotes(
            [(c.exchange, c.token) for c in contracts.values()],
            ttl=300.0 if not self._nse_is_open() else 4.0,
            allow_closed=not websocket_only,
            **({"websocket_only": True} if websocket_only else {}),
        )
        if not quotes:
            return None

        def side(strike: int, ot: str) -> dict[str, Any]:
            c = contracts.get((strike, ot))
            q = quotes.get(c.token) if c else None
            ltp = round(float(q.get("ltp") or 0.0), 2) if q else 0.0
            depth = (q or {}).get("depth") or {}
            bid = float(((depth.get("buy") or [{}])[0]).get("price") or 0.0)
            ask = float(((depth.get("sell") or [{}])[0]).get("price") or 0.0)
            oi = float((q or {}).get("opnInterest") or 0.0)
            vol = int(float((q or {}).get("tradeVolume") or 0))
            net = round(float((q or {}).get("netChange") or 0.0), 2)
            pct = round(float((q or {}).get("percentChange") or 0.0), 2)
            iv = BlackScholesEngine.calculate_implied_volatility(
                spot, strike, t_years, ltp, option_type=ot
            ) if ltp > 0.05 else 0.0
            greeks = BlackScholesEngine.calculate_greeks(
                spot=spot, strike=strike, time_to_expiry_years=t_years,
                iv=max(0.01, iv / 100.0), option_type=ot,
            )
            greeks["price"] = ltp
            greeks["iv"] = round(iv, 2)
            return {
                "symbol": c.symbol if c else f"{sym_norm}{strike}{ot}",
                "token": c.token if c else None,
                "exchange": c.exchange if c else None,
                "exchange_timestamp": self._parse_exchange_quote_time(q).isoformat() if q and self._parse_exchange_quote_time(q) else None,
                "age_seconds": (datetime.now(IST)-self._parse_exchange_quote_time(q)).total_seconds() if q and self._parse_exchange_quote_time(q) else None,
                "strike": strike,
                "option_type": ot,
                "ltp": ltp,
                "bid": round(bid, 2),
                "ask": round(ask, 2),
                "net_change": net,
                "percent_change": pct,
                "oi": int(oi),
                "oi_change": int(self._oi_change(c.token, oi)) if c else 0,
                "volume": vol,
                "lot_amount": round(ltp * lot_size, 2),
                "greeks": greeks,
            }

        rows = []
        for k in wanted:
            rows.append({
                "strike": k,
                "is_atm": k == atm_strike,
                "lot_size": lot_size,
                "ce": side(k, "CE"),
                "pe": side(k, "PE"),
            })
        # If almost nothing priced, the market feed is not usable
        priced = sum(1 for r in rows if r["ce"]["ltp"] > 0 or r["pe"]["ltp"] > 0)
        return rows if priced >= max(1, len(rows) // 3) else None

    # ── Option Chain ─────────────────────────────────────────────────────────

    def _simulated_rows(
        self, sym_norm: str, spec: dict[str, Any], spot: float, atm_strike: int,
        strikes_count: int, t_years: float, exp_suffix: str,
    ) -> list[dict[str, Any]]:
        """Synthetic Black-Scholes chain used ONLY when live data is unavailable (offline/dev)."""
        step = spec["strike_step"]
        lot_size = spec["lot_size"]
        rows = []
        base_vix = self.vix or 14.5
        for offset in range(-strikes_count, strikes_count + 1):
            strike = atm_strike + (offset * step)
            dist_ratio = abs(spot - strike) / spot
            smile_iv = (base_vix / 100.0) * (1.0 + 0.12 * dist_ratio)
            ce_greeks = BlackScholesEngine.calculate_greeks(
                spot=spot, strike=strike, time_to_expiry_years=t_years, iv=smile_iv, option_type="CE")
            pe_greeks = BlackScholesEngine.calculate_greeks(
                spot=spot, strike=strike, time_to_expiry_years=t_years, iv=smile_iv, option_type="PE")
            ce_ltp, pe_ltp = ce_greeks["price"], pe_greeks["price"]
            tick = spec["tick_size"]
            ce_dist = abs(strike - (spot + step * 2))
            pe_dist = abs(strike - (spot - step * 2))
            ce_oi = int(max(25000, 3500000 - int(ce_dist * 450)))
            pe_oi = int(max(25000, 3200000 - int(pe_dist * 450)))
            ce_vol = int(max(5000, ce_oi * random.uniform(0.35, 0.75)))
            pe_vol = int(max(5000, pe_oi * random.uniform(0.35, 0.75)))
            ce_chg = round((spot - strike) * 0.04 + random.uniform(1.0, 5.0), 2)
            pe_chg = round((strike - spot) * 0.04 - random.uniform(1.0, 5.0), 2)
            rows.append({
                "strike": strike,
                "is_atm": strike == atm_strike,
                "lot_size": lot_size,
                "ce": {
                    "symbol": f"{sym_norm}{exp_suffix}{strike}CE", "strike": strike, "option_type": "CE",
                    "ltp": ce_ltp, "bid": max(0.05, round(ce_ltp - tick, 2)), "ask": round(ce_ltp + tick, 2),
                    "net_change": ce_chg, "percent_change": round((ce_chg / max(ce_ltp, 1.0)) * 100, 2),
                    "oi": ce_oi, "oi_change": int(ce_oi * 0.06), "volume": ce_vol,
                    "lot_amount": round(ce_ltp * lot_size, 2), "greeks": ce_greeks,
                },
                "pe": {
                    "symbol": f"{sym_norm}{exp_suffix}{strike}PE", "strike": strike, "option_type": "PE",
                    "ltp": pe_ltp, "bid": max(0.05, round(pe_ltp - tick, 2)), "ask": round(pe_ltp + tick, 2),
                    "net_change": pe_chg, "percent_change": round((pe_chg / max(pe_ltp, 1.0)) * 100, 2),
                    "oi": pe_oi, "oi_change": int(pe_oi * 0.05), "volume": pe_vol,
                    "lot_amount": round(pe_ltp * lot_size, 2), "greeks": pe_greeks,
                },
            })
        return rows

    async def get_option_chain(
        self,
        symbol: str = "NIFTY",
        strikes_count: int = 10,
        expiry: Optional[str] = None,
        override_spot: Optional[float] = None,
        *, websocket_only=False,
    ) -> dict[str, Any]:
        """Option chain with real Angel One prices/OI when live, Black-Scholes simulation otherwise."""
        sym_norm = normalize_index_symbol(symbol)
        spec = INDEX_CONFIG.get(sym_norm, INDEX_CONFIG["NIFTY"])
        step = spec["strike_step"]

        if websocket_only and not scrip_master.is_loaded:
            raise ValueError("Exact contract mapping unavailable for WebSocket-only revalidation.")
        if not websocket_only:
            await self.ensure_contracts()
        lot_size = scrip_master.lot_size(sym_norm) or spec["lot_size"]

        replaying = override_spot is not None and override_spot > 0
        spot_closed = False
        if replaying:
            spot = float(override_spot)
        else:
            try:
                spot = await self.get_spot_price(sym_norm, **({"websocket_only": True} if websocket_only else {}))
            except ValueError:
                if websocket_only or self._nse_is_open():
                    raise
                indices = await self.get_spot_indices()
                match = next(
                    (
                        row for row in indices
                        if row.get("symbol") == sym_norm
                        and row.get("source") in ("closed", "live")
                        and float(row.get("ltp") or 0) > 0
                    ),
                    None,
                )
                if not match:
                    raise
                spot = float(match["ltp"])
                spot_closed = True

        avail_expiries = self.get_expiries(sym_norm)
        selected_expiry = None
        if expiry:
            for exp in avail_expiries:
                if exp["date"] == expiry or exp["label"].lower() == expiry.lower():
                    selected_expiry = exp
                    break
        if expiry and not selected_expiry:
            raise ValueError("Requested expiry is unavailable.")
        if not selected_expiry and avail_expiries:
            selected_expiry = avail_expiries[0]

        # Time to expiry (expiry settles 15:30 IST)
        now_dt = datetime.now(tz=IST)
        t_years = 3.0 / 365.0
        if selected_expiry:
            try:
                exp_dt = datetime.strptime(selected_expiry["date"], "%Y-%m-%d").replace(
                    hour=15, minute=30, tzinfo=IST)
                t_years = max((exp_dt - now_dt).total_seconds(), 3600.0) / (365.0 * 86400.0)
            except ValueError:
                pass

        data_source = "simulated"
        chain_rows: Optional[list[dict[str, Any]]] = None
        atm_strike = int(round(spot / step) * step)

        if not replaying and selected_expiry and scrip_master.is_loaded:
            chain_rows = await self._live_chain_rows(
                sym_norm, selected_expiry["date"], spot, strikes_count, lot_size, t_years,
                **({"websocket_only": True} if websocket_only else {}))
            if chain_rows:
                data_source = "closed" if (spot_closed or not self._nse_is_open()) else "live"
                atm_strike = next((r["strike"] for r in chain_rows if r["is_atm"]), atm_strike)

        if not chain_rows and not replaying and (websocket_only or self.is_configured() or not settings.ALLOW_SIMULATED_TRADING):
            raise ValueError(f"Fresh option chain unavailable for {sym_norm}.")
        if not chain_rows:
            exp_suffix = selected_expiry["date"].replace("-", "")[2:] if selected_expiry else "261120"
            chain_rows = self._simulated_rows(
                sym_norm, spec, spot, atm_strike, strikes_count, t_years, exp_suffix)

        max_pain_info = calculate_max_pain(chain_rows)
        pcr_info = calculate_pcr(chain_rows)

        return {
            "symbol": sym_norm,
            "name": spec["name"],
            "data_source": data_source,
            "vix": self.vix,
            "spot_price": spot,
            "atm_strike": atm_strike,
            "lot_size": lot_size,
            "strike_step": step,
            "expiry": selected_expiry,
            "available_expiries": avail_expiries,
            "max_pain": max_pain_info["max_pain"],
            "call_oi_wall": max_pain_info["call_oi_wall"],
            "put_oi_wall": max_pain_info["put_oi_wall"],
            "pcr": pcr_info["pcr_oi"],
            "pcr_volume": pcr_info["pcr_vol"],
            "sentiment": pcr_info["sentiment"],
            "total_ce_oi": pcr_info["total_ce_oi"],
            "total_pe_oi": pcr_info["total_pe_oi"],
            "chain": chain_rows,
            "timestamp": now_dt.isoformat(),
        }

    @staticmethod
    def _canonical_key(key):
        from completed_cache import FRAME_SPANS, FRAME_INTERVALS
        return any(f'_{FRAME_INTERVALS[f]}_{span}' in key for f,span in FRAME_SPANS.items()) and (key.startswith('NSE_') or (key.startswith('MCX_') and 'FUT_' in key))

    @staticmethod
    def _market_identity(symbol,contract=None):
        from mcx_market import historical_mcx_bounds
        if contract is not None:
            if contract.exchange!='MCX' or contract.option_type!='FUT': raise ValueError('Exact MCX future required')
            return str(contract.exchange),str(contract.token),historical_mcx_bounds
        spec=INDEX_CONFIG[normalize_index_symbol(symbol)]
        return spec['exchange'],str(spec['token']),get_session_bounds

    def _market_keys(self,symbol,contract=None):
        from completed_cache import FRAME_SPANS,FRAME_INTERVALS
        ex,tok,_=self._market_identity(symbol,contract)
        suffix=f'_{contract.symbol}_{contract.expiry}' if contract is not None else ''
        return {f:f'{ex}_{tok}_{FRAME_INTERVALS[f]}_{span}{suffix}' for f,span in FRAME_SPANS.items()}

    def _market_rows(self,symbol,contract=None):
        return {f:self._completed_candles.get(k,(0,[]))[1] for f,k in self._market_keys(symbol,contract).items()}

    @staticmethod
    def _cache_meta(rows):
        return dict(candles=[r.copy() for r in rows],source='cached',completed_only=True,
            last_candle_ist=datetime.fromtimestamp(rows[-1]['time'],IST).strftime('%Y-%m-%d %H:%M IST') if rows else None,
            cached_age_seconds=None,error=None,error_code=None,reason=None)

    def _merge_observed_market_frames(self,symbol,contract,now):
        """Merge validated WS evidence synchronously, without storage or REST I/O."""
        from completed_cache import completed, merge_series, aggregate_candles, FRAME_INTERVALS
        ex,tok,bounds=self._market_identity(symbol,contract)
        keys=self._market_keys(symbol,contract)
        allow_stream=self._allows_observed_analysis(symbol,contract)
        def update(f,incoming):
            key=keys[f]; old=self._completed_candles.get(key,(0,[]))
            rows=merge_series(old[1],completed(incoming,now,FRAME_INTERVALS[f],bounds),FRAME_INTERVALS[f])
            if rows!=old[1]:
                self._completed_candles[key]=(now.timestamp(),rows); self._series_dirty.add(key)
            return [r for r in rows if allow_stream or 'websocket' not in r.get('provenance','')]
        one=update('1m',self.stream.completed_observations.rows((ex,tok)) if allow_stream else [])
        five=update('5m',aggregate_candles(one,5,bounds,source_minutes=1))
        update('15m',aggregate_candles(five,15,bounds))
        update('1h',aggregate_candles(five,60,bounds))
        update('1d',aggregate_candles(five,1440,bounds))

    def _pending_ws_slot(self,symbol,contract,interval,now):
        """Defer only an interval whose last minute is awaiting a closing tick.

        The next exchange tick finalizes or rejects the minute in StreamCandles.
        No additional wait timer: a rejected/unavailable/stale stream, or a slot
        behind the exchange-time watermark, is eligible for normal recovery.
        """
        from completed_cache import MINUTES
        if interval=='ONE_DAY':
            return set()  # daily close is not bracketed by an in-session following tick
        ex,tok,bounds=self._market_identity(symbol,contract)
        key=(ex,tok)
        if not (self.stream.enabled and self.stream.connected and key in self.stream.active):
            return set()
        partial=self.stream.completed_observations.partial.get(key)
        q=self.stream.quotes.get(key)
        if not partial or not partial.get('good') or not q or not fresh_stream_quote(q,now.timestamp(),max_age=10):
            return set()
        span=bounds(now.date())
        if not span: return set()
        start,end=(datetime.combine(now.date(),t,IST).timestamp() for t in span)
        if not start<=now.timestamp()<end:
            return set()
        minute=partial['time']
        if not start<=minute<end: return set()
        step=MINUTES[interval]*60
        slot=int(start+int((minute-start)//step)*step)
        finish=min(slot+step,end)
        # Only the last minute of this aggregate may still become complete.
        return {slot} if minute+60==finish and partial['last']<finish else set()

    def _nifty_pending_ws_slot(self,interval,now):
        return self._pending_ws_slot('NIFTY',None,interval,now)

    def _mcx_ws_recovery_plan(self,cache_key,interval,contract,now,allow_observed=True):
        """Exact future: merge WS observations and defer only genuine pending closure."""
        from completed_cache import missing_confirmation_window
        ex,tok,bounds=self._market_identity('CRUDEOIL',contract)
        if allow_observed and self.stream.completed_observations.closed.get((ex,tok)):
            self._merge_observed_market_frames('CRUDEOIL',contract,now)
        entry=self._completed_candles.get(cache_key) or self._last_valid_candles.get(cache_key)
        pending=self._pending_ws_slot('CRUDEOIL',contract,interval,now) if allow_observed else set()
        rows=entry[1] if entry else []
        if interval=='ONE_MINUTE':
            plan=self._mcx_minute_plan(cache_key,rows,now,bounds,allow_observed=allow_observed,pending_slots=pending)
        else:
            plan=missing_confirmation_window(rows,now,interval,bounds,allow_observed=allow_observed,
                                             known_history_only=True,deferred_slots=pending)
        if pending and not plan['seed'] and not plan['slots']:
            logger.info('MCX_HISTORICAL_DEFERRED timeframe=%s reason=websocket_completion_pending',interval)
        return entry,plan

    def _nifty_ws_recovery_plan(self,cache_key,interval,now):
        """Refresh memory from the WS buffer before deciding the exact REST gap."""
        from completed_cache import missing_confirmation_window
        ex,tok,_=self._market_identity('NIFTY')
        # No WS buffer means nothing new to merge.
        if self.stream.completed_observations.closed.get((ex,tok)):
            self._merge_observed_market_frames('NIFTY',None,now)
        entry=self._completed_candles.get(cache_key) or self._last_valid_candles.get(cache_key)
        pending=self._nifty_pending_ws_slot(interval,now)
        plan=missing_confirmation_window(entry[1] if entry else [],now,interval,get_session_bounds,
                                         allow_observed=True,deferred_slots=pending)
        if pending and not plan['seed'] and not plan['slots']:
            logger.info("NIFTY_HISTORICAL_DEFERRED timeframe=%s reason=websocket_completion_pending slot=%s",
                        interval,','.join(str(x) for x in sorted(pending)))
        return entry,plan

    async def refresh_market_cache(self,symbol,contract=None,*,restore=True,persist=True,force_checkpoint=False):
        """No broker REST. Restore persistent history once; merge complete observed bars."""
        from completed_cache import load_series, save_series, completed, merge_series, FRAME_INTERVALS
        self._ensure_loop()
        ex,tok,bounds=self._market_identity(symbol,contract)
        keys=self._market_keys(symbol,contract)
        now=datetime.now(IST)
        if not force_checkpoint and self._mcx_future(symbol,contract):
            self._mcx_active_futures[(str(contract.token),contract.symbol,contract.expiry)]=(now.timestamp(),contract)
            while len(self._mcx_active_futures)>4:
                oldest=min(self._mcx_active_futures,key=lambda k:self._mcx_active_futures[k][0])
                self._mcx_active_futures.pop(oldest,None)
        if contract is not None and not restore and not force_checkpoint:
            self._requested_futures[contract.symbol]=(now.timestamp(),contract)
            if len(self._requested_futures)>4: self._requested_futures.pop(min(self._requested_futures,key=lambda k:self._requested_futures[k][0]),None)
        # Shutdown checkpoints only use already-received observations. Do not
        # create/reconnect a stream or perform broker REST during shutdown.
        if not force_checkpoint:
            self.stream.completed_observations.track((ex,tok))
            self.stream.watch([(ex,tok)],persistent=contract is None)
        if not restore and not force_checkpoint and self._series_lock.locked(): return
        async with self._series_lock:
            if not restore and not force_checkpoint and now.timestamp()-self._series_updated.get((ex,tok),0)<1: return
            for f,key in keys.items():
                if restore and key not in self._series_restored:
                    try:
                        entry=await asyncio.wait_for(load_series(key),5)
                        # Read legacy MCX keys from the previous 5d/30d configuration, without deleting anything.
                        if not entry and contract is not None and f in ('5m','1h'):
                            legacy=key.replace('_15d_','_5d_') if f=='5m' else key.replace('_60d_','_30d_')
                            entry=await asyncio.wait_for(load_series(legacy),5)
                        if entry:
                            rows=completed(entry['rows'],datetime.fromtimestamp(entry['fetched'],IST),FRAME_INTERVALS[f],bounds)
                            old=self._completed_candles.get(key,(0,[]))
                            self._completed_candles[key]=(max(old[0],entry['fetched']),merge_series(old[1],rows,FRAME_INTERVALS[f]))
                        self._series_broker_fetched[key]=entry.get('broker_fetched',entry['fetched']) if entry else 0
                        self._series_restored.add(key)
                    except Exception: logger.warning('Historical series restore failed')
            self._merge_observed_market_frames(symbol,contract,now)
            self._series_updated[(ex,tok)]=now.timestamp()
            # Select immutable snapshots while locked; release the cache lock
            # BEFORE database I/O so live reads and aggregation can continue.
            pending = []
            if persist:
                for f,key in keys.items():
                    if (key in self._series_dirty and key not in self._series_saving
                            and (force_checkpoint or now.timestamp()-self._series_persisted.get(key,0)>=300)):
                        pending.append((f,key,self._completed_candles[key]))
                        self._series_saving.add(key)
        try:
            for f,key,entry in pending:
                try:
                    await asyncio.wait_for(save_series(key,entry[1],entry[0],FRAME_INTERVALS[f],broker_fetched=self._series_broker_fetched.get(key) or None),5)
                    self._series_persisted[key]=now.timestamp()
                    # Do not clear a dirty flag if a newer candle arrived during the save.
                    if self._completed_candles.get(key) is entry:
                        self._series_dirty.discard(key)
                except Exception:
                    logger.warning('Historical series persistence failed')
        finally:
            for _,key,_ in pending:
                self._series_saving.discard(key)

    async def checkpoint_nifty_before_shutdown(self):
        """Persist dirty, completed observations once before closing the stream.
        No new authentication, broker requests, or restored-data reads.
        Fail closed on persistence errors; never manufacture missing bars.
        """
        await self.refresh_market_cache('NIFTY',restore=False,persist=True,force_checkpoint=True)

    async def checkpoint_mcx_before_shutdown(self):
        """Flush only known dirty exact futures without login/REST/discovery."""
        targets=[contract for _,contract in self._mcx_active_futures.values()
                 if any(key in self._series_dirty for key in self._market_keys('CRUDEOIL',contract).values())
                 or self.stream.completed_observations.rows(('MCX',str(contract.token)))]
        await asyncio.gather(*(self.refresh_market_cache('CRUDEOIL',contract,restore=False,
                             persist=True,force_checkpoint=True) for contract in targets))

    @staticmethod
    def _mcx_future(symbol,contract=None):
        from mcx_market import is_exact_mcx_future
        return str(symbol).upper()=='CRUDEOIL' and is_exact_mcx_future(contract)

    def _allows_mcx_paper_ws(self,symbol,contract=None,now=None):
        from mcx_market import mcx_ws_paper_data_allowed
        return self._mcx_future(symbol,contract) and mcx_ws_paper_data_allowed(contract,now or datetime.now(IST))

    @staticmethod
    def _nifty_underlying(symbol,contract=None):
        return contract is None and str(symbol).upper() == 'NIFTY'

    def _allows_nifty_paper_ws(self,symbol,contract=None):
        return bool(self._nifty_underlying(symbol,contract) and settings.WS_CANDLE_ANALYSIS_ENABLED
                    and settings.NIFTY_WS_PAPER_EXECUTION_ENABLED)

    def _allows_observed_analysis(self,symbol,contract=None):
        # Exact NIFTY/MCX observations are eligible for analysis regardless of
        # unrelated execution capability flags. Paper execution keeps its own gates.
        return bool(settings.WS_CANDLE_ANALYSIS_ENABLED and (
            self._nifty_underlying(symbol,contract) or self._mcx_future(symbol,contract) or not any((
                settings.V6_AUTO_EXECUTION_ENABLED,settings.MCX_AUTO_EXECUTION_ENABLED,
                settings.NSE_SHADOW_ENABLED,settings.MCX_SHADOW_ENABLED))))

    def _analysis_rows(self,symbol,contract=None,*,execution_only=False):
        rows=self._market_rows(symbol,contract)
        if not self._allows_observed_analysis(symbol,contract) or (execution_only and (
                (self._nifty_underlying(symbol,contract) and not self._allows_nifty_paper_ws(symbol,contract)) or
                (self._mcx_future(symbol,contract) and not self._allows_mcx_paper_ws(symbol,contract)))):
            rows={f:[r for r in bars if 'websocket' not in r.get('provenance','')] for f,bars in rows.items()}
        return rows

    async def analysis_market_frames(self,symbol,contract=None):
        """Read a detached cache snapshot without historical REST or strict gating."""
        await self.refresh_market_cache(symbol,contract,restore=False,persist=False)
        return {frame: [row.copy() for row in rows] for frame,rows in self._analysis_rows(symbol,contract).items()}

    async def ready_market_frames(self,symbol,contract=None):
        from quant_engine import validated_bars
        await self.refresh_market_cache(symbol,contract,restore=False,persist=False)
        now=datetime.now(IST)-timedelta(seconds=2)
        bounds=self._market_identity(symbol,contract)[2]
        rows=self._analysis_rows(symbol,contract,execution_only=True)
        for f in rows: validated_bars(rows[f],now,f,bounds)
        # Return full raw history: callers must not aggregate from the 200-row validation slice.
        return rows

    def analysis_readiness(self,symbol='NIFTY',contract=None):
        from analysis_readiness import assess_analysis_frames
        _, _, quality = assess_analysis_frames(self._analysis_rows(symbol,contract),datetime.now(IST),self._market_identity(symbol,contract)[2],research_only_ws=(self._nifty_underlying(symbol,contract) and not self._allows_nifty_paper_ws(symbol,contract)) or
                (self._mcx_future(symbol,contract) and not self._allows_mcx_paper_ws(symbol,contract)),
            paper_ws=self._allows_nifty_paper_ws(symbol,contract) or self._allows_mcx_paper_ws(symbol,contract))
        return quality

    def historical_readiness(self,symbol='NIFTY',contract=None,*,execution_only=False):
        from quant_engine import candle_diagnostics
        ex,tok,bounds=self._market_identity(symbol,contract)
        keys=self._market_keys(symbol,contract); data=self._analysis_rows(symbol,contract,execution_only=execution_only)
        now=datetime.now(IST)-timedelta(seconds=2)
        cool=max(0,self._candle_cooldown_until-time.time()); last_err=getattr(self,'_last_candle_error',None)
        out=[]
        def fmt(t): return datetime.fromtimestamp(t,IST).strftime('%Y-%m-%d %H:%M IST')
        for f,key in keys.items():
            rows=data[f]; d=candle_diagnostics(rows,now,f,bounds); status=d['status']
            inflight_task = self._candle_inflight.get(key)
            recovering = bool(inflight_task and not inflight_task.done())
            if status != 'READY':
                if recovering:
                    status = 'RECOVERY IN PROGRESS'
                elif cool > 0:
                    status = 'BROKER COOLDOWN'
                elif not rows:
                    status = 'BROKER REJECTED' if last_err and '403' in last_err else 'WARMING UP'
                elif d.get('invalid_timestamps'):
                    status = 'INVALID CANDLE'
                elif status == 'STALE DATA':
                    status = 'STALE DATA'
                elif d['coverage'] >= int(0.85 * d['expected']) and d['missing'] > 0:
                    status = 'MISSING RECENT CANDLE'
            entry=self._completed_candles.get(key,(0,[]))
            out.append(dict(instrument=contract.symbol if contract else symbol,timeframe=f,required=50,available=len(rows),
                consecutive_valid=d['consecutive'],coverage=d['coverage'],expected=d['expected'],missing=d['missing'],
                missing_timestamps=d.get('missing_timestamps', []),invalid_timestamps=d.get('invalid_timestamps', []),
                oldest_ts=fmt(rows[0]['time']) if rows else None,latest_ts=fmt(rows[-1]['time']) if rows else None,
                latest_expected=(fmt(d['latest_expected']) if isinstance(d['latest_expected'],int) else str(d['latest_expected'] or '')),
                source='mixed / observed WS' if any('websocket' in r.get('provenance','') for r in rows) else ('completed_cache' if rows else 'none'),
                websocket_bars=sum('websocket' in r.get('provenance','') for r in rows),
                last_backfill=fmt(self._series_broker_fetched[key]) if self._series_broker_fetched.get(key) else None,cooldown_seconds=round(cool,1),status=status,
                error=None if status=='READY' else f"{f}: {d['consecutive']} consecutive; coverage {d['coverage']}/{d['expected']}. {last_err or ''}"))
        return out

    async def warmup_historical(self,symbol='NIFTY',contract=None):
        """Only background path performs historical recovery for the analysis series."""
        if not self.is_configured(): return {'skipped':'not_configured'}
        from completed_cache import FRAME_SPANS, FRAME_INTERVALS
        await self.refresh_market_cache(symbol,contract)
        ex,tok,_=self._market_identity(symbol,contract); keys=self._market_keys(symbol,contract)
        if not allow_rest_exchange(ex): return {'skipped':'MCX_REST_PAUSED'}
        mcx_future=self._mcx_future(symbol,contract)
        if mcx_future and self._mcx_minute_retry_after:
            # WS may fill a deferred slot before the next REST cycle. Purge
            # fulfilled/out-of-window entries even when readiness is now READY.
            minute_key=keys['1m']
            from mcx_market import historical_mcx_bounds
            minute_rows=self._completed_candles.get(minute_key,(0,[]))[1]
            self._mcx_minute_plan(minute_key,minute_rows,datetime.now(IST),historical_mcx_bounds,
                                  allow_observed=self._allows_observed_analysis(symbol,contract))
        readiness_map = {r['timeframe']: r for r in self.historical_readiness(symbol, contract, execution_only=not mcx_future)}
        results={}
        # Small minute gaps make containing higher frames look missing. Repair
        # the exact constituents first, then re-plan from validated aggregates.
        # Keep cold seeds, existing retry intervals and broker holds.
        nifty_ws = self._allows_nifty_paper_ws(symbol,contract)
        mcx_ws = mcx_future and self._allows_observed_analysis(symbol,contract)
        def recovery_priority(frame):
            missing=readiness_map[frame]['missing']
            small_gap=0 < missing <= 15
            return (0 if (nifty_ws or mcx_ws) and frame=='1m' and small_gap else 1,
                    0 if small_gap else 1, self._series_backfill_attempts.get(keys[frame],0))
        for frame in sorted(FRAME_SPANS, key=recovery_priority):
            row=readiness_map[frame]
            key=keys[frame]
            if row['status']=='READY' and (not (self._allows_nifty_paper_ws(symbol,contract) or mcx_future) or not row['missing']): continue
            if len(results)>=2 or time.time()<self._candle_cooldown_until: break
            if nifty_ws or mcx_ws:
                _,plan=(self._nifty_ws_recovery_plan(key,FRAME_INTERVALS[frame],datetime.now(IST)) if nifty_ws else
                        self._mcx_ws_recovery_plan(key,FRAME_INTERVALS[frame],contract,datetime.now(IST)))
                if not plan['seed'] and not plan['slots']:
                    # Pending WS finalization is not a recovery attempt. In
                    # particular do not consume the existing per-frame retry.
                    continue
            interval=180 if self._nifty_underlying(symbol,contract) or mcx_future else 60
            if time.time()-self._series_backfill_attempts.get(key,0)<interval: continue
            self._series_backfill_attempts[key]=time.time()
            # Serialize warmup for this exact range with any already running request.
            task=self._candle_inflight.get(key)
            if task and not task.done(): continue
            task=asyncio.create_task(self._fetch_candles_singleflight(symbol,{'exchange':ex,'token':tok},frame,FRAME_INTERVALS[frame],FRAME_SPANS[frame],key,contract))
            self._candle_inflight[key]=task
            try: meta=await task
            finally:
                if self._candle_inflight.get(key) is task: self._candle_inflight.pop(key,None)
            results[frame]=f"{meta.get('source')}:{len(meta.get('candles') or [])}"
            if meta.get('error_code') in ('HTTP_403','HTTP_429','RATE_LIMIT_COOLDOWN','BROKER_FORBIDDEN_COOLDOWN','QuotaExceeded'):
                self._last_candle_error=meta.get('reason') or meta.get('error_code'); break
            if meta.get('source')=='live': self._last_candle_error=None
            elif meta.get('error_code'): self._last_candle_error=meta.get('error_code')
            await self.refresh_market_cache(symbol,contract)
        return results


# Singleton accessor
angel_service = AngelService.get_instance()
