import axios from 'axios';

const getBaseUrl = () => {
  const envUrl = import.meta.env?.VITE_API_URL;
  if (envUrl && envUrl.trim()) {
    const clean = envUrl.trim().replace(/\/$/, '');
    return clean.endsWith('/api') ? clean : `${clean}/api`;
  }
  // Default to Render production backend if running on Vercel
  if (typeof window !== 'undefined' && window.location.hostname.includes('vercel.app')) {
    return 'https://p01--papertrade-backend--hwy7pmyfqtfm.code.run/api';
  }
  return '/api';
};

const api = axios.create({
  baseURL: getBaseUrl(),
  timeout: 20000,
  headers: {
    'Content-Type': 'application/json',
  },
});

// Request interceptor: attach JWT Bearer token if present in localStorage
api.interceptors.request.use(
  (config) => {
    try {
      const token = localStorage.getItem('token');
      if (token) {
        config.headers.Authorization = `Bearer ${token}`;
      }
    } catch (e) {
      // Ignore localStorage access errors
    }
    return config;
  },
  (error) => Promise.reject(error)
);

// Authentication Endpoints
export const registerUser = (userData) => api.post('/auth/register', userData);
export const loginUser = (credentials) => api.post('/auth/login', credentials);
export const googleLogin = (credential) => api.post('/auth/google', { credential });
export const getMe = () => api.get('/auth/me');
export const logoutUser = () => api.post('/auth/logout');

export const auth = {
  register: registerUser,
  login: loginUser,
  googleLogin,
  getMe,
  logout: logoutUser,
};

// Attach helpers directly on api object as requested
api.register = registerUser;
api.login = loginUser;
api.googleLogin = googleLogin;
api.getMe = getMe;
api.logout = logoutUser;
api.auth = auth;

// Market Feed Endpoints
export const getStatus = () => api.get('/status');
export const getBrokerQuota = () => api.get('/broker/quota');
export const getGeminiQuota = () => api.get('/gemini/quota');
export const getHistoricalReadiness = (symbol = 'NIFTY') =>
  api.get('/market/historical-readiness', { params: { symbol } });

export const getIndices = () => api.get('/indices');

export const getCandles = (symbol = 'NIFTY', interval = '15m', range_period = '5d', strike = null, option_type = null, expiry = null, signal) =>
  api.get('/candles', {
    signal,
    params: {
      symbol,
      interval,
      range: range_period,
      range_period,
      ...(strike ? { strike } : {}),
      ...(option_type ? { option_type } : {}),
      ...(expiry ? { expiry } : {}),
    },
  });

export const getOptionChain = (symbol = 'NIFTY', strikes = 10, expiry = null) =>
  api.get('/option-chain', {
    params: {
      symbol,
      strikes,
      ...(expiry ? { expiry } : {}),
    },
  });

export const getExpiries = (symbol = 'NIFTY') =>
  api.get('/expiries', {
    params: { symbol },
  });

// Trading & Portfolio Endpoints
export const getTradingState = (lightweight = false) =>
  api.get('/trading/state', lightweight ? { params: { include_history: false } } : undefined);

export const placeOrder = (orderData) => api.post('/trading/order', {...orderData, request_id: orderData.request_id || crypto.randomUUID()}, { timeout: 45000 });

export const cancelOrder = (id) =>
  api.post(`/trading/order/${id}/cancel`).catch(() => api.delete(`/trading/order/${id}`));

export const exitPosition = (id) =>
  api.post(`/trading/position/${id}/exit`);

export const exitAllPositions = () =>
  api.post('/trading/exit-all');

export const updateStopLoss = (id, slPrice) =>
  api.post(`/trading/position/${id}/stoploss`, { stop_loss: Number(slPrice) })
    .catch(() => api.put(`/trading/position/${id}`, { stop_loss: Number(slPrice) }));

export const resetPortfolio = () => api.post('/trading/reset');

export const getTradeHistory = () => api.get('/trading/history');
export const exportTradeHistory = () => api.get('/trading/export', { responseType: 'blob' });

export const getAllTrades = () => api.get('/trading/all-trades');

// Daily Trading Report Endpoints
export const getDailyReport = (date = null) =>
  api.get('/reports/daily', { params: date ? { date } : {} });

export const generateDailyReport = (date = null) =>
  api.post('/reports/daily/generate', { date }, { timeout: 60000 });

export const getReportDates = () => api.get('/reports/dates');

// Replay Mode Endpoints
export const getReplayDates = () => api.get('/replay/dates');

export const startReplay = (date) =>
  api.post('/replay/start', typeof date === 'object' ? date : { date });

export const controlReplay = (action, speed = 1) =>
  api.post('/replay/control', { action, speed });

export const getReplayState = () => api.get('/replay/state');

// Institutional & Analytics Endpoints
export const getPcrOi = (symbol = 'NIFTY') =>
  api.get('/analytics/pcr-oi', {
    params: { symbol },
  }).catch(() => api.get('/pcr-oi', { params: { symbol } }));

export const getPnlCalendar = () =>
  api.get('/analytics/pnl-calendar').catch(() => api.get('/trading/pnl-calendar'));

export const getStrategyPayoff = (payload) =>
  api.post('/analytics/payoff', payload);

