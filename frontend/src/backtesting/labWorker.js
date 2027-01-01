import { runLab } from './engine.js';
import { validateHistoricalLabInput } from './historicalInput.js';

// This worker deliberately performs no network, auth, storage or trading calls.
// It only computes with the structured-cloned research dataset and checkpoint.
self.onmessage = ({ data }) => {
  try {
    validateHistoricalLabInput(data.dataset);
    const result = runLab(data.dataset, {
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
