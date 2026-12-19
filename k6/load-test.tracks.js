import http from 'k6/http';
import { check, sleep } from 'k6';

/**
 * Tracks 1–5 Load Test: pelikat-api (Django)
 *
 * Covers Track 1–5 backend API surfaces using X-Internal-Key:
 *   - Availability probe: GET /ai/badges/definitions (pelikat/urls.py has no
 *     /ai/health route; matches k6/load-test.js and apps/tests/test_health.py)
 *   - Track 1: POST /ai/documents/encrypt-bank (validation 422 + encrypt 201)
 *   - Track 1: POST /payments/create with retired order_type=organizer_subscription (410)
 *   - Track 4: POST /ai/qr/sign -> POST /ai/qr/verify round-trip
 *   - Tracks 2/3/5: GET /payments/status?reference_number=... (200 or 404 when unseeded)
 *
 * Usage:
 *   k6 run k6/load-test.tracks.js                          # 50 VUs (default)
 *   K6_VUS=20 k6 run k6/load-test.tracks.js                # local smoke
 *   K6_VUS=500 k6 run k6/load-test.tracks.js               # NFR01/NFR08 500-VU staging run
 *   INTERNAL_API_KEY=xxx k6 run k6/load-test.tracks.js     # pass API key
 *   K6_PAYMENT_REF=<uuid> k6 run k6/load-test.tracks.js    # optional seeded reference_number
 *   K6_P95_MS=1000 k6 run k6/load-test.tracks.js           # override p95 threshold
 *
 * Auto-detection:
 *   - INTERNAL_API_KEY: auto-reads from ../.env if not set via env var
 *   - API_BASE_URL: defaults to http://localhost:8000
 */

const BASE_URL = (__ENV.API_BASE_URL || 'http://localhost:8000').replace(/\/+$/, '');
const MAX_VUS = Math.min(Math.max(parseInt(__ENV.K6_VUS, 10) || 50, 1), 500);
const P95_MS = parseInt(__ENV.K6_P95_MS, 10) || 1000;
const ERROR_RATE = __ENV.K6_ERROR_RATE || '0.01';
const PAYMENT_REF = __ENV.K6_PAYMENT_REF || '00000000-0000-0000-0000-000000000099';

