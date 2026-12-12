// Sync storm: SOURCES repositories all asked to sync at the same moment,
// against a fake GitHub that answers slowly. Shows how the sync worker's
// concurrency, the per-source "one active sync" rule and ETags behave.
//
//   k6 run loadtest/sync_storm.js
//   k6 run -e SOURCES=100 -e LATENCY_MS=500 loadtest/sync_storm.js
import http from 'k6/http';
import { check } from 'k6';
import { Counter, Trend } from 'k6/metrics';
import { BASE, FAKE_GITHUB, headers, json, secondsBetween, waitForJob } from './lib.js';

const SOURCES = Number(__ENV.SOURCES || 50);
const LATENCY_MS = Number(__ENV.LATENCY_MS || 200);
const ROUNDS = 2; // round 2 should be all 304 Not Modified
const USER = 'storm';

const jobLag = new Trend('sync_lag_s');
const conflicts = new Counter('sync_conflicts');
const notModified = new Counter('sync_not_modified');
const failed = new Counter('sync_failed');

export const options = {
  scenarios: {
    storm: {
      executor: 'per-vu-iterations',
      vus: SOURCES,
      iterations: ROUNDS,
      maxDuration: '10m',
    },
  },
  thresholds: {
    sync_failed: ['count==0'],
    'http_req_duration{name:POST /v1/sources/{id}/sync}': ['p(95)<500'],
  },
  summaryTrendStats: ['avg', 'p(50)', 'p(95)', 'max'],
};

export function setup() {
  http.post(`${FAKE_GITHUB}/_admin/config`, JSON.stringify({ latency_ms: LATENCY_MS, error_rate: 0, rate_limited: false }), {
    headers: { 'Content-Type': 'application/json' },
  });
  const existing = json(http.get(`${BASE}/v1/sources`, { headers: headers(USER) })) || [];
  const ids = existing.map((s) => s.id);
  for (let i = ids.length; i < SOURCES; i++) {
    const res = http.post(`${BASE}/v1/sources`, JSON.stringify({ repo_owner: 'storm', repo_name: `repo-${i}` }), {
      headers: headers(USER),
    });
    ids.push(json(res).id);
  }
  return { ids: ids.slice(0, SOURCES) };
}

export default function (data) {
  const id = data.ids[__VU - 1];
  const res = http.post(`${BASE}/v1/sources/${id}/sync`, null, {
    headers: headers(USER),
    tags: { name: 'POST /v1/sources/{id}/sync' },
    responseCallback: http.expectedStatuses(202, 409),
  });
  if (res.status === 409) {
    conflicts.add(1); // a sync for this source is already pending or running
    return;
  }
  check(res, { 'sync 202': (r) => r.status === 202 });
  const job = waitForJob(USER, json(res).id, 300, 1);
  if (job === null || job.status !== 'succeeded') {
    failed.add(1);
    return;
  }
  jobLag.add(secondsBetween(job.created_at, job.finished_at), { round: String(__ITER + 1) });
  if (job.stats?.not_modified) notModified.add(1);
}

export function teardown() {
  http.post(`${FAKE_GITHUB}/_admin/config`, JSON.stringify({ latency_ms: 0, error_rate: 0, rate_limited: false }), {
    headers: { 'Content-Type': 'application/json' },
  });
}

export function handleSummary(data) {
  const m = data.metrics;
  const lag = (key) => {
    const v = m[key]?.values;
    return v ? `p50 ${v['p(50)'].toFixed(1)}s  p95 ${v['p(95)'].toFixed(1)}s  max ${v.max.toFixed(1)}s` : 'n/a';
  };
  let out = `\n== sync storm: ${SOURCES} sources x ${ROUNDS} rounds, GitHub latency ${LATENCY_MS}ms\n`;
  out += `sync lag (all)  ${lag('sync_lag_s')}\n`;
  out += `not modified ${m.sync_not_modified?.values.count ?? 0}  conflicts ${m.sync_conflicts?.values.count ?? 0}  failed ${m.sync_failed?.values.count ?? 0}\n`;
  return {
    [`loadtest/results/sync-storm-${SOURCES}.json`]: JSON.stringify(data, null, 2),
    stdout: out,
  };
}
