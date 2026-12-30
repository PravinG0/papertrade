"""Per-model request quota/circuit breaker and shared input-token budget for Gemini.
Local limits are conservative safety ceilings, not Google project entitlements.
"""
from __future__ import annotations

import asyncio
import hashlib
import copy
import json
import logging
import time
import uuid
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

from api_quota import QuotaExceeded, RollingQuota, retry_after
from config import gemini_models_for_role, settings
from token_budget import estimated_input, reconcile, reserve, summary
from debate_runtime import measure, _trace

logger = logging.getLogger(__name__)

PT = ZoneInfo("America/Los_Angeles")

# Provisional per-model safety ceilings
MODEL_LIMITS: dict[str, dict[str, int]] = {
    "gemini-3.1-flash-lite": {"rpm": 12, "tpm": 200000, "rpd": 400},
    "gemini-3.5-flash-lite": {"rpm": 12, "tpm": 200000, "rpd": 400},
    "gemini-3.8-flash": {"rpm": 4, "tpm": 200000, "rpd": 15},
}

_key = "gemini-quota-v62:" + hashlib.sha256(settings.GEMINI_API_KEY.encode()).hexdigest()[:32]
_model_key = "gemini-models-v622:" + hashlib.sha256(settings.GEMINI_API_KEY.encode()).hexdigest()[:32]
_limits = {"gemini": ((60, settings.GEMINI_MAX_REQUESTS_PER_MINUTE), (86400, settings.GEMINI_MAX_REQUESTS_PER_DAY))}


def _storage():
    from mcx_storage import edit
    return edit(_key, dict)


def _model_storage():
    from mcx_storage import edit
    return edit(_model_key, dict)


quota = RollingQuota(_limits, storage=_storage if settings.CLOUD_PRODUCTION else None)
_gate = asyncio.Semaphore(max(1, settings.GEMINI_MAX_CONCURRENT))
_model_lock = asyncio.Lock()
_model_state: dict[str, Any] = {}
_models_cache: Optional[tuple[float, dict[str, Any]]] = None
_global_cache: Optional[tuple[float, dict[str, Any]]] = None
_QUOTA_CACHE_SECONDS = 5.0
_inflight: dict[tuple, list] = {}


def model_limits(model_name: str) -> dict[str, int]:
    clean = str(model_name or "").strip()
    if clean in MODEL_LIMITS:
        return dict(MODEL_LIMITS[clean])
    return {
        "rpm": int(settings.GEMINI_MAX_REQUESTS_PER_MINUTE),
        "tpm": int(settings.GEMINI_MAX_INPUT_TOKENS_PER_MINUTE),
        "rpd": int(settings.GEMINI_MAX_REQUESTS_PER_DAY),
    }


def _today_pt() -> str:
    """Gemini daily RPD resets at midnight Pacific Time (America/Los_Angeles)."""
    return datetime.now(PT).date().isoformat()


def _prune_model_row(row: dict[str, Any], now: float, today: str) -> dict[str, Any]:
    row.setdefault("rpm_hits", [])
    row.setdefault("tpm_hits", [])
    row.setdefault("day_date", today)
    row.setdefault("rpd_used", 0)
    row.setdefault("cooldown_until", 0.0)
    row.setdefault("consecutive_failures", 0)
    row.setdefault("success_count", 0)
    row.setdefault("failure_count", 0)
    row.setdefault("fallback_count", 0)
    row.setdefault("total_latency_ms", 0.0)
    row.setdefault("last_error", None)
    if row.get("day_date") != today:
        row["day_date"] = today
        row["rpd_used"] = 0
    row["rpm_hits"] = [t for t in row["rpm_hits"] if t > now - 60.0]
    row["tpm_hits"] = [r for r in row["tpm_hits"] if r.get("t", 0) > now - 60.0]
    return row


def _check_model_eligible(row: dict[str, Any], model_name: str, now: float, est_tokens: int = 0) -> tuple[bool, Optional[str]]:
    lim = model_limits(model_name)
    cd = float(row.get("cooldown_until") or 0.0) - now
    if cd > 0:
        return False, f"{model_name} circuit open ({cd:.0f}s remaining)"
    if len(row.get("rpm_hits", [])) >= lim["rpm"]:
        return False, f"{model_name} RPM limit ({lim['rpm']}) reached"
    if int(row.get("rpd_used", 0)) >= lim["rpd"]:
        return False, f"{model_name} RPD limit ({lim['rpd']}) reached"
    tpm_used = sum(int(r.get("n", 0)) for r in row.get("tpm_hits", []))
    if tpm_used + est_tokens > lim["tpm"]:
        return False, f"{model_name} TPM limit ({lim['tpm']}) reached"
    return True, None


