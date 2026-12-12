// Shared helpers for the k6 load tests. Run with grafana/k6; see docs/performance.md section 3.2 for the exact commands.
import http from 'k6/http';

export const BASE = __ENV.BASE_URL || 'http://127.0.0.1:8000';
export const ADMIN = 'ADMIN_k6';

export function post(owner, body) {
  const key = `k6-${__VU}-${__ITER}-${Math.random().toString(36).slice(2)}-${Date.now()}`;
  return http.post(`${BASE}/api/v1/transactions`, JSON.stringify(body), {
    headers: { 'Content-Type': 'application/json', 'X-User-Id': owner, 'X-Idempotency-Key': key },
  });
}

export function balance(id) {
  const r = http.get(`${BASE}/api/v1/accounts/${id}/balance`, { headers: { 'X-User-Id': ADMIN } });
  return parseFloat(r.json('balance'));
}

export const withdrawal = (id, amount) => ({
  transaction_type: 'CUSTOMER_WITHDRAWAL',
  payload: { account_id: id, amount, currency: 'INR', beneficiary_verified: true, beneficiary_reference: 'ACC123' },
});
export const deposit = (id, amount) => ({
  transaction_type: 'CUSTOMER_DEPOSIT',
  payload: { account_id: id, amount, currency: 'INR', kyc_verified: true, aml_screening: 'CLEAR' },
});
export const p2p = (from, to, amount) => ({
  transaction_type: 'P2P_TRANSFER',
  payload: { sender_account_id: from, recipient_account_id: to, amount, currency: 'INR' },
});
