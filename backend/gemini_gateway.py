"""Shared bounded request budget for all Gemini model attempts.
Local limits are conservative operator settings, not Google project entitlements.
"""
import asyncio
import hashlib
import time
from token_budget import estimated_input, reserve, reconcile, summary
from api_quota import QuotaExceeded
from api_quota import RollingQuota
from config import settings

_key='gemini-quota-v62:'+hashlib.sha256(settings.GEMINI_API_KEY.encode()).hexdigest()[:32]
_limits={'gemini':((60,settings.GEMINI_MAX_REQUESTS_PER_MINUTE),(86400,settings.GEMINI_MAX_REQUESTS_PER_DAY))}

def _storage():
    from mcx_storage import edit
    return edit(_key,dict)

quota=RollingQuota(_limits,storage=_storage if settings.CLOUD_PRODUCTION else None)
_gate=asyncio.Semaphore(max(1,settings.GEMINI_MAX_CONCURRENT))

async def _reserve_tokens(kwargs):
    amount=estimated_input(kwargs.get('contents'),kwargs.get('config'))
    async with quota.lock:
        if quota.storage:
            async with quota.storage() as data:
                ident=reserve(data,time.time(),amount,settings.GEMINI_MAX_INPUT_TOKENS_PER_MINUTE)
        else:
            ident=reserve(quota.state,time.time(),amount,settings.GEMINI_MAX_INPUT_TOKENS_PER_MINUTE)
    if ident is None: raise QuotaExceeded('Gemini local input-token minute budget exhausted.')
    return ident

async def _reconcile_tokens(ident,response):
    usage=getattr(response,'usage_metadata',None)
    count=getattr(usage,'prompt_token_count',None)
    async with quota.lock:
        if quota.storage:
            async with quota.storage() as data: reconcile(data,ident,count)
        else: reconcile(quota.state,ident,count)

async def token_status():
    if quota.storage:
        from mcx_storage import read
        data=await read(_key,dict)
    else: data=quota.state
    return summary(data,settings.GEMINI_MAX_INPUT_TOKENS_PER_MINUTE)

async def generate(client,**kwargs):
    async with _gate:
        await quota.acquire('gemini',max_wait=0)
        ident=await _reserve_tokens(kwargs)
        try:
            if hasattr(client,'aio'):
                response=await client.aio.models.generate_content(**kwargs)
            else:
                # Compatibility with synchronous test doubles.
                response=await asyncio.to_thread(client.models.generate_content,**kwargs)
            await _reconcile_tokens(ident,response)
            return response
        except Exception as exc:
            code=getattr(exc,'code',None) or getattr(exc,'status_code',None)
            if str(code)=='429' or 'RESOURCE_EXHAUSTED' in str(exc):
                await quota.penalize('gemini',60)
            raise
