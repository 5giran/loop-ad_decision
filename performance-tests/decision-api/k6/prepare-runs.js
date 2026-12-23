// Prepare PROMOTIONS seeded promotions for a load scenario: create each
// promotion's run and build its segment assignments, one after the other.
// Not a measurement; the test aborts on the first response that is not 200.
//
// Environment: API_URL, PROMOTIONS.
import http from 'k6/http';
import exec from 'k6/execution';

const API_URL = __ENV.API_URL;
const PROMOTIONS = Number(__ENV.PROMOTIONS);
const PATIENT = '300s';
const JSON_HEADERS = { 'Content-Type': 'application/json' };

export const options = {
  scenarios: {
    prepare: { executor: 'shared-iterations', vus: 1, iterations: PROMOTIONS, maxDuration: '60m' },
  },
};

// scripts/demo/seed.py names the first promotion demo_* and the n-th demo000n_*.
function prefix(number) {
  return number === 1 ? 'demo' : `demo${String(number).padStart(4, '0')}`;
}

export default function () {
  const name = prefix(exec.scenario.iterationInTest + 1);
  const run = http.post(
    `${API_URL}/decision/v1/promotions/${name}_promotion/runs`,
    JSON.stringify({
      analysis_id: `${name}_analysis`,
      generation_id: `${name}_generation`,
      segment_ids: [`${name}_segment_a`, `${name}_segment_b`],
      loop_count: 1,
    }),
    { headers: JSON_HEADERS, timeout: PATIENT, tags: { name: 'prepare_run' } },
  );
  if (run.status !== 200) {
    exec.test.abort(`run creation for ${name} failed: HTTP ${run.status} ${run.body}`);
  }
  const build = http.post(
    `${API_URL}/decision/v1/promotion-runs/${run.json('promotion_run_id')}/segment-assignments/build`,
    '{}',
    { headers: JSON_HEADERS, timeout: PATIENT, tags: { name: 'prepare_build' } },
  );
  if (build.status !== 200) {
    exec.test.abort(`assignment build for ${name} failed: HTTP ${build.status} ${build.body}`);
  }
}
