"""Official MCX 2026 trading holidays must not become phantom candle gaps."""
from datetime import date, datetime, timedelta, time
import pytest
from config import settings, get_session_bounds
from mcx_market import IST, configured_mcx_bounds, historical_mcx_bounds, mcx_session_bounds
from completed_cache import FRAME_INTERVALS, missing_confirmation_window
from quant_engine import expected_starts
from main import _mcx_history_backfill_window

@pytest.mark.parametrize('holiday', ['2026-01-26','2026-04-03','2026-10-02','2026-12-25'])
def test_published_full_day_closures(holiday):
    day=date.fromisoformat(holiday)
    # Both historical and current windows share the same holiday exceptions.
    assert mcx_session_bounds(day,valid_from='2026-01-01',valid_until='2026-12-31') is None
    assert get_session_bounds(day) is None  # Existing NSE behavior remains unchanged.


@pytest.mark.parametrize('holiday', [
    '2026-03-03','2026-03-26','2026-03-31','2026-04-14','2026-05-01',
    '2026-05-28','2026-06-26','2026-09-14','2026-10-20'])
def test_official_evening_only_sessions_preserve_configured_season_close(holiday):
    day=date.fromisoformat(holiday)
    assert mcx_session_bounds(day,valid_from='2026-01-01',valid_until='2026-10-31',closing='23:30')==(time(17),time(23,30))
    # An NSE holiday is not copied as a full closure into MCX.


@pytest.mark.parametrize('holiday',['2026-11-10','2026-11-24'])
def test_official_winter_evening_only_sessions(holiday):
    day=date.fromisoformat(holiday)
    assert configured_mcx_bounds(day)==(time(17),time(23,55))
    before=datetime.combine(day,time(16,29),IST)
    assert not _mcx_history_backfill_window(before,configured_mcx_bounds(before))
    assert _mcx_history_backfill_window(before+timedelta(minutes=1),configured_mcx_bounds(day))
    assert get_session_bounds(day) is None  # NSE is independently closed.
    keys=expected_starts(datetime.combine(day,time(23,56),IST),'15m',historical_mcx_bounds,200)
    same_day=[datetime.fromtimestamp(t,IST) for t in keys if datetime.fromtimestamp(t,IST).date()==day]
    assert len(same_day)==28 and same_day[0].time()==time(17)


def test_morning_only_and_operator_override_precedence():
    assert mcx_session_bounds(date(2026,1,1),valid_from='2026-01-01',valid_until='2026-12-31')==(time(9),time(17))
    day=date(2026,12,25)
    special='2026-12-25=10:00-11:00'
    assert mcx_session_bounds(day,special_sessions=special)==(time(10),time(11))
    assert mcx_session_bounds(day,holidays='2026-12-25',special_sessions=special) is None
    special='2026-11-08=18:00-19:00'  # example explicit operator provision, not a claimed exchange time
    assert mcx_session_bounds(date(2026,11,8)) is None  # no official interval inferred
    assert mcx_session_bounds(date(2026,11,8),special_sessions=special)==(time(18),time(19))
    assert mcx_session_bounds(date(2027,3,13),special_sessions='2027-03-13=18:00-19:00') is None


@pytest.mark.parametrize('now',[
    datetime(2026,10,5,9,10,5,tzinfo=IST),
    datetime(2026,12,28,9,10,5,tzinfo=IST),
])
@pytest.mark.parametrize('frame', ['1m','5m','15m','1h','1d'])
def test_historical_recovery_never_targets_official_holiday_slots(now,frame,monkeypatch):
    monkeypatch.setattr(settings,'MCX_HOLIDAYS','')
    monkeypatch.setattr(settings,'MCX_SPECIAL_SESSIONS','')
    holiday=date(2026,10,2) if now.month==10 else date(2026,12,25)
    assert historical_mcx_bounds(holiday) is None
    slots=expected_starts(now-timedelta(seconds=2),frame,historical_mcx_bounds,200)
    def day_of(slot):
        return slot if frame=='1d' else datetime.fromtimestamp(slot,IST).date()
    assert any(day_of(slot)==holiday-timedelta(days=1) for slot in slots)
    assert all(day_of(slot)!=holiday for slot in slots)
    rows=[dict(time=int(datetime.combine(slot,time(9),IST).timestamp()) if frame=='1d' else slot,
               open=100.,high=101.,low=99.,close=100.,volume=10.) for slot in slots]
    # Cache has every legitimate slot. A closed day cannot cause a REST plan.
    plan=missing_confirmation_window(rows,now,FRAME_INTERVALS[frame],historical_mcx_bounds,
                                     allow_observed=True,known_history_only=True)
    assert not plan['seed'] and not plan['slots']
    # Remove one real slot; the planner only targets that slot, never a holiday.
    missing=slots[-1]
    plan=missing_confirmation_window(rows[:-1],now,FRAME_INTERVALS[frame],historical_mcx_bounds,
                                     allow_observed=True,known_history_only=True)
    assert plan['slots']=={missing}
    assert plan['from'].date()!=holiday