// ── Auto-read INTERNAL_API_KEY from parent .env if not provided ──
function readApiKey() {
  if (__ENV.INTERNAL_API_KEY) return __ENV.INTERNAL_API_KEY;

  try {
    const envFile = open('../.env');
    const lines = envFile.split('\n');
    // Use slice (not split('=')) so base64 '=' padding survives intact.
    for (const line of lines) {
      const trimmed = line.trim();
      if (trimmed.startsWith('#') || !trimmed.startsWith('INTERNAL_API_KEY=')) continue;
      return trimmed.slice('INTERNAL_API_KEY='.length).replace(/^["']|["']$/g, '');
    }
  } catch (_) {
    // .env file not found or unreadable
  }

  console.warn('WARNING: INTERNAL_API_KEY not set. Pass it via:');
  console.warn('  INTERNAL_API_KEY=$(grep INTERNAL_API_KEY .env | cut -d= -f2-) k6 run k6/load-test.tracks.js');
  return '';
}

const INTERNAL_KEY = readApiKey();

const HEADERS = {
  'Content-Type': 'application/json',
  'X-Internal-Key': INTERNAL_KEY,
};

let seq = 0;
function syntheticOrganizerId() {
  // Unique valid UUID per VU/iteration/call so concurrent VUs stay inside
  // bank_encrypt's 30/hour per-organizer_id throttle (pelikat/settings.py).
  seq = (seq + 1) & 0xff;
  const vuHex = (__VU & 0xffff).toString(16).padStart(4, '0');
  const iterHex = (__ITER & 0xffffff).toString(16).padStart(6, '0');
  const seqHex = seq.toString(16).padStart(2, '0');
  return `00000000-0000-4000-8000-${vuHex}${iterHex}${seqHex}`;
}

export const options = {
  stages: [
    // Integer targets only — k6 rejects fractional stage targets.
    { duration: '15s', target: Math.min(Math.ceil(MAX_VUS * 0.3), 100) },
    { duration: '30s', target: MAX_VUS },
    { duration: '10s', target: 0 },
  ],
  thresholds: {
    http_req_duration: [`p(95)<${P95_MS}`],
    http_req_failed: [`rate<${ERROR_RATE}`],
    checks: ['rate>0.99'],
  },
};

export default function () {
  // ── 1. Stateless availability probe (no /ai/health route in pelikat/urls.py) ──
  const healthRes = http.get(`${BASE_URL}/ai/badges/definitions`, {
    headers: HEADERS,
    tags: { name: 'GET /ai/badges/definitions' },
  });
  check(healthRes, {
    'GET definitions status is 200': (r) => r.status === 200,
    'GET definitions returns badges array': (r) => r.status === 200 && Array.isArray(r.json('badges')),
  });

  // ── 2. Track 1: Bank encryption validation (422) & encrypt (201) ──
  const badBankRes = http.post(
    `${BASE_URL}/ai/documents/encrypt-bank`,
    JSON.stringify({ account_number: '123', organizer_id: syntheticOrganizerId() }),
    {
      headers: HEADERS,
      responseCallback: http.expectedStatuses(422),
      tags: { name: 'POST /ai/documents/encrypt-bank (invalid)' },
    },
  );
  check(badBankRes, {
    'POST encrypt-bank invalid returns 422': (r) => r.status === 422,
  });

  const bankRes = http.post(
    `${BASE_URL}/ai/documents/encrypt-bank`,
    JSON.stringify({ account_number: '123456789012', organizer_id: syntheticOrganizerId() }),
    { headers: HEADERS, tags: { name: 'POST /ai/documents/encrypt-bank' } },
  );
  check(bankRes, {
    'POST encrypt-bank valid returns 201': (r) => r.status === 201,
    'POST encrypt-bank returns envelope': (r) => {
      if (r.status !== 201) return false;
      const env = r.json('bank_account_no_encrypted');
      return typeof env === 'string' && env.length > 0;
    },
  });

  // ── 3. Track 1: Retired organizer_subscription rejection (410) ──
  const retiredSubRes = http.post(
    `${BASE_URL}/payments/create`,
    JSON.stringify({
      order_type: 'organizer_subscription',
      amount: 99,
      email: 'k6@pelikat.test',
      name: 'K6 Load Test',
    }),
    {
      headers: HEADERS,
      responseCallback: http.expectedStatuses(410),
      tags: { name: 'POST /payments/create (retired subscription)' },
    },
  );
  check(retiredSubRes, {
    'POST payments/create retired subscription returns 410': (r) => r.status === 410,
  });

  // ── 4. Track 4: QR sign -> verify round-trip ──
  const signRes = http.post(
    `${BASE_URL}/ai/qr/sign`,
    JSON.stringify({ runner_id: 'k6-runner', event_id: 'k6-event', bib_number: 'A001' }),
    { headers: HEADERS, tags: { name: 'POST /ai/qr/sign' } },
  );
  check(signRes, {
    'POST qr/sign status is 200': (r) => r.status === 200,
    'POST qr/sign returns qr_payload': (r) => {
      if (r.status !== 200) return false;
      return typeof r.json('qr_payload') === 'string' && r.json('qr_payload').length > 0;
    },
  });

  const signedPayload = signRes.status === 200 ? signRes.json('qr_payload') : '';
  const verifyRes = http.post(
    `${BASE_URL}/ai/qr/verify`,
    JSON.stringify({ qr_payload: signedPayload }),
    { headers: HEADERS, tags: { name: 'POST /ai/qr/verify' } },
  );
  check(verifyRes, {
    'POST qr/verify status is 200': (r) => r.status === 200,
    'POST qr/verify round-trip valid': (r) => r.status === 200 && r.json('valid') === true,
    'POST qr/verify echoes fields': (r) =>
      r.status === 200 &&
      r.json('runner_id') === 'k6-runner' &&
      r.json('event_id') === 'k6-event' &&
      r.json('bib_number') === 'A001',
  });

  // ── 5. Tracks 2/3/5: Payment status read ──
  const statusRes = http.get(
    `${BASE_URL}/payments/status?reference_number=${encodeURIComponent(PAYMENT_REF)}`,
    {
      headers: HEADERS,
      responseCallback: http.expectedStatuses(200, 404),
      tags: { name: 'GET /payments/status' },
    },
  );
  check(statusRes, {
    'GET payments/status returns 200 or 404': (r) => r.status === 200 || r.status === 404,
  });

  sleep(Math.random() * 1.5 + 0.5);
}
