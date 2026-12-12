// Upload burst: many documents arrive at once, then we watch the parse queue
// drain. Measures upload latency (API) and job lag: created_at -> finished_at
// from the job itself (one clock: the database's).
//
//   k6 run loadtest/upload_burst.js
//   k6 run -e DOCS=200 -e PAGES=10 loadtest/upload_burst.js
import http from 'k6/http';
import { check } from 'k6';
import { Counter, Trend } from 'k6/metrics';
import { BASE, headers, json, meetingMarkdown, meetingPdf, secondsBetween, waitForJob } from './lib.js';

const DOCS = Number(__ENV.DOCS || 100);
const PAGES = Number(__ENV.PAGES || 5);
const RUN = `${Date.now()}`;

const jobLag = new Trend('job_lag_s');
const queueWait = new Trend('job_queue_wait_s');
const parseTime = new Trend('job_parse_s');
const deadJobs = new Counter('jobs_dead');
const lostJobs = new Counter('jobs_not_finished');

export const options = {
  scenarios: {
    burst: {
      // Every document is uploaded by its own iteration, 50 at a time:
      // the queue fills in seconds, then each VU waits for its job.
      executor: 'shared-iterations',
      vus: 50,
      iterations: DOCS,
      maxDuration: '15m',
    },
  },
  thresholds: {
    'http_req_duration{name:POST /v1/documents}': ['p(95)<1000'],
    job_lag_s: ['p(95)<120'],
    jobs_dead: ['count==0'],
    jobs_not_finished: ['count==0'],
  },
  summaryTrendStats: ['avg', 'p(50)', 'p(95)', 'max'],
};

export default function () {
  const n = __ITER + __VU * 100000;
  const user = `burst-${__VU % 10}`;
  const tag = `${RUN}-${n}`;
  const isPdf = Math.random() < 0.8;
  const file = isPdf
    ? http.file(meetingPdf(tag, PAGES), `notes-${tag}.pdf`, 'application/pdf')
    : http.file(meetingMarkdown(tag), `notes-${tag}.md`, 'text/markdown');

  const res = http.post(`${BASE}/v1/documents`, { file }, {
    headers: { 'X-User-Id': user },
    tags: { name: 'POST /v1/documents' },
  });
  if (!check(res, { 'upload 202': (r) => r.status === 202 })) return;
  const jobId = json(res).latest_job.id;

  const job = waitForJob(user, jobId, 600, 2);
  if (job === null) {
    lostJobs.add(1);
    return;
  }
  if (job.status === 'dead') {
    deadJobs.add(1);
    return;
  }
  const kind = isPdf ? 'pdf' : 'md';
  jobLag.add(secondsBetween(job.created_at, job.finished_at), { kind });
  queueWait.add(secondsBetween(job.created_at, job.started_at), { kind });
  parseTime.add(secondsBetween(job.started_at, job.finished_at), { kind });
  check(job, { 'tasks extracted': (j) => (j.stats?.items ?? 0) > 0 });
}

export function handleSummary(data) {
  const m = data.metrics;
  const t = (name) => {
    const v = m[name]?.values;
    return v ? `p50 ${v['p(50)'].toFixed(1)}s  p95 ${v['p(95)'].toFixed(1)}s  max ${v.max.toFixed(1)}s` : 'n/a';
  };
  const up = m['http_req_duration{name:POST /v1/documents}']?.values;
  let out = `\n== upload burst: ${DOCS} documents, PDFs of ${PAGES} pages\n`;
  out += `upload      p50 ${up['p(50)'].toFixed(0)}ms  p95 ${up['p(95)'].toFixed(0)}ms\n`;
  out += `job lag     ${t('job_lag_s')}\n`;
  out += `queue wait  ${t('job_queue_wait_s')}\n`;
  out += `parse time  ${t('job_parse_s')}\n`;
  out += `dead ${m.jobs_dead?.values.count ?? 0}  unfinished ${m.jobs_not_finished?.values.count ?? 0}  run time ${(data.state.testRunDurationMs / 1000).toFixed(0)}s\n`;
  return {
    [`loadtest/results/upload-burst-${DOCS}x${PAGES}.json`]: JSON.stringify(data, null, 2),
    stdout: out,
  };
}