async def _edit_models(fn):
    global _models_cache
    async with _model_lock:
        if settings.CLOUD_PRODUCTION:
            # Only committed DB state is authoritative; never overwrite a newer
            # worker's reservations with a background copy.
            async with _model_storage() as data:
                res = fn(data)
                snapshot = copy.deepcopy(data)
            _models_cache = (time.monotonic(), snapshot)
            return res
        return fn(_model_state)


async def _read_models(max_age: float = _QUOTA_CACHE_SECONDS) -> dict[str, Any]:
    global _models_cache
    if settings.CLOUD_PRODUCTION:
        async with _model_lock:
            if max_age > 0 and _models_cache is not None and (time.monotonic() - _models_cache[0]) < max_age:
                return _models_cache[1]
            from mcx_storage import read
            data = await read(_model_key, dict, fresh=True)
            _models_cache = (time.monotonic(), copy.deepcopy(data))
            return _models_cache[1]
    return _model_state


async def can_use_model(model_name: str, est_tokens: int = 0) -> bool:
    now = time.time()
    today = _today_pt()
    data = await _read_models(max_age=_QUOTA_CACHE_SECONDS)
    row = _prune_model_row(dict(data.get(model_name) or {}), now, today)
    ok, _ = _check_model_eligible(row, model_name, now, est_tokens)
    return ok


async def check_debate_quota(roles: tuple[str, ...] = ("bull", "bear", "judge"), est_tokens_per_agent: int = 3500) -> None:
    """Verify sufficient quota exists for all debate roles before starting a debate."""
    global _global_cache
    now = time.time()
    today = _today_pt()
    if quota.storage and settings.CLOUD_PRODUCTION:
        data, global_data = await asyncio.gather(_read_models(), _read_global())
    elif quota.storage:
        from mcx_storage import read
        data, global_data = await asyncio.gather(_read_models(), read(_key, dict))
    else:
        data = await _read_models()
        global_data = quota.state
    # Plan all roles together: Bull and Bear share the same primary model.
    # This is a preflight simulation, not a reservation; every actual request is
    # checked and charged atomically again immediately before sending.
    rows = {m: _prune_model_row(dict(data.get(m) or {}), now, today)
            for role in roles for m in gemini_models_for_role(role)}
    def plan(index, available):
        if index == len(roles):
            return True
        for model in gemini_models_for_role(roles[index]):
            row = available[model]
            ok, _ = _check_model_eligible(row, model, now, est_tokens_per_agent)
            if not ok:
                continue
            next_row = dict(row, rpm_hits=row['rpm_hits'] + [now],
                            tpm_hits=row['tpm_hits'] + [{'t': now, 'n': est_tokens_per_agent}],
                            rpd_used=row['rpd_used'] + 1)
            if plan(index + 1, {**available, model: next_row}):
                return True
        return False
    if not plan(0, rows):
        # Stable counters only; do not include prompts or provider response bodies.
        detail = "; ".join(
            f"{m}: rpm {len(row['rpm_hits'])}/{model_limits(m)['rpm']}, "
            f"rpd {row['rpd_used']}/{model_limits(m)['rpd']}, "
            f"cooldown {max(0, float(row['cooldown_until'])-now):.0f}s"
            for m,row in rows.items())
        raise QuotaExceeded(f"Insufficient Gemini quota for combined debate roles: {', '.join(roles)} ({detail})")
    # Google enforces request limits per model within the project. Each role
    # above is planned against the same persisted per-model counters, including
    # fallback capacity. The former aggregate rolling request cap double-counted
    # independent models and could block an otherwise eligible debate.
    # Keep the separate conservative shared input-token budget.
    token_state = summary(global_data, settings.GEMINI_MAX_INPUT_TOKENS_PER_MINUTE)
    if token_state["used_or_reserved"] + len(roles) * est_tokens_per_agent > token_state["limit"]:
        raise QuotaExceeded("Insufficient Gemini quota in the application-wide input token budget")


async def _reserve_request_and_tokens(kwargs):
    """Reserve shared tokens; keep legacy request counters as telemetry only."""
    global _global_cache
    amount = estimated_input(kwargs.get("contents"), kwargs.get("config"))
    def apply(data):
        # Retain bounded aggregate history for diagnostics/rollback, not as
        # another request gate. Per-model reservation is authoritative.
        now = quota.clock()
        quota.prune_expired(data, now)
        ident = reserve(data, time.time(), amount, settings.GEMINI_MAX_INPUT_TOKENS_PER_MINUTE)
        if ident:
            row = data.setdefault("gemini", {"attempts": [], "cooldown": 0, "denied": 0, "rate_errors": 0})
            row.setdefault("attempts", []).append(now)
            row["attempts"] = row["attempts"][-2048:]
        return ident, None if ident else "Gemini local input-token minute budget exhausted."
    async with quota.lock:
        if quota.storage:
            async with quota.storage() as data:
                ident, error = apply(data)
                snapshot = copy.deepcopy(data)
            if settings.CLOUD_PRODUCTION:
                _global_cache = (time.monotonic(), snapshot)
        else:
            ident, error = apply(quota.state)
    if error:
        raise QuotaExceeded(error)
    return ident


