import { runLab } from './engine.js';
import { validateHistoricalLabInput } from './historicalInput.js';

// This worker deliberately performs no network, auth, storage or trading calls.
// It only computes with the structured-cloned research dataset and checkpoint.
self.onmessage = ({ data }) => {
  try {
    const validated = validateHistoricalLabInput(data.dataset);
    const variants = validated.decision_provenance?.variants;
    const discoveryOnly = validated.evaluation_mode === 'CANDLE_ESTIMATE' && variants?.length === 1 && variants[0].id === 'baseline';
    const result = runLab(data.dataset, {
      ...(discoveryOnly ? { through: 'discovery' } : {}),
      checkpoint: data.checkpoint || undefined,
      onProgress: ({ completed, total, checkpoint }) => {
        self.postMessage({ type: 'progress', completed, total, checkpoint });
      },
    });
    self.postMessage({ type: 'result', result });
  } catch (error) {
    self.postMessage({ type: 'error', message: error instanceof Error ? error.message : String(error) });
  }
};
