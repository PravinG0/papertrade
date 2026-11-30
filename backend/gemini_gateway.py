"""Shared bounded request & per-model quota/circuit-breaker manager for Gemini.
Local limits are conservative safety ceilings, not Google project entitlements.
"""
from __future__ import annotations

import asyncio
import hashlib
import time
from datetime import datetime
from typing import Any, Optional
from zoneinfo import ZoneInfo

from api_quota import QuotaExceeded, RollingQuota
from config import gemini_models_for_role, settings
from token_budget import estimated_input, reconcile, reserve, summary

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
    async with _model_lock:
        if settings.CLOUD_PRODUCTION:
            async with _model_storage() as data:
                return fn(data)
        return fn(_model_state)


async def _read_models() -> dict[str, Any]:
    if settings.CLOUD_PRODUCTION:
        from mcx_storage import read
        return await read(_model_key, dict)
    return _model_state


async def can_use_model(model_name: str, est_tokens: int = 0) -> bool:
    now = time.time()
    today = _today_pt()
    data = await _read_models()
    row = _prune_model_row(dict(data.get(model_name) or {}), now, today)
    ok, _ = _check_model_eligible(row, model_name, now, est_tokens)
    return ok


async def check_debate_quota(roles: tuple[str, ...] = ("bull", "bear", "judge"), est_tokens_per_agent: int = 3500) -> None:
    """Verify sufficient quota exists for all debate roles before starting a debate."""
    now = time.time()
    today = _today_pt()
    data = await _read_models()
    for role in roles:
        candidates = gemini_models_for_role(role)
        eligible = False
        reasons = []
        for m in candidates:
            row = _prune_model_row(dict(data.get(m) or {}), now, today)
            ok, reason = _check_model_eligible(row, m, now, est_tokens_per_agent)
            if ok:
                eligible = True
                break
            if reason:
                reasons.append(reason)
        if not eligible:
            raise QuotaExceeded(f"Insufficient Gemini quota for {role} agent: {'; '.join(reasons)}")


async def _reserve_tokens(kwargs):
    amount = estimated_input(kwargs.get("contents"), kwargs.get("config"))
    async with quota.lock:
        if quota.storage:
            async with quota.storage() as data:
                ident = reserve(data, time.time(), amount, settings.GEMINI_MAX_INPUT_TOKENS_PER_MINUTE)
        else:
            ident = reserve(quota.state, time.time(), amount, settings.GEMINI_MAX_INPUT_TOKENS_PER_MINUTE)
    if ident is None:
        raise QuotaExceeded("Gemini local input-token minute budget exhausted.")
    return ident, amount


async def _reconcile_tokens(ident, response):
    usage = getattr(response, "usage_metadata", None)
    count = getattr(usage, "prompt_token_count", None)
    async with quota.lock:
        if quota.storage:
            async with quota.storage() as data:
                reconcile(data, ident, count)
        else:
            reconcile(quota.state, ident, count)
    total_tok = getattr(usage, "total_token_count", None)
    if type(total_tok) is int and total_tok > 0:
        return total_tok
    out_tok = getattr(usage, "candidates_token_count", None) or 0
    if type(count) is int and count > 0:
        return count + (out_tok if type(out_tok) is int and out_tok > 0 else 0)
    return None


async def token_status():
    if quota.storage:
        from mcx_storage import read
        data = await read(_key, dict)
    else:
        data = quota.state
    return summary(data, settings.GEMINI_MAX_INPUT_TOKENS_PER_MINUTE)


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


async def generate(client, *, is_fallback: bool = False, **kwargs):
    model_name = str(kwargs.get("model") or settings.GEMINI_MODEL or "gemini-3.1-flash-lite")
    est_tok = estimated_input(kwargs.get("contents"), kwargs.get("config"))
    async with _gate:
        await quota.acquire("gemini", max_wait=0)
        ident, _ = await _reserve_tokens(kwargs)
        now = time.time()
        today = _today_pt()

        def _reserve_model(data):
            row = _prune_model_row(data.setdefault(model_name, {}), now, today)
            ok, reason = _check_model_eligible(row, model_name, now, est_tok)
            if not ok:
                raise QuotaExceeded(reason or f"{model_name} quota/circuit blocked")
            row["rpm_hits"].append(now)
            row["rpd_used"] = int(row.get("rpd_used", 0)) + 1
            row["tpm_hits"].append({"t": now, "n": est_tok})
            if is_fallback:
                row["fallback_count"] = int(row.get("fallback_count", 0)) + 1
            return len(row["tpm_hits"]) - 1

        tpm_idx = await _edit_models(_reserve_model)
        t0 = time.monotonic()
        try:
            if hasattr(client, "aio"):
                response = await asyncio.wait_for(
                    client.aio.models.generate_content(**kwargs),
                    timeout=18.0,
                )
            else:
                # Compatibility with synchronous test doubles.
                response = await asyncio.wait_for(
                    asyncio.to_thread(client.models.generate_content, **kwargs),
                    timeout=18.0,
                )
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            actual_tok = await _reconcile_tokens(ident, response)

            def _record_ok(data):
                row = _prune_model_row(data.setdefault(model_name, {}), time.time(), _today_pt())
                row["consecutive_failures"] = 0
                row["cooldown_until"] = 0.0
                row["success_count"] = int(row.get("success_count", 0)) + 1
                row["total_latency_ms"] = float(row.get("total_latency_ms", 0.0)) + elapsed_ms
                row["last_error"] = None
                if actual_tok is not None and 0 <= tpm_idx < len(row["tpm_hits"]):
                    row["tpm_hits"][tpm_idx]["n"] = actual_tok

            await _edit_models(_record_ok)
            return response
        except Exception as exc:
            msg = str(exc)
            code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
            is_429 = str(code) == "429" or "RESOURCE_EXHAUSTED" in msg
            is_503 = str(code) == "503" or "UNAVAILABLE" in msg or "503" in msg
            is_timeout = isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "timeout" in msg.lower()
            if is_429:
                await quota.penalize("gemini", 60)

            def _record_err(data):
                now_err = time.time()
                row = _prune_model_row(data.setdefault(model_name, {}), now_err, _today_pt())
                row["failure_count"] = int(row.get("failure_count", 0)) + 1
                row["consecutive_failures"] = int(row.get("consecutive_failures", 0)) + 1
                row["last_error"] = f"{type(exc).__name__}: {msg[:160]}"
                if is_429:
                    row["cooldown_until"] = max(float(row.get("cooldown_until") or 0.0), now_err + 60.0)
                elif is_503 or is_timeout or row["consecutive_failures"] >= 2:
                    row["cooldown_until"] = max(float(row.get("cooldown_until") or 0.0), now_err + 45.0)

            await _edit_models(_record_err)
            raise