async def _reconcile_tokens(ident, response):
    global _global_cache
    usage = getattr(response, "usage_metadata", None)
    count = getattr(usage, "prompt_token_count", None)
    async with quota.lock:
        if quota.storage:
            async with quota.storage() as data:
                reconcile(data, ident, count)
                snapshot = copy.deepcopy(data)
            if settings.CLOUD_PRODUCTION:
                _global_cache = (time.monotonic(), snapshot)
        else:
            reconcile(quota.state, ident, count)
    return count if type(count) is int and count > 0 else None


async def _read_global():
    global _global_cache
    if quota.storage and settings.CLOUD_PRODUCTION:
        async with quota.lock:
            if _global_cache and time.monotonic() - _global_cache[0] < _QUOTA_CACHE_SECONDS:
                return _global_cache[1]
            from mcx_storage import read
            data = await read(_key, dict, fresh=True)
            _global_cache = (time.monotonic(), data)
            return data
    if quota.storage:
        from mcx_storage import read
        return await read(_key, dict)
    return quota.state


async def token_status():
    return summary(await _read_global(), settings.GEMINI_MAX_INPUT_TOKENS_PER_MINUTE)


async def models_status() -> list[dict[str, Any]]:
    now = time.time()
    today = _today_pt()
    data = await _read_models()

    role_map: dict[str, dict[str, list[str]]] = {}
    for role in ("bull", "bear", "judge", "review", "report"):
        cands = gemini_models_for_role(role)
        if cands:
            role_map.setdefault(cands[0], {"primary": [], "fallback": []})["primary"].append(role)
            for fb in cands[1:]:
                role_map.setdefault(fb, {"primary": [], "fallback": []})["fallback"].append(role)

    all_models = list(dict.fromkeys(list(MODEL_LIMITS.keys()) + list(role_map.keys()) + list(data.keys())))
    out = []
    for m in all_models:
        row = _prune_model_row(dict(data.get(m) or {}), now, today)
        lim = model_limits(m)
        ok, _ = _check_model_eligible(row, m, now, 0)
        succ = int(row.get("success_count", 0))
        cd = max(0.0, float(row.get("cooldown_until") or 0.0) - now)
        rpd_used = int(row.get("rpd_used", 0))
        tpm_used = sum(int(r.get("n", 0)) for r in row.get("tpm_hits", []))
        out.append({
            "model": m,
            "primary_for": role_map.get(m, {}).get("primary", []),
            "fallback_for": role_map.get(m, {}).get("fallback", []),
            "available": ok and bool(settings.GEMINI_API_KEY),
            "rpm_used": len(row.get("rpm_hits", [])),
            "rpm_limit": lim["rpm"],
            "rpd_used": rpd_used,
            "rpd_limit": lim["rpd"],
            "remaining_rpd": max(0, lim["rpd"] - rpd_used),
            "tpm_used": tpm_used,
            "tpm_limit": lim["tpm"],
            "avg_response_ms": round(float(row.get("total_latency_ms", 0.0)) / succ, 1) if succ > 0 else 0.0,
            "success_count": succ,
            "failure_count": int(row.get("failure_count", 0)),
            "fallback_count": int(row.get("fallback_count", 0)),
            "last_error": row.get("last_error"),
            "cooldown_seconds": round(cd, 1),
            "circuit_open": cd > 0,
        })
    return out


def _request_key(client, is_fallback, kwargs, provider_timeout_seconds=18.0):
    # Dedupe only requests within the very same debate context; unrelated
    # users/jobs must never share generated answers or context.
    trace = _trace.get()
    if trace is None:
        return None
    def encode(obj):
        if hasattr(obj, "model_dump"):
            return obj.model_dump(mode="json")
        raise TypeError("Not a serializable request")
    try:
        payload = json.dumps(kwargs, default=encode, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError):
        return None
    return (asyncio.get_running_loop(), id(trace), id(client), is_fallback, provider_timeout_seconds,
            hashlib.sha256(payload.encode()).digest())


