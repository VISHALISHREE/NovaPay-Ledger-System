// Day 14 deliverable: continuous mixed load while a schema migration is applied. Zero failed requests is the pass condition.
// An operator (scripts/load/run-migration-under-k6.sh) runs `migrate.py up` partway through this run.
import http from 'k6/http';
import { check } from 'k6';
import { BASE, ADMIN, post, deposit } from './common.js';

const seed = JSON.parse(open(__ENV.SEED || 'seed.json'));
const W = seed.wallets;

export const options = {
  scenarios: { steady: { executor: 'constant-vus', vus: Number(__ENV.VUS || 6), duration: __ENV.DURATION || '40s' } },
  thresholds: { http_req_failed: ['rate==0'], checks: ['rate==1'] },
};

export default function () {
  const w = W[Math.floor(Math.random() * W.length)];
  const r = Math.random();
  let res;
  if (r < 0.4) res = post(w.owner, deposit(w.id, '10.00'));
  else if (r < 0.7) res = http.get(`${BASE}/api/v1/accounts/${w.id}/balance`, { headers: { 'X-User-Id': w.owner } });
  else if (r < 0.9) res = http.get(`${BASE}/api/v1/accounts/${w.id}/statement?page_size=50`, { headers: { 'X-User-Id': w.owner } });
  else res = http.get(`${BASE}/api/v1/accounts/${seed.hot_account}/statement?page_size=50`, { headers: { 'X-User-Id': ADMIN } });
  check(res, { 'request succeeded (2xx)': (x) => x.status >= 200 && x.status < 300 });
}
