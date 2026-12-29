import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import { refreshSavedDebate, latestCoversSession } from '../src/utils/debateRefresh.js';

test('failed or busy refresh remains pending, successful view not refetched', async () => {
  const seen = {};
  let chat = 0, history = 0;
  const views = { chat: async () => ++chat > 1, history: async () => { ++history; return true; } };
  await refreshSavedDebate('s-11', seen, views);
  assert.deepEqual(seen, { history: 's-11' });
  await refreshSavedDebate('s-11', seen, views);
  assert.deepEqual(seen, { history: 's-11', chat: 's-11' });
  await refreshSavedDebate('s-11', seen, views);
  assert.equal(chat, 2);
  assert.equal(history, 1);
});
test('an unopened history view is not acknowledged until actually refreshed', async () => {
  const seen = {};
  await refreshSavedDebate('s-11', seen, { chat: async () => true, history: null });
  assert.deepEqual(seen, { chat: 's-11' });
  await refreshSavedDebate('s-11', seen, { chat: null, history: async () => true });
  assert.deepEqual(seen, { chat: 's-11', history: 's-11' });
});

test('an older/missing saved ID never acknowledges a scheduler result', async () => {
  const seen = {};
  const expectedId = 's-11';
  const completedAt = '2026-12-28T11:06:11+05:30';
  const stale = { id: 's-10', timestamp: '2026-12-28 10:56:11 IST' };
  const matching = { id: expectedId, timestamp: '2026-12-28 11:06:00 IST' };
  const newer = { id: 'manual', timestamp: '2026-12-28 11:07:00 IST' };
  assert.equal(latestCoversSession(null, expectedId, completedAt), false);
  assert.equal(latestCoversSession(stale, expectedId, completedAt), false);
  assert.equal(latestCoversSession(matching, expectedId, completedAt), true);
  assert.equal(latestCoversSession(newer, expectedId, completedAt), true);
  await refreshSavedDebate(expectedId, seen, { chat: async () => latestCoversSession(stale, expectedId, completedAt) });
  assert.deepEqual(seen, {});
  await refreshSavedDebate(expectedId, seen, { chat: async () => latestCoversSession(matching, expectedId, completedAt) });
  assert.equal(seen.chat, expectedId);
});

test('scheduler start only resets per-view object, never acknowledges a string session ID', () => {
  const component = fs.readFileSync(new URL('../src/components/DebateArena.jsx', import.meta.url), 'utf8');
  const writes = Array.from(component.matchAll(/lastSessionRef\.current\s*=\s*([^;]+);/g), m => m[1].trim());
  assert.deepEqual(writes, ['{ chat: null, history: null }']);
  assert.ok(component.includes('useRef({ chat: null, history: null })'));
  assert.ok(component.includes('fetchLatest(symbolRef.current, true, s.last_session_id, s.last_run)'));
  assert.ok(component.includes('fetchHistoryList(false, s.last_session_id)'));
});
