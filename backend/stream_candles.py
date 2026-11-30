"""Conservative quote-derived minute observations (not exchange trade-by-trade OHLC).
Only tracked underlyings, complete observed intervals, no gap filling. REST wins.
"""
from datetime import datetime, timedelta
from completed_cache import IST
import math

class StreamCandles:
    def __init__(self, max_gap=10, edge=2):
        self.max_gap, self.edge = max_gap, edge
        self.keys = set()
        self.partial = {}
        self.previous = {}
        self.closed = {}
        self.rejected = 0

    def track(self, key):
        self.keys.add(key)
        # Bound number of tracked futures/indices across contract rollover.
        if len(self.keys) > 8:
            old = next(k for k in self.keys if k != key)
            self.keys.remove(old)
            for store in (self.partial, self.previous, self.closed): store.pop(old, None)

    def reset(self, key=None):
        if key is None:
            self.partial.clear(); self.previous.clear()
        else:
            self.partial.pop(key, None); self.previous.pop(key, None)

    def ingest(self, key, quote, bounds):
        if key not in self.keys: return
        try:
            ts, p = float(quote['_feed_epoch']), float(quote['ltp'])
            if not math.isfinite(ts) or not math.isfinite(p) or p <= 0: return
            dt = datetime.fromtimestamp(ts, IST)
            span = bounds(dt.date())
            if not span: return
            start, end = (datetime.combine(dt.date(), t, IST).timestamp() for t in span)
            if not start <= ts < end: return
            bucket = int(start + int((ts-start)//60)*60)
            volume = float(quote['tradeVolume']) if key[0] == 'MCX' else None
            if volume is not None and (not math.isfinite(volume) or volume < 0):
                self.reset(key); return
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            self.reset(key); return
        prev = self.previous.get(key)
        if prev and ts < prev[0]: return
        old = self.partial.get(key)
        if old and old['time'] != bucket:
            # A following tick must bracket the boundary; session-close minute is
            # recovered by REST, not invented from a missing closing tick.
            finish = old['time'] + 60
            if (old['good'] and 0 <= ts-finish <= self.edge and
                0 <= finish-old['last'] <= self.edge and ts-old['last'] <= self.max_gap):
                row = {k:old[k] for k in ('time','open','high','low','close','volume')}
                row['provenance'] = 'websocket_observed'
                rows = self.closed.setdefault(key, [])
                rows.append(row); del rows[:-2000]
            else: self.rejected += 1
            old = None
        if old is None:
            good = ts-bucket <= self.edge
            # MCX requires an observed pre-boundary volume baseline; never
            # assign session cumulative volume to the first observed minute.
            delta = 0.0
            if volume is not None:
                good = good and bool(prev and prev[1] is not None and
                    0 <= bucket-prev[0] <= self.edge and ts-prev[0] <= self.max_gap and volume >= prev[1])
                if good: delta = volume-prev[1]
            self.partial[key] = dict(time=bucket,open=p,high=p,low=p,close=p,volume=delta,last=ts,good=good)
        else:
            old['good'] &= ts-old['last'] <= self.max_gap
            if volume is not None:
                if not prev or prev[1] is None or volume < prev[1]: old['good'] = False
                else: old['volume'] += volume-prev[1]
            old.update(high=max(old['high'],p),low=min(old['low'],p),close=p,last=ts)
        self.previous[key] = (ts,volume)

    def rows(self,key):
        return [r.copy() for r in self.closed.get(key, [])]
