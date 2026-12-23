// One assignment batch, alone: run creation, then the assignment build, for
// a promotion with a large audience. Nothing else is sent, so the stage
// timers in the API describe this batch and nothing competes with it.
//
// Environment: API_URL, BATCH_PROMOTION.
import http from 'k6/http';
import exec from 'k6/execution';

const API_URL = __ENV.API_URL;
const BATCH_PROMOTION = __ENV.BATCH_PROMOTION || 'demo_promotion';

// A request waits this long before k6 gives up, so a slow batch is recorded
// as slow instead of being cut off at a client timeout.
const PATIENT = '21600s';
const JSON_HEADERS = { 'Content-Type': 'application/json' };

export const options = {
  scenarios: {
    batch: {
      executor: 'per-vu-iterations',
      vus: 1,
      iterations: 1,
      maxDuration: PATIENT,
    },
  },
  summaryTrendStats: ['min', 'med', 'max', 'count'],
};

export default function () {
  const prefix = BATCH_PROMOTION.replace(/_promotion$/, '');
  const run = http.post(
    `${API_URL}/decision/v1/promotions/${BATCH_PROMOTION}/runs`,
    JSON.stringify({
      analysis_id: `${prefix}_analysis`,
      generation_id: `${prefix}_generation`,
      segment_ids: [`${prefix}_segment_a`, `${prefix}_segment_b`],
      loop_count: 1,
    }),
    { headers: JSON_HEADERS, timeout: PATIENT, tags: { name: 'batch_run_create' } },
  );
  if (run.status !== 200) {
    exec.test.abort(`batch run creation failed: HTTP ${run.status} ${run.body}`);
  }
  const runId = run.json('promotion_run_id');
  const build = http.post(
    `${API_URL}/decision/v1/promotion-runs/${runId}/segment-assignments/build`,
    '{}',
    { headers: JSON_HEADERS, timeout: PATIENT, tags: { name: 'batch_build' } },
  );
  if (build.status !== 200) {
    exec.test.abort(`batch build failed: HTTP ${build.status} ${build.body}`);
  }
}
