"""Bounded debate stages and request-local, non-secret diagnostics.

A ContextVar keeps timing data isolated between independent jobs, including parallel
Bull/Bear tasks. No storage/network calls are made by the instrumentation itself.
"""
import asyncio
import time
from contextvars import ContextVar
from contextlib import contextmanager

DEBATE_TIMEOUT_SECONDS = 120.0
ROLE_TIMEOUT_SECONDS = 34.0
ATTEMPT_TIMEOUT_SECONDS = 20.0
_trace = ContextVar('debate_trace', default=None)
_deadline = ContextVar('debate_deadline', default=None)

@contextmanager
def debate_context(timings, timeout=DEBATE_TIMEOUT_SECONDS):
    token = _trace.set(timings)
    deadline = _deadline.set(time.monotonic() + timeout)
    try:
        yield
    finally:
        _deadline.reset(deadline)
        _trace.reset(token)

@contextmanager
def measure(name):
    start = time.monotonic()
    try:
        yield
    finally:
        trace = _trace.get()
        if trace is not None:
            trace[name] = round(trace.get(name, 0) + time.monotonic() - start, 3)

async def bounded(factory, seconds, *, name):
    """Factory avoids creating an unawaited coroutine when a deadline has expired."""
    deadline = _deadline.get()
    remaining = min(seconds, deadline - time.monotonic()) if deadline is not None else seconds
    if remaining <= 0:
        raise asyncio.TimeoutError(f'{name}: debate deadline exhausted')
    with measure(name):
        try:
            return await asyncio.wait_for(factory(), timeout=remaining)
        except asyncio.TimeoutError as exc:
            raise asyncio.TimeoutError(f"{name} exceeded its {remaining:.1f}s budget") from exc

async def parallel_agents(bull, bear):
    """Cancel and drain sibling tasks on failure/cancellation, not only on timeout."""
    tasks = [asyncio.create_task(bounded(bull, ROLE_TIMEOUT_SECONDS, name='bull_sec')),
             asyncio.create_task(bounded(bear, ROLE_TIMEOUT_SECONDS, name='bear_sec'))]
    try:
        return await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
