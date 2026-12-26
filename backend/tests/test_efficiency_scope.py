"""Offline checks for quota request coalescing and bounded cache."""
import asyncio
import pytest
import gemini_gateway as gateway
from debate_runtime import debate_context
import mcx_storage


@pytest.mark.asyncio
async def test_duplicate_within_debate_shares_only_inflight_request(monkeypatch):
    calls = []
    started = asyncio.Event()
    release = asyncio.Event()
    async def generate(client, **kwargs):
        calls.append(kwargs)
        started.set()
        await release.wait()
        return object()
    monkeypatch.setattr(gateway, "_generate_once", generate)
    client = object()
    with debate_context({}):
        first = asyncio.create_task(gateway.generate(client, model="test", contents="same"))
        await started.wait()
        second = asyncio.create_task(gateway.generate(client, model="test", contents="same"))
        await asyncio.sleep(0)
        first.cancel()  # cancellation must not cancel the other waiter
        await asyncio.gather(first, return_exceptions=True)
        release.set()
        await second
        assert len(calls) == 1
        await gateway.generate(client, model="test", contents="same")
        assert len(calls) == 2  # no stale completed response reuse
    assert gateway._inflight == {}


@pytest.mark.asyncio
async def test_dedup_does_not_cross_debates_or_changed_prompts(monkeypatch):
    count = 0
    release = asyncio.Event()
    async def generate(client, **kwargs):
        nonlocal count
        count += 1
        await release.wait()
        return kwargs
    monkeypatch.setattr(gateway, "_generate_once", generate)
    client = object()
    async def run():
        with debate_context({}):
            return await gateway.generate(client, model="test", contents="same")
    first = asyncio.create_task(run())
    second = asyncio.create_task(run())
    with debate_context({}):
        third = asyncio.create_task(gateway.generate(client, model="test", contents="other"))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    release.set()
    await asyncio.gather(first, second, third)
    assert count == 3


def test_cache_respects_entry_and_memory_caps(monkeypatch):
    monkeypatch.setattr(mcx_storage, "_MAX_CACHE_ENTRIES", 2)
    monkeypatch.setattr(mcx_storage, "_MAX_CACHE_CHARS", 8)
    mcx_storage.invalidate_cache()
    try:
        for key in ("first", "second", "third"):
            mcx_storage._remember(key, "1234")
        assert list(mcx_storage._read_cache) == ["second", "third"]
        mcx_storage._remember("large", "123456789")
        assert "large" not in mcx_storage._read_cache
    finally:
        mcx_storage.invalidate_cache()