// AI Debate Studio Endpoints (Job-based async execution with resilient polling & recovery)
const _isTransientNetworkError = (err) => {
  if (!err || err?.name === 'AbortError' || err?.code === 'ERR_CANCELED') return false;
  const status = err?.response?.status;
  if (status && status >= 400 && status < 500 && status !== 408 && status !== 429) return false;
  return true; // Timeout, network drop, 502/503/504, 408/429
};

const _sleepAbortable = (ms, signal) => new Promise((resolve, reject) => {
  if (signal?.aborted) {
    const e = new Error('Aborted');
    e.name = 'AbortError';
    reject(e);
    return;
  }
  const timer = setTimeout(() => {
    signal?.removeEventListener?.('abort', onAbort);
    resolve();
  }, ms);
  function onAbort() {
    clearTimeout(timer);
    const e = new Error('Aborted');
    e.name = 'AbortError';
    reject(e);
  }
  signal?.addEventListener?.('abort', onAbort, { once: true });
});

export const runDebate = async (symbol = 'NIFTY', onProgress = null, options = {}) => {
  const { signal = null, maxPollRetries = 8, deadlineMs = 135000 } = options || {};
  const requestId = (typeof crypto !== 'undefined' && crypto.randomUUID)
    ? crypto.randomUUID()
    : `req-${Date.now()}-${Math.random().toString(16).slice(2, 10)}`;
  const deadline = Date.now() + deadlineMs;

  onProgress?.({ stage: 'CONNECTING', status: 'QUEUED', status_message: 'Connecting to debate server...' });

  let job = null;
  try {
    const startRes = await api.post('/debate/start', { symbol, request_id: requestId }, { timeout: 15000, signal });
    job = startRes.data;
    if (!job?.job_id) return startRes;
  } catch (startErr) {
    if (!_isTransientNetworkError(startErr) || Date.now() >= deadline) throw startErr;
    onProgress?.({ stage: 'RECOVERING', status: 'RUNNING', status_message: 'Recovering existing debate...' });
    for (let attempt = 0; attempt < 2 && !job?.job_id && Date.now() < deadline; attempt += 1) {
      await _sleepAbortable(1200 + attempt * 1000 + Math.floor(Math.random() * 400), signal);
      try {
        const activeRes = await api.get('/debate/active', { params: { symbol, request_id: requestId }, timeout: 15000, signal });
        if (activeRes.data?.job_id) {
          job = activeRes.data;
          break;
        }
      } catch (recErr) {
        if (recErr?.response?.status === 404 && attempt === 0) {
          try {
            const retryStart = await api.post('/debate/start', { symbol, request_id: requestId }, { timeout: 15000, signal });
            if (retryStart.data?.job_id) {
              job = retryStart.data;
              break;
            }
          } catch (e2) {
            if (!_isTransientNetworkError(e2)) throw e2;
          }
        } else if (!_isTransientNetworkError(recErr) && recErr?.response?.status !== 404) {
          throw recErr;
        }
      }
    }
    if (!job?.job_id) throw startErr;
  }

  let lastState = job;
  onProgress?.({ ...job, status_message: 'Agents deliberating...' });
  let consecutiveFailures = 0;

  while (Date.now() < deadline) {
    const waitMs = consecutiveFailures === 0
      ? 1500
      : Math.min(8000, 1500 * (2 ** (consecutiveFailures - 1))) + Math.floor(Math.random() * 500);
    await _sleepAbortable(waitMs, signal);

    try {
      const pollRes = await api.get(`/debate/job/${job.job_id}`, { timeout: 15000, signal });
      consecutiveFailures = 0;
      const state = pollRes.data || {};
      lastState = state;
      if (state.status === 'COMPLETED' && state.session) {
        onProgress?.({ ...state, status_message: 'Debate completed' });
        return { data: state.session };
      }
      if (state.status === 'FAILED') {
        onProgress?.({ ...state, status_message: 'Debate failed' });
        throw new Error(state.error || 'AI Debate failed');
      }
      onProgress?.({ ...state, status_message: 'Agents deliberating...' });
    } catch (pollErr) {
      if (pollErr?.name === 'AbortError' || pollErr?.code === 'ERR_CANCELED') throw pollErr;
      if (!_isTransientNetworkError(pollErr)) throw pollErr;
      consecutiveFailures += 1;
      if (consecutiveFailures > maxPollRetries) {
        throw new Error(`Debate polling lost connection after ${maxPollRetries} retries (${pollErr.message || 'network timeout'})`);
      }
      onProgress?.({
        ...lastState,
        job_id: job.job_id,
        stage: 'RECONNECTING',
        status_message: `Temporarily reconnecting... (${consecutiveFailures}/${maxPollRetries})`,
      });
    }
  }
  throw new Error('AI Debate timed out waiting for completion');
};

export const getLatestDebate = (symbol = null) =>
  api.get('/debate/latest', { params: symbol ? { symbol } : {} });

export const getDebateHistory = (limit = 20, offset = 0) =>
  api.get('/debate/history', { params: { limit, offset } });

export const executeDebateVerdict = (debateId, payload = {}) =>
  api.post(`/debate/${debateId}/execute`, payload);

// Auto-Debate Scheduler Endpoints
export const startScheduler = (payload = {}) =>
  api.post('/scheduler/start', payload, { timeout: 30000 });

export const stopScheduler = () =>
  api.post('/scheduler/stop');

export const getSchedulerStatus = () =>
  api.get('/scheduler/status');

api.startScheduler = startScheduler;
api.stopScheduler = stopScheduler;
api.getSchedulerStatus = getSchedulerStatus;

export default api;
