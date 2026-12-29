"""One-time MCX isolation during an operator-requested NIFTY-only test."""
from datetime import datetime
from zoneinfo import ZoneInfo
import os
IST = ZoneInfo("Asia/Kolkata")

def pause_active(now=None):
    value=os.getenv("MCX_REST_PAUSE_UNTIL", "2026-12-29T15:30:00+05:30")
    if not value: return False
    try:
        end=datetime.fromisoformat(value).astimezone(IST)
    except (ValueError,TypeError):
        return True  # invalid explicit pause must fail closed
    now=(now or datetime.now(IST)).astimezone(IST)
    return now.date()==end.date() and now<end

def allow_rest_exchange(exchange):
    return str(exchange or "").upper() != "MCX" or not pause_active()

def filter_quote_exchanges(tokens):
    return {k:v for k,v in tokens.items() if v and allow_rest_exchange(k)}

class McxRestPaused(RuntimeError):
    pass
