"""Shared bounded request budget for all Gemini model attempts.
Local limits are conservative operator settings, not Google project entitlements.
"""
import asyncio
import hashlib
from api_quota import RollingQuota
from config import settings

_key='gemini-quota-v62:'+hashlib.sha256(settings.GEMINI_API_KEY.encode()).hexdigest()[:32]
_limits={'gemini':((60,settings.GEMINI_MAX_REQUESTS_PER_MINUTE),(86400,settings.GEMINI_MAX_REQUESTS_PER_DAY))}

def _storage():
    from mcx_storage import edit
    return edit(_key,dict)

quota=RollingQuota(_limits,storage=_storage if settings.CLOUD_PRODUCTION else None)
_gate=asyncio.Semaphore(max(1,settings.GEMINI_MAX_CONCURRENT))

async def generate(client,**kwargs):
    async with _gate:
        await quota.acquire('gemini',max_wait=0)
        try:
            if hasattr(client,'aio'):
                return await client.aio.models.generate_content(**kwargs)
            # Compatibility with synchronous test doubles.
            return await asyncio.to_thread(client.models.generate_content,**kwargs)
        except Exception as exc:
            code=getattr(exc,'code',None) or getattr(exc,'status_code',None)
            if str(code)=='429' or 'RESOURCE_EXHAUSTED' in str(exc):
                await quota.penalize('gemini',60)
            raise
