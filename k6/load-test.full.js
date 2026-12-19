import http from 'k6/http';
import { check, sleep } from 'k6';

/**
 * Full UC01–UC17 / NFR01 / NFR08 Load Test: pelikat-api (Django)
 *
 * Covers backend API surfaces using X-Internal-Key:
 *   - UC14/FR-61:       GET /ai/badges/definitions + POST /ai/badges/evaluate
 *   - UC06/12/FR-22,23: POST /ai/qr/sign -> POST /ai/qr/verify round-trip
 *   - UC14/FR-62:       POST /ai/ecert/generate (idempotent upsert)
 *   - UC10/NFR06:       POST /ai/documents/encrypt-ic (invalid 422 + valid 201)
 *   - UC01/NFR06:       POST /ai/documents/encrypt-bank (invalid 422 + valid 201)
 *   - UC02/11/16/NFR10: POST /payments/create (retired organizer_subscription 410)
 *                       + GET /payments/status?reference_number=... (200 or 404)
 *
 * Usage:
 *   k6 run k6/load-test.full.js                           # 50 VUs (default)
 *   K6_MAX_VUS=20 k6 run k6/load-test.full.js                 # local smoke
 *   K6_MAX_VUS=500 k6 run k6/load-test.full.js                # NFR01/NFR08 500-VU staging run
 *   INTERNAL_API_KEY=xxx k6 run k6/load-test.full.js      # pass API key
 *   K6_PAYMENT_REF=<uuid> k6 run k6/load-test.full.js     # optional seeded reference_number
 *   K6_P95_MS=1000 k6 run k6/load-test.full.js            # override p95 threshold
 *
 * Auto-detection:
 *   - INTERNAL_API_KEY: auto-reads from ../.env if not set via env var
 *   - API_BASE_URL: defaults to http://localhost:8000
 */

const BASE_URL = (__ENV.API_BASE_URL || 'http://localhost:8000').replace(/\/+$/, '');
const MAX_VUS = Math.min(Math.max(parseInt(__ENV.K6_MAX_VUS, 10) || 50, 1), 500);
const P95_MS = parseInt(__ENV.K6_P95_MS, 10) || 1000;
const ERROR_RATE = __ENV.K6_ERROR_RATE || '0.01';
const PAYMENT_REF = __ENV.K6_PAYMENT_REF || '00000000-0000-0000-0000-000000000099';
const RUNNER_UUID = __ENV.K6_RUNNER_UUID || '00000000-0000-0000-0000-000000000001';
const ECERT_REG_ID = __ENV.K6_ECERT_REG_ID || 'k6-uc-full-load-test-reg';

// ── Auto-read INTERNAL_API_KEY from parent .env if not provided ──
function readApiKey() {
  if (__ENV.INTERNAL_API_KEY) return __ENV.INTERNAL_API_KEY;

  try {
    const envFile = open('../.env');
    const lines = envFile.split('\n');
    let lastRaw = null;
    for (const line of lines) {
      const trimmed = line.trim();
      if (trimmed.startsWith('#')) continue;
      const match = trimmed.match(/^(?:export\s+)?INTERNAL_API_KEY\s*=\s*(.*)$/);
      if (match) lastRaw = match[1].trim();
    }
    if (lastRaw !== null) {
      const single = lastRaw.match(/^'([^']*)'/);
      if (single) return single[1];
      const dbl = lastRaw.match(/^"((?:[^"\\]|\\.)*)"/);
      if (dbl) {
        const escapes = {
          '\\': '\\', '"': '"', "'": "'",
          n: '\n', r: '\r', t: '\t', a: '\x07', b: '\b', f: '\f', v: '\v',
        };
        return dbl[1].replace(/\\(.)/g, (_, ch) => escapes[ch] ?? ('\\' + ch));
      }
      // python-dotenv: an unquoted value ends at whitespace followed by '#'.
      return lastRaw.replace(/\s+#.*$/, '').trim();
    }
  } catch (_) {
    // .env file not found or unreadable
  }

  console.warn('WARNING: INTERNAL_API_KEY not set. Pass it via:');
  console.warn('  INTERNAL_API_KEY=<key> k6 run k6/load-test.full.js');
  return '';
}

const INTERNAL_KEY = readApiKey();

const HEADERS = {
  'Content-Type': 'application/json',
  'X-Internal-Key': INTERNAL_KEY,
};

