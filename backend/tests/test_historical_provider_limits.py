"""Offline tests for published Angel One historical request ceilings."""
import pytest
from api_quota import BROKER_LIMITS, RollingQuota

@pytest.mark.parametrize('window,limit', [(1, 2), (60, 40), (3600, 2000)])
def test_historical_windows_match_smartapi_and_deny_at_capacity(window, limit):
    quota = RollingQuota(clock=lambda: 10000.0)
    assert dict(BROKER_LIMITS['historical'])[window] == limit
    now=10000.0
    # An existing persisted counter at its original ceiling must be honored
    # after an upgrade, not reset or discarded.
    spacing=window/(limit+1)
    attempts=[now-(i+1)*spacing for i in range(limit)]
    state={'historical': {'attempts': attempts, 'cooldown': 0, 'denied': 0, 'rate_errors': 0}}
    before=list(attempts)
    assert quota.reserve(state,'historical',now)>0
    assert state['historical']['attempts']==before
    assert state['historical']['denied']==1
    assert quota.summary(state)['historical']['windows'][str(window)]['limit']==limit
    assert quota.reserve(state,'historical',now+window+1)==0

def test_reduced_limits_preserve_other_endpoint_budgets():
    assert BROKER_LIMITS['auth']==((1,1),(60,12),(3600,120))
    assert BROKER_LIMITS['quote']==((1,1),(60,55),(3600,3300))