async def generate(client, *, is_fallback: bool = False, provider_timeout_seconds: float = 18.0, **kwargs):
    key = _request_key(client, is_fallback, kwargs, provider_timeout_seconds)
    if key is None:
        return await _generate_once(client, is_fallback=is_fallback, provider_timeout_seconds=provider_timeout_seconds, **kwargs)
    entry = _inflight.get(key)
    if entry is None or entry[0].done():
        task = asyncio.create_task(_generate_once(client, is_fallback=is_fallback, provider_timeout_seconds=provider_timeout_seconds, **kwargs))
        entry = [task, 0]
        _inflight[key] = entry
    entry[1] += 1
    task = entry[0]
    try:
        return await asyncio.shield(task)
    finally:
        entry[1] -= 1
        if not entry[1]:
            if _inflight.get(key) is entry:
                _inflight.pop(key, None)
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def _generate_once(client, *, is_fallback: bool = False, provider_timeout_seconds: float = 18.0, **kwargs):
    global _global_cache
    model_name = str(kwargs.get("model") or settings.GEMINI_MODEL or "gemini-3.1-flash-lite")
    est_tok = estimated_input(kwargs.get("contents"), kwargs.get("config"))
    gate_start = time.monotonic()
    async with _gate:
        gate_wait = time.monotonic() - gate_start
        with measure("gemini_global_reservation_sec"):
            ident = await _reserve_request_and_tokens(kwargs)
        logger.debug("Gemini gate wait %.3fs; including reservation %.3fs", gate_wait, time.monotonic() - gate_start)
        now = time.time()
        today = _today_pt()

        request_id = uuid.uuid4().hex

        def _reserve_model(data):
            row = _prune_model_row(data.setdefault(model_name, {}), now, today)
            ok, reason = _check_model_eligible(row, model_name, now, est_tok)
            if not ok:
                raise QuotaExceeded(reason or f"{model_name} quota/circuit blocked")
            row["rpm_hits"].append(now)
            row["rpd_used"] = int(row.get("rpd_used", 0)) + 1
            row["tpm_hits"].append({"t": now, "n": est_tok, "id": request_id})
            if is_fallback:
                row["fallback_count"] = int(row.get("fallback_count", 0)) + 1

        with measure("gemini_model_reservation_sec"):
            await _edit_models(_reserve_model)
        t0 = time.monotonic()
        try:
            with measure("gemini_provider_sec"):
                if hasattr(client, "aio"):
                    response = await asyncio.wait_for(
                        client.aio.models.generate_content(**kwargs),
                        timeout=provider_timeout_seconds,
                    )
                else:
                    # Compatibility with synchronous test doubles.
                    response = await asyncio.wait_for(
                        asyncio.to_thread(client.models.generate_content, **kwargs),
                        timeout=provider_timeout_seconds,
                    )
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            with measure("gemini_token_reconciliation_sec"):
                actual_tok = await _reconcile_tokens(ident, response)

            def _record_ok(data):
                row = _prune_model_row(data.setdefault(model_name, {}), time.time(), _today_pt())
                row["consecutive_failures"] = 0
                # A concurrent successful request must not clear a still-active circuit.
                if float(row.get("cooldown_until") or 0) <= time.time():
                    row["cooldown_until"] = 0.0
                row["success_count"] = int(row.get("success_count", 0)) + 1
                row["total_latency_ms"] = float(row.get("total_latency_ms", 0.0)) + elapsed_ms
                row["last_error"] = None
                if actual_tok is not None:
                    for hit in row["tpm_hits"]:
                        if hit.get("id") == request_id:
                            hit["n"] = actual_tok
                            break

            with measure("gemini_model_reconciliation_sec"):
                await _edit_models(_record_ok)
            return response
        except Exception as exc:
            msg = str(exc)
            code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
            is_429 = str(code) == "429" or "RESOURCE_EXHAUSTED" in msg
            is_503 = str(code) == "503" or "UNAVAILABLE" in msg or "503" in msg
            is_timeout = isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "timeout" in msg.lower()
            # Provider errors are handled on the affected model, not by
            # blocking every healthy model in the project. Respect a longer
            # explicit provider Retry-After when one is supplied.
            headers = getattr(getattr(exc, "response", None), "headers", None) or {}
            model_retry = max(60.0, retry_after(headers, default=60)) if is_429 else 45.0

            def _record_err(data):
                now_err = time.time()
                row = _prune_model_row(data.setdefault(model_name, {}), now_err, _today_pt())
                row["failure_count"] = int(row.get("failure_count", 0)) + 1
                row["consecutive_failures"] = int(row.get("consecutive_failures", 0)) + 1
                row["last_error"] = (f"{type(exc).__name__}: HTTP 429" if is_429 else
                                     f"{type(exc).__name__}: HTTP 503" if is_503 else
                                     "Gemini request timed out" if is_timeout else type(exc).__name__)
                if is_429:
                    row["cooldown_until"] = max(float(row.get("cooldown_until") or 0.0), now_err + model_retry)
                elif is_503 or is_timeout or row["consecutive_failures"] >= 2:
                    row["cooldown_until"] = max(float(row.get("cooldown_until") or 0.0), now_err + 45.0)

            await _edit_models(_record_err)
            raise
