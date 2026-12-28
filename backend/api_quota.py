"""Bounded rolling request budgets. Counts attempts, not successful responses.
Production reservations use the existing PostgreSQL KV table, under its advisory lock.
No credentials or response payloads are persisted. Fail closed on storage failure.
"""
import asyncio
import hashlib
import math
import re
import time
from email.utils import parsedate_to_datetime

# Conservative local ceilings, not claims of broker entitlements.
BROKER_LIMITS = {'auth': ((1, 1), (60, 12), (3600, 120)),
                 'quote': ((1, 1), (60, 55), (3600, 3300)),
                 # SmartAPI published getCandleData limits: 2/s, 40/min, 2000/hour.
                 'historical': ((1, 2), (60, 40), (3600, 2000))}

class QuotaExceeded(RuntimeError):
    def __init__(self, bucket, delay=None, reason="local_budget"):
        self.bucket, self.delay, self.reason = bucket, delay, reason
        super().__init__(str(bucket) if delay is None else f'{bucket} request blocked ({reason}); retry in {delay:.1f}s')

# Only stable, nonsecret codes and classification names may leave this module.
BROKER_ERROR_CODES = frozenset(("AB1021", "AG8001", "AG8002", "AG8003",
                                 "AB1004", "AB1010", "AG8004"))
DENIAL_CLASSES = frozenset(("rate_limit", "forbidden_ip", "forbidden_auth",
                            "forbidden_unknown", "forbidden_access"))

def response_classification(response):
    """Interpret known evidence, never return or log arbitrary response text."""
    status = response.status_code
    data = {}
    try:
        candidate = response.json()
        if isinstance(candidate, dict):
            data = candidate
    except (ValueError, AttributeError, TypeError):
        pass
    code = str(data.get("errorcode") or "").strip().upper()
    code = code if code in BROKER_ERROR_CODES else None
    message = str(data.get("message") or "")[:2048].lower()
    if status in (403, 429) and not message:
        # Some edge proxies provide a plain-text/HTML rejection. Inspect only
        # bounded text for a known phrase; never emit it or retain a copy.
        message = str(getattr(response, "text", "") or "")[:2048].lower()
    is_rate = code == "AB1021" or any(phrase in message for phrase in (
        "too many request", "exceeding access rate", "access rate exceeded",
        "rate limit", "rate exceeded", "request limit exceeded"))
    is_auth = code in ("AG8001", "AG8002", "AG8003") or (
        "invalid token" in message or ("token" in message and "expired" in message))
    is_ip = any(phrase in message for phrase in ("ip address", "static ip", "ip whitelist", "ip whitelisted"))
    is_access = any(phrase in message for phrase in ("permission", "entitlement", "not authorized", "not authorised", "not permitted"))
    if status == 401:
        kind = "auth_expired"
    elif status == 403:
        if is_auth:
            kind = "forbidden_auth"
        elif is_ip:
            kind = "forbidden_ip"
        elif is_rate:
            kind = "rate_limit"
        elif is_access:
            kind = "forbidden_access"
        else:
            kind = "forbidden_unknown"
    elif status == 429:
        kind = "rate_limit"
    elif status == 200 and data.get("status") is not True and (data.get("status") is False or is_auth or is_rate or is_ip or is_access):
        kind = ("auth_expired" if is_auth else "forbidden_ip" if is_ip else "rate_limit" if is_rate
                else "forbidden_access" if is_access else "broker_error")
    elif status == 200 and data.get("status") is True:
        kind = "success"
    elif status >= 500:
        kind = "server_error"
    else:
        kind = "unexpected_response"
    return kind, code

def safe_request_id(headers):
    # Only standard opaque UUID or trace-id shapes. No arbitrary strings,
    # account IDs, query strings, authorization headers, or full trace context.
    for name in ("x-request-id", "x-correlation-id", "request-id"):
        value = headers.get(name) or headers.get(name.title())
        if isinstance(value, str) and re.fullmatch(
                r"(?:[a-fA-F0-9]{8}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{4}-[a-fA-F0-9]{12}|[a-fA-F0-9]{16,32})", value):
            return value[:16]
    return None

def retry_after(headers, default=15, now=None):
    raw = headers.get('Retry-After') or headers.get('retry-after')
    try:
        value = float(raw)
    except (ValueError, TypeError):
        try:
            value = parsedate_to_datetime(raw).timestamp() - (time.time() if now is None else now)
        except (ValueError, TypeError, OverflowError):
            return default
    return max(1.0, value) if math.isfinite(value) else default

