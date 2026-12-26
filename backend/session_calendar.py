"""Operator-supplied exchange closure dates and optional special sessions; no implied official calendar feed."""
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

IST = ZoneInfo('Asia/Kolkata')


def parse_holidays(value):
    dates = set()
    for raw in str(value or '').split(','):
        raw = raw.strip()
        if raw:
            d = date.fromisoformat(raw)
            if d.isoformat() != raw:
                raise ValueError('Use YYYY-MM-DD exchange closure dates')
            dates.add(d)
    return dates


def parse_special_sessions(value):
    """Parse 'YYYY-MM-DD=HH:MM-HH:MM,...' optional special sessions (e.g., Muhurat)."""
    sessions = {}
    for raw in str(value or '').split(','):
        raw = raw.strip()
        if not raw:
            continue
        if '=' not in raw or '-' not in raw.split('=', 1)[1]:
            raise ValueError('Use YYYY-MM-DD=HH:MM-HH:MM format for special sessions')
        day_s, span = raw.split('=', 1)
        start_s, end_s = span.split('-', 1)
        d = date.fromisoformat(day_s.strip())
        if d.isoformat() != day_s.strip():
            raise ValueError('Use YYYY-MM-DD date in special sessions')
        st = time.fromisoformat(start_s.strip())
        et = time.fromisoformat(end_s.strip())
        if not st < et:
            raise ValueError('Special session start must precede end')
        sessions[d] = (st, et)
    return sessions


def trading_day(now, holidays, special_sessions=None):
    day = now.astimezone(IST).date() if isinstance(now, datetime) else now
    if day in holidays:
        return False
    if special_sessions and day in special_sessions:
        return True
    return day.weekday() < 5


def session_bounds(now, holidays, special_sessions=None, default_open=time(9, 15), default_close=time(15, 30)):
    day = now.astimezone(IST).date() if isinstance(now, datetime) else now
    if day in holidays:
        return None
    if special_sessions and day in special_sessions:
        return special_sessions[day]
    if day.weekday() >= 5:
        return None
    return default_open, default_close


def nse_holidays(extra=''):
    # NSE Capital Market circular NSE/CMTR/71775, 12 Dec 2025.
    # Operator still supplies amendments, special sessions and other years.
    return parse_holidays(extra) | parse_holidays(
        '2026-01-26,2026-03-03,2026-03-26,2026-03-31,2026-04-03,2026-04-14,'
        '2026-05-01,2026-05-28,2026-06-26,2026-09-14,2026-10-02,2026-10-20,'
        '2026-11-10,2026-11-24,2026-12-25') | parse_holidays(
        # NSE/FAOP/78112, December 22, 2026. Muhurat timings not yet announced.
        '2027-01-26,2027-03-10,2027-03-22,2027-03-26,2027-04-14,2027-04-15,'
        '2027-04-19,2027-05-17,2027-06-16,2027-10-29')
