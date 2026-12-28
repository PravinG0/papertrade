"""Paper-analysis readiness, deliberately separate from execution validation.

All five frames remain visible. No interpolation, gap filling, or relaxed trade
eligibility. The existing strict validator is always evaluated first.
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from quant_engine import FRAMES, candle_diagnostics, frame_features, nifty_ws_research_only

PUBLICATION_GRACE_SECONDS = {'1m': 45, '5m': 90, '15m': 90, '1h': 120, '1d': 600}


def analysis_frame(rows, now, frame, bounds):
    strict = candle_diagnostics(rows, now-timedelta(seconds=2), frame, bounds)
    info = {k: strict[k] for k in ('coverage', 'expected', 'consecutive', 'missing_timestamps', 'invalid_timestamps')}
    if strict['status'] == 'READY':
        return strict['rows'], dict(info, status='FULL', reason=None)
    # Newly listed futures contracts (<50 trading days since listing) with 100% daily coverage
    if (frame == '1d' and 15 <= strict['expected'] < 50
            and strict['coverage'] == strict['expected']
            and strict['consecutive'] == strict['expected']
            and not strict['invalid_timestamps']):
        from quant_engine import candle_diagnostics as _cd
        full_1d = _cd(rows, now - timedelta(seconds=2), frame, bounds, minimum=strict['expected'])
        if full_1d['status'] == 'READY':
            return full_1d['rows'], dict(info, status='FULL', reason=None)
    # Only a bounded publication delay may make the immediately previous
    # completed bar the analysis cutoff. Never stitch across recent gaps.
    grace = candle_diagnostics(rows, now-timedelta(seconds=PUBLICATION_GRACE_SECONDS[frame]), frame, bounds)
    if (not strict['invalid_timestamps'] and grace['latest_expected'] != strict['latest_expected'] and grace['status'] == 'READY'
            and grace['consecutive'] >= 50 and grace['expected']
            and grace['coverage'] / grace['expected'] >= .95):
        return grace['rows'][-grace['consecutive']:], dict(info, status='PARTIAL', reason=f'{frame}: latest completed bar within publication grace; analysis only.')
    return [], dict(info, status='UNAVAILABLE', reason=(f'{frame}: {strict["consecutive"]} consecutive, '
        f'coverage {strict["coverage"]}/{strict["expected"]}; indicators withheld until recovery.'))


def assess_analysis_frames(raw, now, bounds, *, research_only_ws=False, paper_ws=False):
    """Return selected real bars, features, and persisted quality metadata.

    5m is the existing primary indicator series and must remain usable; at
    least one broader intraday frame is necessary for useful context. Optional
    unavailable frames stay UNKNOWN, regardless of overall coverage.
    """
    selected, features, details = {}, {}, {}
    for frame in FRAMES:
        rows=raw.get(frame, [])
        # Prefer fully validated broker history when available. Only use observed
        # bars for research when broker-confirmed evidence cannot cover this frame.
        bars, detail = analysis_frame(rows, now, frame, bounds)
        if research_only_ws and any('websocket' in r.get('provenance','') for r in rows):
            confirmed=[r for r in rows if 'websocket' not in r.get('provenance','')]
            strict_bars, strict_detail=analysis_frame(confirmed,now,frame,bounds)
            if strict_detail['status']=='FULL':
                bars,detail=strict_bars,strict_detail
            elif any('websocket' in r.get('provenance','') for r in bars):
                detail={**detail,'reason':f'{frame}: observed WebSocket candles are research-only until Angel One historical REST confirms them.',
                        'websocket_research_only':True}
        selected[frame], details[frame] = bars, detail
        features[frame] = (dict(frame_features(bars), quality=detail['status']) if bars else
                           {'direction': 'UNKNOWN', 'count': 0, 'quality': 'UNAVAILABLE', 'reason': detail['reason']})
    warnings = [v['reason'] for v in details.values() if v['reason']]
    usable = bool(selected['5m'] and (selected['15m'] or selected['1h']))
    research_only=any(v.get('websocket_research_only') for v in details.values())
    observed = [r for bars in selected.values() for r in bars if 'websocket' in r.get('provenance','')]
    # Only explicitly tagged completed quote-derived candles and strict FULL data
    # may qualify for paper execution. Never promote provenance to broker history.
    eligible = bool(paper_ws and observed and not research_only and not warnings and usable
                    and all(r.get('provenance') in ('websocket_observed','aggregated_websocket') for r in observed))
    quality = 'INVALID' if not usable else ('PARTIAL' if warnings else 'FULL')
    return selected, features, {'status': quality, 'frames': details, 'warnings': warnings,
                                'analysis_only': quality != 'FULL', 'websocket_research_only':research_only,
                                'websocket_paper_eligible':eligible}


def require_analysis_frames(raw, now, bounds, *, research_only_ws=False, paper_ws=False):
    selected, features, quality = assess_analysis_frames(raw, now, bounds, research_only_ws=research_only_ws, paper_ws=paper_ws)
    if quality['status'] == 'INVALID':
        raise ValueError('Market data not ready for analysis: usable 5m and at least one of 15m/1h required. ' + ' '.join(quality['warnings']))
    return selected, features, quality


def is_analysis_only(snapshot):
    """Legacy snapshots have no policy metadata; existing rules still apply."""
    quality = snapshot.get('data_quality') if isinstance(snapshot, dict) else getattr(snapshot, 'data_quality', None)
    values=snapshot if isinstance(snapshot,dict) else {'symbol':getattr(snapshot,'symbol',None),'candle_provenance':getattr(snapshot,'candle_provenance',None),'data_quality':quality}
    return bool(nifty_ws_research_only(values) or (quality and (quality.get('analysis_only') or quality.get('status') != 'FULL')))


def recorded_analysis_frames(raw, now, bounds):
    """Pin closed-market testing to the last real completed 5m candle, never wall-clock prices."""
    from completed_cache import completed
    ist = ZoneInfo('Asia/Kolkata')
    real = [r for r in raw.get('5m', []) if r.get('provenance') in (None, 'rest', 'broker_history', 'websocket_observed', 'aggregated_websocket', 'aggregated_rest')]
    bars = completed(real, now, 'FIVE_MINUTE', bounds)
    if not bars:
        raise ValueError('Closed-market testing requires recorded completed 5m history; wait for cache recovery.')
    last_start = datetime.fromtimestamp(bars[-1]['time'], ist)
    end = min(last_start + timedelta(minutes=5), datetime.combine(last_start.date(), bounds(last_start.date())[1], ist))
    # Require real recorded history; no simulated candles and no pretending this is current.
    if now - end > timedelta(days=7):
        raise ValueError('Recorded market history is older than seven days; refresh the historical cache.')
    cutoff = end + timedelta(seconds=2)
    allowed = {f:[r for r in rows if r.get('provenance') in (None, 'rest', 'broker_history', 'websocket_observed', 'aggregated_websocket', 'aggregated_rest')] for f,rows in raw.items()}
    selected, features, quality = require_analysis_frames(allowed, cutoff, bounds)
    if selected['5m'][-1]['time'] != bars[-1]['time']:
        raise ValueError('Recorded cutoff candle is invalid; wait for cache recovery.')
    quality = {**quality, 'status':'PARTIAL', 'analysis_only':True, 'mode':'RECORDED_TEST', 'recorded_as_of':end.isoformat(),
        'warnings':['Closed or unverified market session: recorded candle prices only, not live quotes. Option chain, OI and current volatility unavailable. All execution blocked.'] + quality['warnings']}
    return selected, features, quality, end
