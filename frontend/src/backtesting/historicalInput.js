import { validateDataset, partitionDates, stageCoverage, stageQuoteEvidence, LAB_PERIOD } from './engine.js';

export const HISTORICAL_TEMPLATE = {
  schema_version: 1,
  provenance: 'historical_exact_options',
  source: '',
  spot: [],
  contracts: [],
  decisions: [],
};
export const CANDLE_ESTIMATE_TEMPLATE = {
  ...HISTORICAL_TEMPLATE,
  evaluation_mode: 'CANDLE_ESTIMATE',
  minute_volume_unit: 'contracts_quantity',
};
const { start: START, end: END } = LAB_PERIOD;

// Production browser inputs are deliberately restricted to actual user-supplied
// historical data. Fixture helpers remain isolated to automated engine tests.
export function validateHistoricalLabInput(raw, { requireDecisions = true } = {}) {
  if (!raw || raw.provenance !== 'historical_exact_options') {
    throw new Error('Only real, user-supplied historical exact-option datasets are accepted. Synthetic or demo datasets are not permitted.');
  }
  const dataset = validateDataset(raw);
  const inRange = timestamp => typeof timestamp === 'string' && timestamp.slice(0, 10) >= START && timestamp.slice(0, 10) <= END;
  if (!dataset.spot.every(b => inRange(b.timestamp)) ||
      !dataset.contracts.every(c => c.bars.every(b => inRange(b.timestamp)) && (c.minute_bars ?? []).every(b => inRange(b[0]))) ||
      !dataset.decisions.every(d => inRange(d.timestamp) && inRange(d.available_at))) {
    throw new Error('All spot, option, decision and decision-availability timestamps must fall within 1 February – 30 April 2026.');
  }
  if (requireDecisions && !dataset.decisions.length) {
    throw new Error('No recorded point-in-time decisions. Generate historical decisions using the isolated configured runner before importing.');
  }
  return dataset;
}

// Preview evidence only. No replay, fill calculations, or AI calls.
export function summarizeHistoricalCoverage(dataset) {
  const parts = partitionDates(dataset);
  return Object.fromEntries(Object.entries(parts).map(([id, dates]) => [id, {
    dates,
    coverage: stageCoverage(dataset, dates, id),
    quote_evidence: stageQuoteEvidence(dataset, dates),
    recorded_decisions: dataset.decisions.filter(d => dates.includes(d.timestamp.slice(0, 10))).length,
  }]));
}

export const STRICT_DATASET_MAX_BYTES = 50 * 1024 * 1024;
export const ESTIMATE_DATASET_MAX_BYTES = 100 * 1024 * 1024;
// Only explicit estimates may exceed the existing strict-mode file cap.
export function assertDatasetFileSize(bytes, raw) {
  const estimated = raw?.evaluation_mode === 'CANDLE_ESTIMATE';
  const maximum = estimated ? ESTIMATE_DATASET_MAX_BYTES : STRICT_DATASET_MAX_BYTES;
  if (!Number.isFinite(bytes) || bytes < 0 || bytes > maximum) {
    throw new Error(`Dataset exceeds the ${estimated ? '100' : '50'} MiB ${estimated ? 'estimate' : 'strict'} browser limit. Use the standalone local runner for larger files; no data is truncated.`);
  }
}
