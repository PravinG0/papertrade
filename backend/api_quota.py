"""Bounded rolling request budgets. Counts attempts, not successful responses.
Production reservations use the existing PostgreSQL KV table, under its advisory lock.
No credentials or response payloads are persisted. Fail closed on storage failure.
"""
import asyncio
import hashlib
import math
import time
from email.utils import parsedate_to_datetime

# Conservative local ceilings, not claims of broker entitlements.
BROKER_LIMITS = {'auth': ((1, 1), (60, 12), (3600, 120)),
                 'quote': ((1, 1), (60, 55), (3600, 3300)),
                 # SmartAPI published getCandleData limits: 2/s, 40/min, 2000/hour.
                 'historical': ((1, 2), (60, 40), (3600, 2000))}

class QuotaExceeded(RuntimeError):
    pass

def retry_after(headers, default=15, now=None):
    raw = headers.get('Retry-After') or headers.get('retry-after')
    try:
        value = float(raw)
    except (ValueError, TypeError):
        try:
            value = parsedate_to_datetime(raw).timestamp() - (time.time() if now is None else now)
        except (ValueError, TypeError, OverflowError):
            value = default
    return max(1.0, value) if math.isfinite(value) else default

class RollingQuota:
    def __init__(self, limits=BROKER_LIMITS, *, storage=None, clock=time.time):
        self.limits=limits; self.storage=storage; self.clock=clock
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
                        delay=self.reserve(data,bucket,self.clock(),priority)
                else:
                    delay=self.reserve(self.state,bucket,self.clock(),priority)
            if not delay: return
            if time.monotonic()+delay>deadline:
                raise QuotaExceeded(f'{bucket} request budget/cooldown exhausted; retry in {delay:.1f}s')
            await asyncio.sleep(delay+.005)

    async def penalize(self,bucket,seconds):
        def apply(data):
            self.prune_expired(data, self.clock())
            row=data.setdefault(bucket,{'attempts':[],'cooldown':0,'denied':0,'rate_errors':0})
            row['cooldown']=max(row['cooldown'],self.clock()+seconds); row['rate_errors']+=1
        async with self.lock:
            if self.storage:
                async with self.storage() as data: apply(data)
            else: apply(self.state)

    def summary(self,data):
        now=self.clock()
        return {bucket:{'windows':{str(w):{'used':sum(t>now-w for t in data.get(bucket,{}).get('attempts',[])), 'limit':limit} for w,limit in windows},
                        'cooldown_seconds':max(0, data.get(bucket,{}).get('cooldown',0)-now),
                        'denied':data.get(bucket,{}).get('denied',0),'rate_errors':data.get(bucket,{}).get('rate_errors',0)} for bucket,windows in self.limits.items()}


def broker_quota(client_code, persistent=False):
    key='broker-quota-v62:'+hashlib.sha256(client_code.encode()).hexdigest()[:32]
    if persistent:
        from mcx_storage import edit
        return RollingQuota(storage=lambda:edit(key,dict)), key
    return RollingQuota(),key
