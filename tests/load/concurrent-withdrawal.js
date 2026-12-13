// Day 7 acceptance: 50 concurrent withdrawals of INR 500 against one wallet holding INR 10,000.
// Expected: exactly 20 succeed (201), 30 are refused with INSUFFICIENT_BALANCE (422), no 5xx, final balance 0.
// Seed first:  python scripts/load_seed.py seed.json --wallets 1 --balance 10000     Run: k6 run -e SEED=seed.json ...
import { check } from 'k6';
import { Counter } from 'k6/metrics';
import { post, balance, withdrawal } from './common.js';

const seed = JSON.parse(open(__ENV.SEED || 'seed.json'));
const w = seed.wallets[0];
const ok = new Counter('withdrawals_ok');
const insufficient = new Counter('withdrawals_insufficient_balance');
const other = new Counter('withdrawals_other');

export const options = {
  scenarios: { burst: { executor: 'per-vu-iterations', vus: 50, iterations: 1, maxDuration: '60s' } },
  thresholds: {
    withdrawals_ok: ['count==20'],
    withdrawals_insufficient_balance: ['count==30'],
    withdrawals_other: ['count==0'],
  },
};

export default function () {
  const r = post(w.owner, withdrawal(w.id, '500.00'));
  if (r.status === 201) ok.add(1);
  else if (r.status === 422 && r.json('error.type') === 'INSUFFICIENT_BALANCE') insufficient.add(1);
  else other.add(1);
}

export function teardown() {
  const final = balance(w.id);
  check(final, { 'final balance is exactly 0 and never negative': (b) => b === 0 });
  if (final !== 0) throw new Error(`final balance ${final}`);
}
