"""Bounded derived candle cache in existing app_kv; never stores live or simulated bars.
Broker history is authoritative; explicitly labelled checked stream observations may supplement paper analysis.
"""
from datetime import datetime, timedelta
import math
import hashlib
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
            if r.get('provenance') in ('websocket_observed','aggregated_websocket','aggregated_rest'):
                result[int(t.timestamp())]['provenance']=r['provenance']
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


def aggregate_candles(rows_5m, target_minutes, bounds, source_minutes=5):
    """Aggregate complete 5m bars into 15m or 60m bars anchored to session start.
    Never fabricates a bar if any underlying 5m slot in the bucket is missing.
    """
    if source_minutes not in (1, 5, 15, 60) or target_minutes not in (5, 15, 60, 1440) or target_minutes <= source_minutes or target_minutes % source_minutes or not rows_5m:
        return []
    step_5m = timedelta(minutes=source_minutes)
    step_target = timedelta(minutes=target_minutes)
    by_ts = {}
    for r in rows_5m:
        try:
            t = int(r['time'])
            by_ts[t] = r
        except (KeyError, TypeError, ValueError):
            continue

    grouped = {}
    for ts, r in by_ts.items():
        dt = datetime.fromtimestamp(ts, IST)
        span = bounds(dt.date())
        if not span:
            continue
        start, end = (datetime.combine(dt.date(), x, IST) for x in span)
        if not start <= dt < end:
            continue
        offset_sec = int((dt - start).total_seconds())
        if offset_sec % int(step_5m.total_seconds()) != 0:
            continue
        bucket_idx = offset_sec // int(step_target.total_seconds())
        b_start = start + timedelta(seconds=bucket_idx * int(step_target.total_seconds()))
        b_end = min(b_start + step_target, end)
        b_key = int(b_start.timestamp())
        grouped.setdefault(b_key, {'start': b_start, 'end': b_end, 'bars': {}})[ 'bars'][ts] = r

    out = []
    for b_key in sorted(grouped):
        info = grouped[b_key]
        expected = math.ceil((info['end'] - info['start']).total_seconds() / (source_minutes * 60))
        if expected <= 0 or len(info['bars']) != expected:
            continue
        ordered = [info['bars'][k] for k in sorted(info['bars'])]
        out.append({
            'time': b_key,
            'open': float(ordered[0]['open']),
            'high': max(float(b['high']) for b in ordered),
            'low': min(float(b['low']) for b in ordered),
            'close': float(ordered[-1]['close']),
            'volume': sum(float(b.get('volume') or 0.0) for b in ordered),
            **({'provenance': 'aggregated_websocket'} if any('websocket' in b.get('provenance','') for b in ordered) else {'provenance':'aggregated_rest'}),
        })
    return out


# Dedicated bounded series for debate underlyings, using existing app_kv schema.
FRAME_SPANS = {'1m':'5d','5m':'15d','15m':'15d','1h':'60d','1d':'1y'}
FRAME_INTERVALS = {'1m':'ONE_MINUTE','5m':'FIVE_MINUTE','15m':'FIFTEEN_MINUTE','1h':'ONE_HOUR','1d':'ONE_DAY'}
FRAME_LIMITS = {'ONE_MINUTE':3000,'FIVE_MINUTE':1800,'FIFTEEN_MINUTE':700,'ONE_HOUR':400,'ONE_DAY':400}

def merge_series(existing, incoming, interval):
    # Native REST > aggregated REST > checked quote observations.
    def rank(r):
        p=r.get('provenance','rest')
        return 0 if 'websocket' in p else 1 if p=='aggregated_rest' else 2
    def key(r):
        return datetime.fromtimestamp(r['time'],IST).date() if interval=='ONE_DAY' else r['time']
    out={}
    for row in [*existing,*incoming]:
        k=key(row)
        if k not in out or rank(row)>=rank(out[k]): out[k]=row.copy()
    return [out[k] for k in sorted(out)][-FRAME_LIMITS.get(interval,8000):]

def candle_slot(row, interval):
    """Use exchange-local date for daily rows, integer start for intraday."""
    return datetime.fromtimestamp(row['time'], IST).date() if interval == 'ONE_DAY' else row['time']


