"""Shared exchange timestamp parser; no broker or database dependencies."""
from datetime import datetime
from zoneinfo import ZoneInfo
IST=ZoneInfo("Asia/Kolkata")

def parse_exchange_quote_time(item):
    """Parse SmartAPI FULL quote exchange feed/trade timestamp if present."""
    raw = item.get("exchFeedTime") or item.get("exchTradeTime")
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%m-%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=IST)
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)
    except ValueError:
        return None

