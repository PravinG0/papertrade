"""Bounded derived candle cache in existing app_kv; never stores live or simulated bars.
Only the broker's historical endpoint can promote a bar to completed evidence.
"""
from datetime import datetime, timedelta
import math
from zoneinfo import ZoneInfo
IST=ZoneInfo('Asia/Kolkata')
MINUTES={'ONE_MINUTE':1,'THREE_MINUTE':3,'FIVE_MINUTE':5,'TEN_MINUTE':10,'FIFTEEN_MINUTE':15,'THIRTY_MINUTE':30,'ONE_HOUR':60,'ONE_DAY':1440}
KEY='derived-completed-candles-v621'
MAX_ROWS=8000
MAX_KEYS=16


def completed(rows, asof, interval, bounds):
    """Respect special sessions and partial final bars. A 2s publication grace is conservative."""
    step=timedelta(minutes=MINUTES[interval]); result={}
    for r in rows:
        try:
            t=datetime.fromtimestamp(int(r['time']),IST)
            span=bounds(t.date())
            if not span: continue
            start,end=(datetime.combine(t.date(),x,IST) for x in span)
            if interval=='ONE_DAY': finish=end
            else:
                if not start<=t<end or (t-start).total_seconds()%step.total_seconds(): continue
                finish=min(t+step,end)
            if finish+timedelta(seconds=2)>asof or t>asof: continue
            o,h,l,c,v=(float(r[k]) for k in ('open','high','low','close','volume'))
            if not all(math.isfinite(x) for x in (o,h,l,c,v)) or min(o,h,l,c)<=0 or v<0 or l>min(o,c) or h<max(o,c): continue
            result[int(t.timestamp())]={'time':int(t.timestamp()),'open':o,'high':h,'low':l,'close':c,'volume':v}
        except (KeyError,ValueError,TypeError,OverflowError,OSError): continue
    return [result[k] for k in sorted(result)]


def last_expected(asof,interval,bounds):
    """Return the latest completed bar key (date for daily, epoch for intraday)."""
    step=timedelta(minutes=MINUTES[interval]); now=asof-timedelta(seconds=2)
    for offset in range(14):
        day=now.date()-timedelta(days=offset); span=bounds(day)
        if not span: continue
        start,end=(datetime.combine(day,x,IST) for x in span)
        if interval=='ONE_DAY':
            if end<=now: return day
        else:
            cursor=start; last=None
            while cursor<end and min(cursor+step,end)<=now:
                last=int(cursor.timestamp()); cursor+=step
            if last is not None: return last
    return None


def current(rows,now,interval,bounds):
    if not rows: return False
    expected=last_expected(now,interval,bounds)
    actual=datetime.fromtimestamp(rows[-1]['time'],IST).date() if interval=='ONE_DAY' else rows[-1]['time']
    return expected is not None and expected==actual


def retain(data,key,rows,fetched):
    data.pop(key,None)
    data[key]={'fetched':fetched,'rows':rows[-MAX_ROWS:]}
    while len(data)>MAX_KEYS or sum(len(v['rows']) for v in data.values())>MAX_ROWS:
        data.pop(next(iter(data)))


async def load(key):
    from mcx_storage import read
    return (await read(KEY,dict)).get(key)


async def save(key,rows,fetched):
    from mcx_storage import edit
    async with edit(KEY,dict) as data:
        retain(data,key,rows,fetched)
