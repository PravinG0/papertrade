"""Conservative quote-derived minute observations (not exchange trade-by-trade OHLC).
Only tracked underlyings, complete observed intervals, no gap filling. REST wins.
"""
from datetime import datetime, timedelta
from completed_cache import IST
from config import INDEX_CONFIG
import math
import logging

LOG = logging.getLogger(__name__)
_NIFTY_KEY = (INDEX_CONFIG['NIFTY']['exchange'], str(INDEX_CONFIG['NIFTY']['token']))

class StreamCandles:
    def __init__(self, max_gap=10, edge=2):
        self.max_gap, self.edge = max_gap, edge
        self.keys = set()
        self.partial = {}
        self.previous = {}
        self.closed = {}
        self.bar_meta = {}
        self.rejected = 0
        self.rejected_by_reason = {}
        self.dropped_out_of_order = 0
        self.dropped_invalid = 0
        self.dropped_out_of_session = 0

    def _reject(self, key, bucket, reason):
        self.rejected += 1
        self.rejected_by_reason[reason] = self.rejected_by_reason.get(reason, 0) + 1
        if key[0] == 'MCX':
            LOG.info('MCX_WS_MINUTE_REJECTED slot_ist=%s reason=%s',
                     datetime.fromtimestamp(bucket, IST).isoformat(), reason)
        elif key == _NIFTY_KEY:
            LOG.info('NIFTY_WS_MINUTE_REJECTED slot_ist=%s reason=%s',
                     datetime.fromtimestamp(bucket, IST).isoformat(), reason)

    def track(self, key):
        self.keys.add(key)
        # Bound number of tracked futures/indices across contract rollover.
        if len(self.keys) > 8:
            # NIFTY is a permanent underlying; transient futures/index
            # tracking may not evict its accumulator and lose a minute.
            old = next(k for k in self.keys if k != key and k != _NIFTY_KEY)
            self.keys.remove(old)
            for store in (self.partial, self.previous, self.closed, self.bar_meta): store.pop(old, None)

    def reset(self, key=None):
        # A disconnect or unsubscribe can lose an in-progress minute even
        # though the completed observation buffer is retained. Record the
        # specific NIFTY slot, but do not promote that partial data to history.
        if key is None or key == _NIFTY_KEY:
            partial = self.partial.get(_NIFTY_KEY)
            if partial:
                self.rejected_by_reason['stream_reset'] = self.rejected_by_reason.get('stream_reset', 0) + 1
                LOG.info('NIFTY_WS_PARTIAL_DISCARDED slot_ist=%s reason=stream_reset',
                         datetime.fromtimestamp(partial['time'], IST).isoformat())
        if key is None:
            self.partial.clear(); self.previous.clear()
        else:
            self.partial.pop(key, None); self.previous.pop(key, None)

    def ingest(self, key, quote, bounds):
        if key not in self.keys: return
        try:
            ts, p = float(quote['_feed_epoch']), float(quote['ltp'])
            if not math.isfinite(ts) or not math.isfinite(p) or p <= 0:
                self.dropped_invalid += 1
                return
            dt = datetime.fromtimestamp(ts, IST)
            span = bounds(dt.date())
            if not span:
                self.dropped_out_of_session += 1
                return
            start, end = (datetime.combine(dt.date(), t, IST).timestamp() for t in span)
            if not start <= ts < end:
                self.dropped_out_of_session += 1
                return
            bucket = int(start + int((ts-start)//60)*60)
            volume = float(quote['tradeVolume']) if key[0] == 'MCX' else None
            if volume is not None and (not math.isfinite(volume) or volume < 0):
                self.dropped_invalid += 1
                self.reset(key); return
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            self.dropped_invalid += 1
            self.reset(key); return
        prev = self.previous.get(key)
        if prev and ts < prev[0]:
            self.dropped_out_of_order += 1
            active_partial = self.partial.get(key)
            if active_partial is not None:
                active_partial['late_ticks'] = active_partial.get('late_ticks', 0) + 1
            return
        # On MCX a pair of adjacent feed observations with identical cumulative
        # traded volume and LTP proves no intervening trade was observed. The
        # boundary may be between those two ticks, not exactly +/- two seconds.
        # Retain the existing maximum tick gap and never synthesize whole bars.
        quiet_boundary = (volume is not None and volume > 0 and prev is not None and
                          prev[1] == volume and prev[2] == p and
                          0 <= ts-prev[0] <= self.max_gap)
        old = self.partial.get(key)
        if old and old['time'] != bucket:
            # A following tick must bracket the boundary; session-close minute is
            # recovered by REST, not invented from a missing closing tick.
            finish = old['time'] + 60
            bracketed = (0 <= ts-finish <= self.edge and
                         0 <= finish-old['last'] <= self.edge)
            proven_quiet = (quiet_boundary and bucket == finish and
                            old['last'] < finish <= ts)
            if (old['good'] and (bracketed or proven_quiet) and
                ts-old['last'] <= self.max_gap):
                row = {k:old[k] for k in ('time','open','high','low','close','volume')}
                row['provenance'] = 'websocket_observed'
                rows = self.closed.setdefault(key, [])
                rows.append(row); del rows[:-2000]
                meta_map = self.bar_meta.setdefault(key, {})
                meta_map[old['time']] = {
                    'ticks': old.get('ticks', 1),
                    'max_gap_s': round(old.get('max_gap_s', 0.0), 3),
                    'open_edge_s': round(old.get('open_edge_s', 0.0), 3),
                    'close_edge_s': round(max(0.0, finish - old['last']), 3),
                    'late_ticks': old.get('late_ticks', 0),
                }
                if len(meta_map) > 200:
                    for oldest_k in sorted(meta_map)[:-200]:
                        meta_map.pop(oldest_k, None)
            else: self._reject(key, old['time'], old.get('invalid_reason') or 'unconfirmed_closing_boundary')
            old = None
        if old is None:
            good = ts-bucket <= self.edge
            invalid_reason = None if good else 'unconfirmed_opening_boundary'
            # MCX requires an observed pre-boundary volume baseline; never
            # assign session cumulative volume to the first observed minute.
            delta = 0.0
            if volume is not None:
                baseline = bool(prev and prev[1] is not None and
                    0 <= bucket-prev[0] <= self.edge and ts-prev[0] <= self.max_gap and volume >= prev[1])
                # A quiet pair spanning the opening boundary proves a zero
                # volume increment there; it must originate in the same session.
                quiet_open = (quiet_boundary and prev[0] >= start and
                              bucket-60 <= prev[0] < bucket <= ts)
                good = (good and baseline) or quiet_open
                invalid_reason = None if good else 'unconfirmed_opening_volume_or_boundary'
                if good: delta = volume-prev[1]
            self.partial[key] = dict(time=bucket,open=p,high=p,low=p,close=p,volume=delta,last=ts,good=good,
                                     invalid_reason=invalid_reason,ticks=1,max_gap_s=0.0,
                                     open_edge_s=max(0.0,ts-bucket),late_ticks=0)
        else:
            gap = ts - old['last']
            if gap > old.get('max_gap_s', 0.0):
                old['max_gap_s'] = gap
            old['ticks'] = old.get('ticks', 1) + 1
            if gap > self.max_gap:
                old['good'] = False
                old['invalid_reason'] = old['invalid_reason'] or 'observed_tick_gap'
            if volume is not None:
                if not prev or prev[1] is None or volume < prev[1]:
                    old['good'] = False
                    old['invalid_reason'] = old['invalid_reason'] or 'missing_or_reset_volume'
                else: old['volume'] += volume-prev[1]
            old.update(high=max(old['high'],p),low=min(old['low'],p),close=p,last=ts)
        self.previous[key] = (ts,volume,p)

    def rows(self,key):
        return [r.copy() for r in self.closed.get(key, [])]

    def get_bar_meta(self, key, bucket):
        meta = self.bar_meta.get(key, {}).get(bucket)
        return meta.copy() if meta else None

    def diagnostics(self, key=None):
        closed_count = len(self.closed.get(key, [])) if key is not None else sum(map(len, self.closed.values()))
        return {
            'closed_minutes': closed_count,
            'rejected_minutes': self.rejected,
            'rejected_by_reason': dict(self.rejected_by_reason),
            'dropped_out_of_order': self.dropped_out_of_order,
            'dropped_invalid': self.dropped_invalid,
            'dropped_out_of_session': self.dropped_out_of_session,
        }
