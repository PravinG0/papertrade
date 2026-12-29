// A session is acknowledged only after the relevant view refresh succeeds.
export async function refreshSavedDebate(sessionId, lastSeen, views) {
  if (!sessionId) return;
  await Promise.all(Object.entries(views).map(async ([view, refresh]) => {
    if (!refresh || lastSeen[view] === sessionId) return;
    if (await refresh()) lastSeen[view] = sessionId;
  }));
}


// A mismatched ID must not be mistaken for the new scheduler result. A
// demonstrably newer saved manual result also covers the scheduler result.
function savedTime(value) {
  const stamp = String(value || '').trim().replace(' IST', '+05:30').replace(' ', 'T');
  if (!stamp) return NaN;
  return Date.parse(/(Z|[+-]\d{2}:?\d{2})$/i.test(stamp) ? stamp : stamp + '+05:30');
}

export function latestCoversSession(latest, sessionId, completedAt) {
  if (!latest?.id || !sessionId) return false;
  if (latest.id === sessionId) return true;
  const actual = savedTime(latest.timestamp);
  const expected = savedTime(completedAt);
  return Number.isFinite(actual) && Number.isFinite(expected) && actual > expected;
}
