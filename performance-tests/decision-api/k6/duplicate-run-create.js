// Duplicate run-creation burst.
//
// CONCURRENCY virtual users send the same run-creation request for one
// promotion at the same instant. The promotion has no run yet, so every
// request races to create it. Exactly one run must exist afterwards and
// every caller must get that run back.
//
// The requests are "the same" the way a client retry or a double click is:
// the segment list comes in a different order or with repeats, which the API
// must treat as the same scope.
//
// Each virtual user makes one /health call shortly before the shared start
// time, so its connection is already open for the race. "Shortly" matters:
// the server closes a connection that has been idle for its keep-alive
// timeout (uvicorn's default is 5 s). A burst request sent on a connection
// that old can meet the close and fail before it reaches the application.
//
// A request that gets no response within REQUEST_TIMEOUT_SECONDS is recorded
// with status 0. The timeout is far above any working response time, so a 0
// means the server stopped answering, not that it was slow.
//
// Environment: API_URL, PROMOTION, CONCURRENCY, GATE_SECONDS,
// REQUEST_TIMEOUT_SECONDS.
import http from 'k6/http';
import exec from 'k6/execution';
import { sleep } from 'k6';
import { Counter } from 'k6/metrics';

const API_URL = __ENV.API_URL;
const PROMOTION = __ENV.PROMOTION;
const CONCURRENCY = Number(__ENV.CONCURRENCY);
// Time for every virtual user to start and open its connection.
const GATE_SECONDS = Number(__ENV.GATE_SECONDS || 5);
const REQUEST_TIMEOUT_SECONDS = Number(__ENV.REQUEST_TIMEOUT_SECONDS || 120);
// How long before the burst each virtual user opens its connection.
const WARMUP_LEAD_SECONDS = 2;

const PATIENT = `${REQUEST_TIMEOUT_SECONDS}s`;
const JSON_HEADERS = { 'Content-Type': 'application/json' };
const PREFIX = PROMOTION.replace(/_promotion$/, '');
const A = `${PREFIX}_segment_a`;
const B = `${PREFIX}_segment_b`;
// Same scope {a, b}, written four ways.
const SEGMENT_LISTS = [
  { name: 'a_b', segment_ids: [A, B] },
  { name: 'b_a', segment_ids: [B, A] },
  { name: 'a_b_a', segment_ids: [A, B, A] },
  { name: 'b_b_a', segment_ids: [B, B, A] },
];

// One point per request, tagged with what the caller was told.
const outcome = new Counter('run_create_outcome');

export const options = {
  scenarios: {
    burst: {
      executor: 'per-vu-iterations',
      vus: CONCURRENCY,
      iterations: 1,
      maxDuration: `${GATE_SECONDS + REQUEST_TIMEOUT_SECONDS + 30}s`,
    },
  },
  summaryTrendStats: ['min', 'med', 'p(95)', 'p(99)', 'max', 'count'],
};

export function setup() {
  return { fireAt: Date.now() + GATE_SECONDS * 1000 };
}

export default function (data) {
  const untilWarmup = (data.fireAt - WARMUP_LEAD_SECONDS * 1000 - Date.now()) / 1000;
  if (untilWarmup > 0) {
    sleep(untilWarmup);
  }
  http.get(`${API_URL}/health`, { timeout: PATIENT, tags: { name: 'warmup' } });
  const wait = (data.fireAt - Date.now()) / 1000;
  if (wait <= 0) {
    exec.test.abort(`virtual user ${exec.vu.idInTest} missed the start gate by ${-wait}s`);
  }
  sleep(wait);

  const variant = SEGMENT_LISTS[(exec.vu.idInTest - 1) % SEGMENT_LISTS.length];
  const response = http.post(
    `${API_URL}/decision/v1/promotions/${PROMOTION}/runs`,
    JSON.stringify({
      analysis_id: `${PREFIX}_analysis`,
      generation_id: `${PREFIX}_generation`,
      segment_ids: variant.segment_ids,
      loop_count: 1,
    }),
    { headers: JSON_HEADERS, timeout: PATIENT, tags: { name: 'run_create', segment_list: variant.name } },
  );
  let runId = 'none';
  if (response.status === 200) {
    runId = response.json('promotion_run_id');
  } else {
    console.error(`run_create HTTP ${response.status}: ${String(response.body).slice(0, 300)}`);
  }
  outcome.add(1, { status: String(response.status), run_id: runId, segment_list: variant.name });
}