let seq = 0;
function syntheticUuid() {
  // Unique valid UUID per VU/iteration/call so concurrent VUs stay inside
  // per-identity throttles in pelikat/settings.py:
  //   - ic_doc_upload (encrypt-ic): 10/hour per user_id
  //   - bank_encrypt (encrypt-bank): 30/hour per organizer_id
  seq = (seq + 1) & 0xff;
  const vuHex = (__VU & 0xffff).toString(16).padStart(4, '0');
  const iterHex = (__ITER & 0xffffff).toString(16).padStart(6, '0');
  const seqHex = seq.toString(16).padStart(2, '0');
  return `00000000-0000-4000-8000-${vuHex}${iterHex}${seqHex}`;
}

export const options = {
  scenarios: {
    load: {
      executor: 'ramping-vus',
      startVUs: 0,
      stages: [
        // Integer targets only — k6 rejects fractional stage targets.
        { duration: '15s', target: Math.min(Math.ceil(MAX_VUS * 0.3), 100) },
        { duration: '30s', target: MAX_VUS },
        { duration: '10s', target: 0 },
      ],
    },
  },
  thresholds: {
    http_req_duration: [`p(95)<${P95_MS}`],
    http_req_failed: [`rate<${ERROR_RATE}`],
    checks: ['rate>0.99'],
  },
};

export default function () {
  // ── 1. UC14/FR-61: Badge definitions & evaluation ──
  const defsRes = http.get(`${BASE_URL}/ai/badges/definitions`, {
    headers: HEADERS,
    tags: { name: 'GET /ai/badges/definitions' },
  });
  check(defsRes, {
    'GET definitions status is 200': (r) => r.status === 200,
    'GET definitions returns badges array': (r) => r.status === 200 && Array.isArray(r.json('badges')),
  });

  const evalRes = http.post(
    `${BASE_URL}/ai/badges/evaluate`,
    JSON.stringify({ runner_id: RUNNER_UUID }),
    { headers: HEADERS, tags: { name: 'POST /ai/badges/evaluate' } },
  );
  check(evalRes, {
    'POST evaluate status is 200': (r) => r.status === 200,
    'POST evaluate returns awarded array': (r) => r.status === 200 && Array.isArray(r.json('awarded')),
  });

  // ── 2. UC06/12/FR-22,23: QR sign -> verify round-trip ──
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

  // ── 3. UC14/FR-62: E-certificate generation (idempotent fixed registration_id) ──
  const ecertRes = http.post(
    `${BASE_URL}/ai/ecert/generate`,
    JSON.stringify({
      runner_name: 'K6 Load Test',
      event_name: 'K6 UC Full Scenario',
      bib_number: 'A001',
      event_date: '2026-01-01',
      registration_id: ECERT_REG_ID,
    }),
    { headers: HEADERS, tags: { name: 'POST /ai/ecert/generate' } },
  );
  check(ecertRes, {
    'POST ecert status is 200': (r) => r.status === 200,
    'POST ecert returns cert_url': (r) => {
      if (r.status !== 200) return false;
      return typeof r.json('cert_url') === 'string' && r.json('cert_url').length > 0;
    },
  });

  // ── 4. UC10/NFR06: IC encryption validation (422) & encrypt (201) ──
  const badIcRes = http.post(
    `${BASE_URL}/ai/documents/encrypt-ic`,
    JSON.stringify({ ic_number: 'BAD!', user_id: syntheticUuid() }),
    {
      headers: HEADERS,
      responseCallback: http.expectedStatuses(422),
      tags: { name: 'POST /ai/documents/encrypt-ic (invalid)' },
    },
  );
  check(badIcRes, {
    'POST encrypt-ic invalid returns 422': (r) => r.status === 422,
  });

  const icRes = http.post(
    `${BASE_URL}/ai/documents/encrypt-ic`,
    JSON.stringify({ ic_number: '900101-14-5123', user_id: syntheticUuid() }),
    { headers: HEADERS, tags: { name: 'POST /ai/documents/encrypt-ic' } },
  );
  check(icRes, {
    'POST encrypt-ic valid returns 201': (r) => r.status === 201,
    'POST encrypt-ic returns envelope': (r) => {
      if (r.status !== 201) return false;
      const env = r.json('ic_encrypted');
      return typeof env === 'string' && env.length > 0;
    },
  });

  // ── 5. UC01/NFR06: Bank encryption validation (422) & encrypt (201) ──
  const badBankRes = http.post(
    `${BASE_URL}/ai/documents/encrypt-bank`,
    JSON.stringify({ account_number: '123', organizer_id: syntheticUuid() }),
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
    JSON.stringify({ account_number: '123456789012', organizer_id: syntheticUuid() }),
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

  // ── 6. UC02/11/16/NFR10: Retired subscription (410) & payment status read ──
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
