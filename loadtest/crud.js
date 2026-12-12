// Task API mix: 200 reads/s and 20 writes/s (design section 3), or with
// MODE=breakpoint a read rate that keeps climbing until the API gives way.
//
//   k6 run loadtest/crud.js
//   k6 run -e MODE=breakpoint loadtest/crud.js
//
// Arrival-rate executors start iterations on a timer whether or not earlier
// ones finished ("open model"). A closed model (N looping users) slows down
// with the server and hides how bad latency really gets.
import http from 'k6/http';
import { check } from 'k6';
import { Counter } from 'k6/metrics';
import { BASE, headers, json, ok } from './lib.js';

const USERS = 50;
const SEED_PER_USER = 40;
const MODE = __ENV.MODE || 'target';
const DURATION = __ENV.DURATION || '2m';

const conflicts = new Counter('version_conflicts');

const target = {
  reads: {
    executor: 'constant-arrival-rate',
    exec: 'read',
    rate: 200,
    timeUnit: '1s',
    duration: DURATION,
    preAllocatedVUs: 50,
    maxVUs: 400,
  },
  writes: {
    executor: 'constant-arrival-rate',
    exec: 'write',
    rate: 20,
    timeUnit: '1s',
    duration: DURATION,
    preAllocatedVUs: 10,
    maxVUs: 100,
  },
};

const breakpoint = {
  reads: {
    executor: 'ramping-arrival-rate',
    exec: 'read',
    startRate: 100,
    timeUnit: '1s',
    preAllocatedVUs: 100,
    maxVUs: 1500,
    stages: [
      { target: 400, duration: '1m' },
      { target: 1200, duration: '2m' },
      { target: 2000, duration: '1m' },
    ],
  },
};

export const options = {
  scenarios: MODE === 'breakpoint' ? breakpoint : target,
  thresholds:
    MODE === 'breakpoint'
      ? {
          // Stop once it's clearly broken; the point is where, not whether.
          'http_req_duration{kind:read}': [{ threshold: 'p(95)<1000', abortOnFail: true, delayAbortEval: '20s' }],
          'http_req_failed{kind:read}': [{ threshold: 'rate<0.05', abortOnFail: true, delayAbortEval: '20s' }],
        }
      : {
          'http_req_duration{kind:read}': ['p(95)<100'],
          'http_req_duration{kind:write}': ['p(95)<200'],
          http_req_failed: ['rate<0.001'],
        },
  summaryTrendStats: ['avg', 'p(50)', 'p(95)', 'p(99)', 'max'],
};

export function setup() {
  const users = [];
  for (let u = 0; u < USERS; u++) {
    const user = `load-${u}`;
    const ids = [];
    const batch = [];
    for (let i = 0; i < SEED_PER_USER; i++) {
      batch.push([
        'POST',
        `${BASE}/v1/tasks`,
        JSON.stringify({ title: `seed ${i}`, status: i % 3 === 0 ? 'done' : 'todo' }),
        { headers: headers(user) },
      ]);
    }
    for (const res of http.batch(batch)) {
      const body = json(res);
      if (res.status === 201 && body) ids.push(body.id);
    }
    users.push({ user, ids });
  }
  return { users };
}

function pick(arr) {
  return arr[Math.floor(Math.random() * arr.length)];
}

export function read(data) {
  const { user, ids } = pick(data.users);
  const tags = { kind: 'read' };
  const r = Math.random();
  if (r < 0.5) {
    const res = http.get(`${BASE}/v1/tasks/${pick(ids)}`, {
      headers: headers(user),
      tags: { ...tags, name: 'GET /v1/tasks/{id}' },
    });
    ok(res, 'get', 200);
  } else if (r < 0.8) {
    const res = http.get(`${BASE}/v1/tasks?limit=20`, {
      headers: headers(user),
      tags: { ...tags, name: 'GET /v1/tasks' },
    });
    ok(res, 'list', 200);
  } else {
    // Second page: exercises the keyset cursor.
    const first = http.get(`${BASE}/v1/tasks?limit=10&status=todo`, {
      headers: headers(user),
      tags: { ...tags, name: 'GET /v1/tasks?status' },
    });
    const cursor = json(first)?.next_cursor;
    if (cursor) {
      const res = http.get(`${BASE}/v1/tasks?limit=10&status=todo&cursor=${cursor}`, {
        headers: headers(user),
        tags: { ...tags, name: 'GET /v1/tasks?cursor' },
      });
      ok(res, 'page 2', 200);
    }
  }
}

export function write(data) {
  const entry = pick(data.users);
  const tags = { kind: 'write' };
  if (Math.random() < 0.5) {
    const res = http.post(
      `${BASE}/v1/tasks`,
      JSON.stringify({ title: `load ${Date.now()}`, due_at: '2027-01-15T09:00:00Z' }),
      { headers: headers(entry.user), tags: { ...tags, name: 'POST /v1/tasks' } },
    );
    ok(res, 'create', 201);
    return;
  }
  // Read-modify-write with optimistic locking: a 412 means someone else
  // changed the task in between. Expected under load, so not a failure.
  const id = pick(entry.ids);
  const current = http.get(`${BASE}/v1/tasks/${id}`, {
    headers: headers(entry.user),
    tags: { ...tags, name: 'GET /v1/tasks/{id} (for update)' },
  });
  const etag = current.headers.Etag || current.headers.ETag;
  const res = http.patch(
    `${BASE}/v1/tasks/${id}`,
    JSON.stringify({ status: Math.random() < 0.5 ? 'in_progress' : 'todo' }),
    {
      headers: headers(entry.user, { 'If-Match': etag }),
      tags: { ...tags, name: 'PATCH /v1/tasks/{id}' },
      responseCallback: http.expectedStatuses(200, 412),
    },
  );
  if (res.status === 412) conflicts.add(1);
  check(res, { 'patch 200 or 412': (r) => r.status === 200 || r.status === 412 });
}

export function handleSummary(data) {
  return {
    [`loadtest/results/crud-${MODE}.json`]: JSON.stringify(data, null, 2),
    stdout: textSummary(data),
  };
}

function textSummary(data) {
  const m = data.metrics;
  const line = (name, key) => {
    const v = m[key]?.values;
    if (!v) return '';
    return `${name.padEnd(28)} p50 ${v['p(50)'].toFixed(1)}ms  p95 ${v['p(95)'].toFixed(1)}ms  p99 ${v['p(99)'].toFixed(1)}ms  max ${v.max.toFixed(0)}ms\n`;
  };
  let out = `\n== crud (${MODE})\n`;
  out += line('reads', 'http_req_duration{kind:read}');
  out += line('writes', 'http_req_duration{kind:write}');
  out += `requests ${m.http_reqs.values.count}  (${m.http_reqs.values.rate.toFixed(1)}/s)  failed ${(m.http_req_failed.values.rate * 100).toFixed(3)}%\n`;
  out += `dropped iterations ${m.dropped_iterations?.values.count ?? 0}  version conflicts ${m.version_conflicts?.values.count ?? 0}\n`;
  for (const [name, t] of Object.entries(data.metrics)) {
    if (t.thresholds) {
      for (const [expr, res] of Object.entries(t.thresholds)) {
        out += `  ${res.ok ? 'PASS' : 'FAIL'} ${name} ${expr}\n`;
      }
    }
  }
  return out;
}
