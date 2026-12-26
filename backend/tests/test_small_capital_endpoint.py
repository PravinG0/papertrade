import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from main import confirm_small_capital_paper_endpoint
import shadow_engine


@pytest.mark.asyncio
async def test_explicit_small_capital_route_is_scoped(monkeypatch):
    result = {'trade': {'id': 'paper-only'}, 'small_capital': {}, 'paper_only': True}
    execute = AsyncMock(return_value=result)
    monkeypatch.setattr(shadow_engine, 'execute_small_capital_paper', execute)
    assert await confirm_small_capital_paper_endpoint('deb-123', SimpleNamespace(id=17)) == result
    execute.assert_awaited_once_with(17, 'deb-123')


@pytest.mark.asyncio
@pytest.mark.parametrize('debate,user,status', [('invalid', SimpleNamespace(id=17), 400), ('deb-123', None, 401)])
async def test_invalid_or_unauthenticated_request_never_confirms(monkeypatch, debate, user, status):
    execute = AsyncMock()
    monkeypatch.setattr(shadow_engine, 'execute_small_capital_paper', execute)
    with pytest.raises(HTTPException) as exc:
        await confirm_small_capital_paper_endpoint(debate, user)
    assert exc.value.status_code == status
    execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('err,status', [(ValueError('Expired'), 409), (asyncio.TimeoutError(), 503)])
async def test_rejections_are_explicit(monkeypatch, err, status):
    monkeypatch.setattr(shadow_engine, 'execute_small_capital_paper', AsyncMock(side_effect=err))
    with pytest.raises(HTTPException) as exc:
        await confirm_small_capital_paper_endpoint('deb-123', SimpleNamespace(id=17))
    assert exc.value.status_code == status
