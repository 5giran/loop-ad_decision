// Event-loop blocking probe.
//
// One "batch" (run creation, then the assignment build, for a promotion with
// a large audience) runs once. While it runs, two open-model probes keep
// arriving at a fixed rate whether or not earlier requests have returned:
//
//   health            GET /health, no database access
//   probe_run_create  POST run creation for a second, small promotion
//
// If the server cannot serve other requests during the batch, the probes
// queue up and their latency records how long the server was unavailable.
//
// Environment: API_URL, BATCH_PROMOTION, PROBE_PROMOTION, HEALTH_RATE,
// PROBE_RATE, MAX_STALL_SECONDS, BASELINE_SECONDS, TAIL_SECONDS, MAX_SECONDS.
import http from 'k6/http';
import exec from 'k6/execution';
import { sleep } from 'k6';

const API_URL = __ENV.API_URL;
const BATCH_PROMOTION = __ENV.BATCH_PROMOTION || 'demo_promotion';
const PROBE_PROMOTION = __ENV.PROBE_PROMOTION || 'demo0002_promotion';
const HEALTH_RATE = Number(__ENV.HEALTH_RATE || 10);
const PROBE_RATE = Number(__ENV.PROBE_RATE || 1);
// Longest stall the probes must ride out without falling behind their rate.
const MAX_STALL_SECONDS = Number(__ENV.MAX_STALL_SECONDS || 300);
const BASELINE_SECONDS = Number(__ENV.BASELINE_SECONDS || 15);
const TAIL_SECONDS = Number(__ENV.TAIL_SECONDS || 15);
const MAX_SECONDS = Number(__ENV.MAX_SECONDS || 3600);

// A request waits this long before k6 gives up, so a long stall is recorded
// as a long latency instead of being cut off at a client timeout.
const PATIENT = '3600s';
const JSON_HEADERS = { 'Content-Type': 'application/json' };

function ids(promotion) {
  const prefix = promotion.replace(/_promotion$/, '');
  return {
    analysis_id: `${prefix}_analysis`,
    generation_id: `${prefix}_generation`,
    segment_ids: [`${prefix}_segment_a`, `${prefix}_segment_b`],
    loop_count: 1,
  };
}

export const options = {
  // Open-model probes: a stalled server makes requests pile up, and each
  // waiting request holds one VU. The VUs for the longest expected stall are
  // allocated before the test starts, because k6 drops arrivals when it has
  // to create VUs mid-test and the stall would then be under-sampled.
  scenarios: {
    health: {
      executor: 'constant-arrival-rate',
      exec: 'health',
      rate: HEALTH_RATE,
      timeUnit: '1s',
      duration: `${MAX_SECONDS}s`,
      preAllocatedVUs: HEALTH_RATE * MAX_STALL_SECONDS,
      maxVUs: HEALTH_RATE * MAX_STALL_SECONDS * 2,
    },
    probe_run_create: {
      executor: 'constant-arrival-rate',
      exec: 'probeRunCreate',
      rate: PROBE_RATE,
      timeUnit: '1s',
      duration: `${MAX_SECONDS}s`,
      preAllocatedVUs: PROBE_RATE * MAX_STALL_SECONDS,
      maxVUs: PROBE_RATE * MAX_STALL_SECONDS * 2,
    },
    batch: {
      executor: 'per-vu-iterations',
      exec: 'batch',
      vus: 1,
      iterations: 1,
      startTime: `${BASELINE_SECONDS}s`,
      maxDuration: `${MAX_SECONDS}s`,
    },
  },
  // The whole test is aborted when the batch finishes, so no thresholds here;
  // the pass criteria are applied by the analysis script on the raw points.
  summaryTrendStats: ['min', 'med', 'p(95)', 'p(99)', 'max', 'count'],
};

export function setup() {
  // Create the probe promotion's run up front so every probe request during
  // the test is the same cheap "return the existing run" call.
  const response = http.post(
    `${API_URL}/decision/v1/promotions/${PROBE_PROMOTION}/runs`,
    JSON.stringify(ids(PROBE_PROMOTION)),
    { headers: JSON_HEADERS, timeout: PATIENT, tags: { name: 'setup_probe_run' } },
  );
  if (response.status !== 200) {
    exec.test.abort(`probe run creation failed: HTTP ${response.status} ${response.body}`);
  }
}

export function health() {
  http.get(`${API_URL}/health`, { timeout: PATIENT, tags: { name: 'health' } });
}

export function probeRunCreate() {
  http.post(
    `${API_URL}/decision/v1/promotions/${PROBE_PROMOTION}/runs`,
    JSON.stringify(ids(PROBE_PROMOTION)),
    { headers: JSON_HEADERS, timeout: PATIENT, tags: { name: 'probe_run_create' } },
  );
}

export function batch() {
  const run = http.post(
    `${API_URL}/decision/v1/promotions/${BATCH_PROMOTION}/runs`,
    JSON.stringify(ids(BATCH_PROMOTION)),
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
  // Keep probing a little longer to record the recovery, then stop the test.
  sleep(TAIL_SECONDS);
  exec.test.abort('batch finished');
}
