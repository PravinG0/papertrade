from datetime import datetime, time
from zoneinfo import ZoneInfo
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import TimeoutError as DatabasePoolTimeout

from main import _warmup_exchange_open, database_pool_timeout_handler


def test_warmup_only_inside_configured_session():
    day = datetime(2026, 12, 25, 9, 15, tzinfo=ZoneInfo('Asia/Kolkata'))
    bounds = (time(9, 15), time(15, 30))
    assert _warmup_exchange_open(day, bounds)
    assert not _warmup_exchange_open(day.replace(hour=15, minute=30), bounds)
    assert not _warmup_exchange_open(day.replace(hour=8), bounds)
    assert not _warmup_exchange_open(day, None)


@pytest.mark.asyncio
async def test_saturated_pool_reports_retryable_without_sensitive_details():
    request = SimpleNamespace(method='GET', url=SimpleNamespace(path='/api/trading/state'))
    response = await database_pool_timeout_handler(request, DatabasePoolTimeout('internal pool details'))
    assert response.status_code == 503
    assert response.headers['retry-after'] == '10'
    assert b'internal pool details' not in response.body
