import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';

// Load runDebate logic in isolation by evaluating the polling helper with a mock `api`
const apiSrc = fs.readFileSync(path.resolve('src/api.js'), 'utf8');

function buildRunner(mockApi, timers = { Date, setTimeout, clearTimeout }) {
  // Extract from `_isTransientNetworkError` through `export const runDebate`
  const startIdx = apiSrc.indexOf('const _isTransientNetworkError');
  const endIdx = apiSrc.indexOf('export const getLatestDebate');
  assert.ok(startIdx !== -1 && endIdx > startIdx, 'runDebate block must exist in src/api.js');
  const slice = apiSrc.slice(startIdx, endIdx).replace(/export const runDebate/, 'const runDebate');
  const wrapped = `(function(api, crypto, setTimeout, clearTimeout, Date) {\n${slice}\nreturn { runDebate };\n})`;
  const fn = vm.runInThisContext(wrapped);
  return fn(mockApi, globalThis.crypto, timers.setTimeout, timers.clearTimeout, timers.Date).runDebate;
}

test('runDebate survives transient polling timeouts and completes with same job_id', async () => {
  let polls = 0;
  const stages = [];
  const mockApi = {
    async post(url, body) {
      assert.equal(url, '/debate/start');
      assert.ok(body.request_id);
      return { data: { job_id: 'job-123', status: 'QUEUED', stage: 'QUEUED' } };
    },
    async get(url) {
      assert.equal(url, '/debate/job/job-123');
      polls += 1;
      if (polls <= 2) {
        const err = new Error('timeout of 15000ms exceeded');
        err.code = 'ECONNABORTED';
        throw err;
      }
      return { data: { job_id: 'job-123', status: 'COMPLETED', stage: 'COMPLETED', session: { id: 's-1', judge: { verdict: 'NO_TRADE' } } } };
    },
  };
  const runDebate = buildRunner(mockApi);
  const res = await runDebate('NIFTY', (p) => stages.push(p.stage), { maxPollRetries: 5, deadlineMs: 30000 });
  assert.equal(res.data.id, 's-1');
  assert.ok(stages.includes('CONNECTING'));
  assert.ok(stages.includes('RECONNECTING'));
});

test('runDebate recovers lost /debate/start response via /debate/active', async () => {
  let recovered = false;
  const stages = [];
  const mockApi = {
    async post(url) {
      assert.equal(url, '/debate/start');
      const err = new Error('timeout of 15000ms exceeded');
      err.code = 'ECONNABORTED';
      throw err;
    },
    async get(url) {
      if (url === '/debate/active') {
        recovered = true;
        return { data: { job_id: 'job-rec-9', status: 'RUNNING', stage: 'BULL_ANALYZING' } };
      }
      assert.equal(url, '/debate/job/job-rec-9');
      return { data: { job_id: 'job-rec-9', status: 'COMPLETED', stage: 'COMPLETED', session: { id: 's-rec' } } };
    },
  };
  const runDebate = buildRunner(mockApi);
  const res = await runDebate('NIFTY', (p) => stages.push(p.stage), { maxPollRetries: 3, deadlineMs: 30000 });
  assert.equal(recovered, true);
  assert.equal(res.data.id, 's-rec');
  assert.ok(stages.includes('RECOVERING'));
});

test('runDebate aborts cleanly when AbortSignal triggers', async () => {
  const controller = new AbortController();
  const mockApi = {
    async post() {
      return { data: { job_id: 'job-abort', status: 'QUEUED', stage: 'QUEUED' } };
    },
    async get() {
      return { data: { job_id: 'job-abort', status: 'RUNNING', stage: 'BULL_ANALYZING' } };
    },
  };
  const runDebate = buildRunner(mockApi);
  setTimeout(() => controller.abort(), 50);
  await assert.rejects(
    () => runDebate('NIFTY', () => {}, { signal: controller.signal, deadlineMs: 30000 }),
    (err) => err.name === 'AbortError',
  );
});

test('runDebate keeps the same job through the extended NIFTY backend window', async () => {
  let now = 0;
  let starts = 0;
  let polls = 0;
  const mockApi = {
    async post(url) {
      assert.equal(url, '/debate/start');
      starts++;
      return { data: { job_id: 'job-long', status: 'QUEUED' } };
    },
    async get(url) {
      assert.equal(url, '/debate/job/job-long');
      polls++;
      return { data: now >= 224000
        ? { status: 'COMPLETED', session: { id: 'slow-session' } }
        : { status: 'RUNNING', stage: 'JUDGE_EVALUATING' } };
    },
  };
  const runDebate = buildRunner(mockApi, {
    Date: { now: () => now },
    setTimeout: (fn, ms) => { now += ms; queueMicrotask(fn); return 1; },
    clearTimeout: () => {},
  });
  const res = await runDebate('NIFTY');
  assert.equal(res.data.id, 'slow-session');
  assert.equal(starts, 1);
  assert.ok(polls > 90 && now >= 224000 && now < 240000);
});