class RollingQuota:
    def __init__(self, limits=BROKER_LIMITS, *, storage=None, peek=None, clock=time.time):
        self.limits=limits; self.storage=storage; self.peek=peek; self.clock=clock
        self.state={}; self.lock=asyncio.Lock()

    def prune_expired(self, data, now):
        # Old attempts in inactive buckets otherwise remain serialized indefinitely
        # and are transferred with every reservation. Expire only timestamps that
        # are outside ALL configured rolling windows, retaining cooldown/counters.
        for bucket, windows in self.limits.items():
            row = data.get(bucket)
            if row is not None:
                cutoff = now - max(w for w, _ in windows)
                row['attempts'] = [t for t in row.get('attempts', []) if t > cutoff]

    def reserve(self, data, bucket, now, priority=False):
        windows=self.limits[bucket]
        self.prune_expired(data, now)
        row=data.setdefault(bucket, {'attempts': [], 'cooldown':0, 'denied':0, 'rate_errors':0})
        wait=max(0., row['cooldown']-now)
        for window,limit in windows:
            # Preserve 20% of minute/hour quote capacity for open positions.
            cap=max(1, int(limit*.8)) if bucket=='quote' and not priority and window>1 else limit
            recent=sorted(t for t in row['attempts'] if t>now-window)
            if len(recent)>=cap:
                wait=max(wait,recent[-cap]+window-now)
        if wait>0:
            row['denied']+=1
            return wait
        row['attempts'].append(now)
        return 0.

    async def acquire(self,bucket,*,priority=False,max_wait=2.):
        deadline=time.monotonic()+max_wait
        while True:
            async with self.lock:
                if self.storage:
                    async with self.storage() as data:
                        now=self.clock()
                        delay=self.reserve(data,bucket,now,priority)
                        reason=self._hold_reason(data,bucket,now)
                else:
                    now=self.clock()
                    delay=self.reserve(self.state,bucket,now,priority)
                    reason=self._hold_reason(self.state,bucket,now)
            if not delay: return
            if time.monotonic()+delay>deadline:
                raise QuotaExceeded(bucket,delay,reason)
            await asyncio.sleep(delay+.005)

    @staticmethod
    def _hold_reason(data,bucket,now):
        row=data.get(bucket,{})
        if row.get("cooldown",0)>now:
            reason=row.get("cooldown_reason")
            return reason if reason in DENIAL_CLASSES else "rate_limit"
        return "local_budget"

    async def active_hold(self,bucket):
        """Read-only pre-auth check; reserve() still enforces under the lock."""
        if self.storage and self.peek:
            data=await self.peek()
        elif self.storage:
            return None  # no read-only interface supplied by caller
        else:
            data=self.state
        now=self.clock()
        delay=data.get(bucket,{}).get("cooldown",0)-now
        if delay>0:
            return delay,self._hold_reason(data,bucket,now)
        return None

    async def penalize(self,bucket,seconds,*,reason="rate_limit",adaptive=False):
        if reason not in DENIAL_CLASSES:
            raise ValueError("Invalid broker denial classification")
        def apply(data):
            now=self.clock()
            self.prune_expired(data, now)
            row=data.setdefault(bucket,{'attempts':[],'cooldown':0,'denied':0,'rate_errors':0})
            if adaptive:
                # Decay only after a full quiet hour after the previous hold;
                # an empty or unrelated success never resets the rejection streak.
                prior=row.get("denial_streak",0) if now < row.get("cooldown",0)+3600 else 0
                count=min(16,prior+1)
                row["denial_streak"]=count
                base,cap=(15.,300.) if reason=="rate_limit" else (300.,1800.)
                seconds_adaptive=max(seconds,min(cap,base*2**min(count-1,8)))
            else:
                seconds_adaptive=seconds
            until=now+seconds_adaptive
            if until>=row["cooldown"]:
                row["cooldown_reason"]=reason
            row["cooldown"]=max(row["cooldown"],until)
            if reason=="rate_limit": row["rate_errors"]+=1
            else: row["forbidden_errors"]=row.get("forbidden_errors",0)+1
            return row["cooldown"],row.get("cooldown_reason") or reason
        async with self.lock:
            if self.storage:
                async with self.storage() as data: return apply(data)
            return apply(self.state)

    def summary(self,data):
        now=self.clock()
        return {bucket:{'windows':{str(w):{'used':sum(t>now-w for t in data.get(bucket,{}).get('attempts',[])), 'limit':limit} for w,limit in windows},
                        'cooldown_seconds':max(0, data.get(bucket,{}).get('cooldown',0)-now),
                        'denied':data.get(bucket,{}).get('denied',0),'rate_errors':data.get(bucket,{}).get('rate_errors',0),
                        'forbidden_errors':data.get(bucket,{}).get('forbidden_errors',0),
                        'cooldown_reason':self._hold_reason(data,bucket,now),
                        'denial_streak':data.get(bucket,{}).get('denial_streak',0)} for bucket,windows in self.limits.items()}


def broker_quota(client_code, persistent=False):
    key='broker-quota-v62:'+hashlib.sha256(client_code.encode()).hexdigest()[:32]
    if persistent:
        from mcx_storage import edit, read
        return RollingQuota(storage=lambda:edit(key,dict),peek=lambda:read(key,dict,fresh=True)), key
    return RollingQuota(),key
