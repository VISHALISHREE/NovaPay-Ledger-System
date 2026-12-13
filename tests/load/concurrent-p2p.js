// Day 7 deliverable: 20 concurrent P2P transfers between the SAME two accounts, half in each direction (the classic deadlock
// shape). Expected: all 20 succeed, zero 5xx / 409 retries needed, both balances return to their starting value.
import { check } from 'k6';
import { Counter } from 'k6/metrics';
import { post, balance, p2p } from './common.js';

const seed = JSON.parse(open(__ENV.SEED || 'seed.json'));
const [a, b] = seed.wallets;
const ok = new Counter('p2p_ok');
const failed = new Counter('p2p_failed');

export const options = {
  scenarios: { burst: { executor: 'per-vu-iterations', vus: 20, iterations: 1, maxDuration: '60s' } },
  thresholds: { p2p_ok: ['count==20'], p2p_failed: ['count==0'] },
};

export function setup() { return { a: balance(a.id), b: balance(b.id) }; }

export default function () {
  const forward = __VU % 2 === 0;
  const r = forward ? post(a.owner, p2p(a.id, b.id, '100.00')) : post(b.owner, p2p(b.id, a.id, '100.00'));
  if (r.status === 201) ok.add(1); else failed.add(1);
}

export function teardown(start) {
  const ba = balance(a.id), bb = balance(b.id);
  check(null, { 'balances restored (10 each way) and nothing lost': () => ba === start.a && bb === start.b });
  if (ba !== start.a || bb !== start.b) throw new Error(`balances ${ba}/${bb} vs ${start.a}/${start.b}`);
}
