// Presentation-only gate. The server always rechecks owned debate, market,
// actual quote, contract validity, wallet/risk limits and duplicate entries.
export function canConfirmSmallCapital({
  debate, latestDebateId, archived = false, authenticated = false,
  marketOpen = false, currentSymbol, now = Date.now(), alreadyEntered = false,
}) {
  if (!authenticated || archived || !marketOpen || alreadyEntered ||
      !debate?.id || debate.id !== latestDebateId ||
      debate.symbol !== 'NIFTY' || currentSymbol !== 'NIFTY') return false;
  const result = debate.quantitative_validation?.small_capital;
  const snapshot = debate.market_snapshot;
  if (!result?.eligible || !result.contract || !snapshot?.session_active ||
      !snapshot.spot_fresh || !['live', 'cached'].includes(snapshot.data_status) ||
      snapshot.data_quality?.mode === 'RECORDED_TEST') return false;
  let timestamp = String(debate.timestamp || '').trim().replace(' IST', '+05:30').replace(' ', 'T');
  if (!timestamp) return false;
  // Legacy timezone-less timestamps in this API represent India time.
  if (!/(Z|[+-]\d{2}:?\d{2})$/i.test(timestamp)) timestamp += '+05:30';
  const age = now - Date.parse(timestamp);
  return Number.isFinite(age) && age >= 0 && age <= 180000;
}
