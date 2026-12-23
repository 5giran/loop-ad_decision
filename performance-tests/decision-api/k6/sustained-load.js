// Sustained load on one Decision endpoint.
//
// VUS virtual users each send one kind of request over and over for
// DURATION_SECONDS, the next one as soon as the last is answered (a closed
// model with no think time, so VUS is the number of requests in flight).
// Each virtual user works on its own promotion, so requests never wait on
// each other's rows: what is left to compete for is worker threads and
// database connections.
//
//   ENDPOINT=run_create  run creation for a promotion whose run already
//                        exists: a few PostgreSQL reads, the cheapest
//                        Decision request
//   ENDPOINT=evaluate    evaluation of that run: PostgreSQL and ClickHouse
//
// Meanwhile an open-model probe calls /health at a fixed rate, the way the
// load balancer's health check does.
//
// The promotions must have been prepared with prepare-runs.js. setup() asks
// for each promotion's run once before the load starts.
//
// A request unanswered after REQUEST_TIMEOUT_SECONDS is recorded with status
// 0. Requests still in flight when the duration ends get that long to finish.
//
// Environment: API_URL, ENDPOINT, VUS, DURATION_SECONDS,
// REQUEST_TIMEOUT_SECONDS, HEALTH_RATE.
import http from 'k6/http';
import exec from 'k6/execution';

const API_URL = __ENV.API_URL;
const ENDPOINT = __ENV.ENDPOINT;
const VUS = Number(__ENV.VUS);
const DURATION_SECONDS = Number(__ENV.DURATION_SECONDS || 30);
const REQUEST_TIMEOUT_SECONDS = Number(__ENV.REQUEST_TIMEOUT_SECONDS || 60);
const HEALTH_RATE = Number(__ENV.HEALTH_RATE || 10);

const PATIENT = `${REQUEST_TIMEOUT_SECONDS}s`;
const JSON_HEADERS = { 'Content-Type': 'application/json' };

if (!['run_create', 'evaluate'].includes(ENDPOINT)) {
  throw new Error(`ENDPOINT must be run_create or evaluate, not ${ENDPOINT}`);
}

export const options = {
  scenarios: {
    load: {
      executor: 'constant-vus',
      exec: 'load',
      vus: VUS,
      duration: `${DURATION_SECONDS}s`,
      gracefulStop: PATIENT,
    },
    health: {
      executor: 'constant-arrival-rate',
      exec: 'health',
      rate: HEALTH_RATE,
      timeUnit: '1s',
      duration: `${DURATION_SECONDS}s`,
      gracefulStop: PATIENT,
      // Enough virtual users for every probe to wait out the full timeout
      // without the probe falling below its rate.
      preAllocatedVUs: HEALTH_RATE * REQUEST_TIMEOUT_SECONDS,
      maxVUs: HEALTH_RATE * REQUEST_TIMEOUT_SECONDS,
    },
  },
  setupTimeout: '600s',
  summaryTrendStats: ['min', 'med', 'p(95)', 'p(99)', 'max', 'count'],
};

// scripts/demo/seed.py names the first promotion demo_* and the n-th demo000n_*.
function prefix(number) {
  return number === 1 ? 'demo' : `demo${String(number).padStart(4, '0')}`;
}

function runCreate(number, name) {
  const promotion = prefix(number);
  return http.post(
    `${API_URL}/decision/v1/promotions/${promotion}_promotion/runs`,
    JSON.stringify({
      analysis_id: `${promotion}_analysis`,
      generation_id: `${promotion}_generation`,
      segment_ids: [`${promotion}_segment_a`, `${promotion}_segment_b`],
      loop_count: 1,
    }),
    { headers: JSON_HEADERS, timeout: PATIENT, tags: { name, target: String(number) } },
  );
}

export function setup() {
  const runIds = [];
  for (let number = 1; number <= VUS; number += 1) {
    const response = runCreate(number, 'setup');
    if (response.status !== 200) {
      exec.test.abort(`run of promotion ${number} is not available: HTTP ${response.status} ${response.body}`);
    }
    runIds.push(response.json('promotion_run_id'));
  }
  return { runIds };
}

// Which promotion this virtual user works on: fixed by its first iteration.
// The first VUS iterations of the scenario are numbered 0..VUS-1, one per
// virtual user; the analysis checks that every promotion was in fact used.
let target = null;

export function load(data) {
  if (target === null) {
    target = (exec.scenario.iterationInTest % VUS) + 1;
  }
  if (ENDPOINT === 'run_create') {
    runCreate(target, 'load');
  } else {
    http.post(
      `${API_URL}/decision/v1/promotion-runs/${data.runIds[target - 1]}/evaluate`,
      '{}',
      { headers: JSON_HEADERS, timeout: PATIENT, tags: { name: 'load', target: String(target) } },
    );
  }
}

export function health() {
  http.get(`${API_URL}/health`, { timeout: PATIENT, tags: { name: 'health' } });
}
