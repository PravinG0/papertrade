"""Serialize MCX JSON-ledger changes without changing the existing DB schema."""
import asyncio
from collections import OrderedDict
import json
import time
from contextlib import asynccontextmanager

_locks: dict[str, asyncio.Lock] = {}
_sqlite_lock = asyncio.Lock()

# In-memory write-through caches for PostgreSQL production to prevent repeated
# full-blob JSON reads from polling loops from exhausting database egress quotas.
_READ_CACHE_TTL_SECONDS = 300.0
_KEYS_CACHE_TTL_SECONDS = 60.0
_read_cache: OrderedDict[str, tuple[float, str | None]] = OrderedDict()
_MAX_CACHE_ENTRIES = 128
_MAX_CACHE_CHARS = 8 * 1024 * 1024

def _remember(key, raw):
    _read_cache.pop(key, None)
    if raw is not None and len(raw) > _MAX_CACHE_CHARS:
        return
    _read_cache[key] = (time.monotonic(), raw)
    while len(_read_cache) > _MAX_CACHE_ENTRIES or sum(len(v[1] or "") for v in _read_cache.values()) > _MAX_CACHE_CHARS:
        _read_cache.popitem(last=False)
_keys_cache: dict[str, tuple[float, list[str]]] = {}


def invalidate_cache(key: str | None = None) -> None:
    """Clear cached values (single key or entire cache)."""
    if key is None:
        _read_cache.clear()
        _keys_cache.clear()
        return
    _read_cache.pop(str(key), None)
    for prefix in list(_keys_cache.keys()):
        if str(key).startswith(prefix):
            _keys_cache.pop(prefix, None)


@asynccontextmanager
async def edit(key, default, *, before_commit=None):
    from sqlalchemy import text
    from database import AppKVModel, async_session_factory, is_sqlite
    # SQLite tests serialize writers with _sqlite_lock + BEGIN IMMEDIATE;
    # PostgreSQL uses per-key asyncio locks + transaction-scoped advisory locks.
    lock = _sqlite_lock if is_sqlite else _locks.setdefault(str(key), asyncio.Lock())
    async with lock:
        async with async_session_factory() as db:
            if is_sqlite:
                await db.execute(text('BEGIN IMMEDIATE'))
            else:
                await db.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))'), {'key':key})
            row = await db.get(AppKVModel, key)
            data = json.loads(row.value) if row and row.value else default()
            yield data
            value = json.dumps(data, allow_nan=False, separators=(",", ":"))
            is_new = row is None
            if is_new:
                db.add(AppKVModel(key=key,value=value))
            else:
                row.value = value
            # Auto paper fills can expire while the ledger write is staged.
            # Flush first and run their synchronous, no-I/O final check before commit.
            if before_commit is not None:
                await db.flush()
                try:
                    before_commit()
                except Exception:
                    await db.rollback()
                    raise
            await db.commit()
            if not is_sqlite:
                _remember(str(key), value)
                if is_new:
                    for prefix in list(_keys_cache.keys()):
                        if str(key).startswith(prefix):
                            _keys_cache.pop(prefix, None)

async def read(key, default, *, fresh=False):
    from database import AppKVModel, async_session_factory, is_sqlite
    key_str = str(key)
    async def fetch():
        cached = _read_cache.get(key_str) if not is_sqlite and not fresh else None
        if cached is not None and time.monotonic() - cached[0] < _READ_CACHE_TTL_SECONDS:
            _read_cache.move_to_end(key_str)
            return json.loads(cached[1]) if cached[1] else default()
        async with async_session_factory() as db:
            row = await db.get(AppKVModel, key)
            raw = row.value if row and row.value else None
        if not is_sqlite:
            _remember(key_str, raw)
        return json.loads(raw) if raw else default()
    if is_sqlite:
        return await fetch()
    # Same lock as writers prevents older in-flight reads replacing a new cache
    # entry, and coalesces polling cache misses within the process.
    async with _locks.setdefault(key_str, asyncio.Lock()):
        return await fetch()

async def keys(prefix):
    from database import AppKVModel, async_session_factory, is_sqlite
    from sqlalchemy import select
    prefix_str = str(prefix)
    now = time.monotonic()
    if not is_sqlite:
        cached = _keys_cache.get(prefix_str)
        if cached is not None and (now - cached[0]) < _KEYS_CACHE_TTL_SECONDS:
            return list(cached[1])
    async with async_session_factory() as db:
        result = list((await db.scalars(select(AppKVModel.key).where(AppKVModel.key.startswith(prefix)))).all())
    if not is_sqlite:
        _keys_cache[prefix_str] = (time.monotonic(), result)
    return list(result)