def missing_confirmation_window(rows, now, interval, bounds, *, allow_observed=False, known_history_only=False,
                                newest_minute_gap=False, deferred_slots=()):
    """Return a single contiguous missing/unconfirmed run in the required 200 slots.

    'seed' is true only when no internally valid completed evidence exists.
    Valid WS observations count as existing history, not as REST confirmation.
    Never combine disjoint gaps across a confirmed slot into one broad request.
    The enclosing caller may query up to the end of the last requested candle;
    returned bars must still be filtered to the exact slot keys.
    """
    from quant_engine import candle_diagnostics, expected_starts
    frame=next((f for f,i in FRAME_INTERVALS.items() if i==interval),None)
    if frame is None:
        raise ValueError('Unsupported canonical interval')
    acceptable=(None,'rest','broker_history','aggregated_rest','websocket_observed','aggregated_websocket')
    rows=[r for r in rows if isinstance(r,dict) and r.get('provenance') in acceptable]
    valid=completed(rows,now,interval,bounds)
    cutoff=now-timedelta(seconds=2)
    expected=expected_starts(cutoff,frame,bounds,200)
    # Preserve the old bounded seed behavior only for a completely empty valid
    # cache; otherwise diagnose the exact missing or WS-unconfirmed slots.
    if not valid and not known_history_only:
        return {'seed':True,'slots':set(),'from':None,'to':None}
    if known_history_only and valid:
        # MCX instruments have separate listing histories and the broker master
        # supplies expiry, not listing date. Never assume the contract existed
        # before the earliest actual validated observation. Keep the underlying
        # validator independent: this is a recovery horizon, not a readiness
        # waiver. A cold bounded seed remains available before any history exists.
        broker_slots=[candle_slot(r,interval) for r in valid if 'websocket' not in r.get('provenance','')]
        oldest=min(broker_slots or [candle_slot(r,interval) for r in valid])
        expected=[slot for slot in expected if slot>=oldest]
    confirmed=[r for r in rows if allow_observed or 'websocket' not in r.get('provenance','')]
    # completed() excludes malformed, off-grid, incomplete or future bars.
    valid_confirmed={candle_slot(r,interval) for r in valid if allow_observed or 'websocket' not in r.get('provenance','')}
    diag=candle_diagnostics(confirmed,cutoff,frame,bounds)
    missing=set(diag['missing_keys']) | (set(expected)-valid_confirmed)
    # Optional exact MCX minute policy. Return all actual missing keys in
    # the bounded horizon for the caller's retry bookkeeping, without
    # changing any default NIFTY or non-minute recovery behavior.
    details={}
    if newest_minute_gap:
        if interval != 'ONE_MINUTE' or not known_history_only:
            raise ValueError('Newest minute gap policy requires an exact futures minute horizon')
        missing &= set(expected)
        details['missing_slots']=missing.copy()
        eligible=missing-set(deferred_slots)
        # Keep the first genuinely cold seed bounded as before. Once data
        # exists (or an empty seed is deferred), repair newest actual gaps.
        newest=bool(valid or deferred_slots)
    else:
        # For NIFTY a fresh, still-provisional WebSocket interval is not yet
        # a confirmed gap. A deferred slot must not expand adjacent requests.
        eligible=missing-set(deferred_slots)
        newest=False
    run=[]
    for slot in reversed(expected) if newest else expected:
        if slot in eligible:
            # Across midnight/closed sessions, adjacent expected keys are
            # not a contiguous 1-minute interval; never span that break.
            if newest and run and run[-1]-slot != 60:
                break
            run.append(slot)
        elif run:
            break
    if newest:
        run.reverse()
    if not run:
        return {'seed':False,'slots':set(),'from':None,'to':None,**details}
    def start(slot):
        if interval == 'ONE_DAY':
            return datetime.combine(slot,bounds(slot)[0],IST)
        return datetime.fromtimestamp(slot,IST)
    first,last=start(run[0]),start(run[-1])
    session_end=datetime.combine(last.date(),bounds(last.date())[1],IST)
    end=session_end if interval == 'ONE_DAY' else min(last+timedelta(minutes=MINUTES[interval]),session_end)
    return {'seed':not valid,'slots':set(run),'from':first,'to':min(end,now),**details}


def series_storage_key(key):
    # app_kv.key is VARCHAR(64); raw MCX contract keys can exceed that length.
    return 'market-candles-v623:'+hashlib.sha256(key.encode()).hexdigest()[:40]

async def load_series(key):
    from mcx_storage import read
    entry=await read(series_storage_key(key),dict)
    return entry or await load(key)

async def save_series(key,rows,fetched,interval,broker_fetched=None):
    from mcx_storage import edit
    async with edit(series_storage_key(key),dict) as data:
        data['series_key']=key
        existing=data.get('rows',[])
        from config import INDEX_CONFIG, get_session_bounds
        nifty=INDEX_CONFIG['NIFTY']
        nifty_series=key.startswith(f"{nifty['exchange']}_{nifty['token']}_")
        mcx_series=key.startswith('MCX_') and 'FUT_' in key
        if nifty_series or mcx_series:
            if mcx_series:
                from mcx_market import historical_mcx_bounds
                bounds=historical_mcx_bounds
            else:
                bounds=get_session_bounds
            # Never let a delayed checkpoint overwrite valid confirmed history
            # already committed by another worker. A broker row may still
            # replace an observed WebSocket candle in the same slot.
            valid=completed(existing,datetime.fromtimestamp(data.get('fetched') or fetched,IST),interval,bounds)
            confirmed={candle_slot(r,interval) for r in valid if 'websocket' not in r.get('provenance','')}
            rows=[r for r in rows if candle_slot(r,interval) not in confirmed]
        data['rows']=merge_series(existing,rows,interval)
        data['fetched']=max(fetched,data.get('fetched',0))
        if broker_fetched is not None: data['broker_fetched']=max(broker_fetched,data.get('broker_fetched',0))
