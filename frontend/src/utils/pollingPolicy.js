import { useEffect, useState } from 'react';

export function usePageVisible() {
  const [visible, setVisible] = useState(() => typeof document === 'undefined' || !document.hidden);
  useEffect(() => {
    const onChange = () => setVisible(!document.hidden);
    document.addEventListener('visibilitychange', onChange);
    return () => document.removeEventListener('visibilitychange', onChange);
  }, []);
  return visible;
}

// Never replace a healthy WebSocket's live ticks with a regular REST loop.
export function shouldPollMarket(visible, marketOpen, lastLiveTick, now = Date.now()) {
  return Boolean(visible && marketOpen && (!lastLiveTick || now - lastLiveTick > 12000));
}

export function shouldPollReplay(visible, replayActive) {
  return Boolean(visible && replayActive);
}

export function schedulerPollInterval(visible, running, marketOpen, marketHoursOnly) {
  if (!visible) return 0;
  return running && (marketOpen || !marketHoursOnly) ? 15000 : 60000;
}

// The WebSocket carries open interest, prices and volume, not Greeks or
// a recentered contract list. Permit metadata refresh at most once per 2 min.
export function shouldRefreshOptionChain(visible, marketOpen, replayActive, fullyStreaming, snapshotNeeded, elapsedMs) {
  if (!visible || (!marketOpen && !replayActive)) return false;
  if (replayActive || !fullyStreaming) return elapsedMs >= 15000;
  return Boolean(snapshotNeeded && elapsedMs >= 120000);
}

// MCX market status must still be checked occasionally outside a session so
// a newly opened exchange session is detected without a manual page reload.
export function mcxPollInterval(visible, marketOpen, fullyStreaming, kind) {
  if (!visible) return 0;
  if (!marketOpen) return kind === 'market' || kind === 'debate' ? 60000 : 0;
  if (kind === 'market') return fullyStreaming ? 60000 : 15000;
  if (kind === 'wallet') return 15000;
  if (kind === 'candles') return 60000;
  return 5000;
}
