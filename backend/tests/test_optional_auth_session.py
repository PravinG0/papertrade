from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.exc import TimeoutError

import database
from auth import create_access_token, get_optional_user


def credential():
    return HTTPAuthorizationCredentials(scheme='Bearer', credentials=create_access_token({'sub':'42'}))


@pytest.mark.asyncio
async def test_optional_auth_releases_connection_before_return(monkeypatch):
    events = []
    user = SimpleNamespace(id=42)

    class Session:
        async def execute(self, query):
            events.append('query')
            return SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: user))
        def expunge(self, obj):
            assert obj is user
            events.append('detach')

    @asynccontextmanager
    async def factory():
        events.append('open')
        try:
            yield Session()
        finally:
            events.append('closed')

    monkeypatch.setattr(database, 'async_session_factory', factory)
    assert await get_optional_user(credential()) is user
    assert events == ['open','query','detach','closed']


@pytest.mark.asyncio
async def test_optional_auth_no_token_or_invalid_token_does_not_open_connection(monkeypatch):
    def fail():
        pytest.fail('DB opened for unauthenticated request')
    monkeypatch.setattr(database, 'async_session_factory', fail)
    assert await get_optional_user(None) is None
    with pytest.raises(HTTPException) as err:
        await get_optional_user(HTTPAuthorizationCredentials(scheme='Bearer', credentials='invalid'))
    assert err.value.status_code == 401


@pytest.mark.asyncio
async def test_optional_auth_timeout_remains_503(monkeypatch):
    @asynccontextmanager
    async def factory():
        raise TimeoutError('test pool exhausted')
        yield
    monkeypatch.setattr(database, 'async_session_factory', factory)
    with pytest.raises(HTTPException) as err:
        await get_optional_user(credential())
    assert err.value.status_code == 503
