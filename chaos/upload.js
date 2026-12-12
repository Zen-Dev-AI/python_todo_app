// Upload N unique PDFs and return without waiting for the jobs: a way to fill
// the parse queue before breaking something.
//
//   k6 run -e DOCS=20 -e PAGES=10 -e USER=chaos chaos/upload.js
import http from 'k6/http';
import { check } from 'k6';
import { BASE, json, meetingPdf } from '../loadtest/lib.js';

const DOCS = Number(__ENV.DOCS || 20);
const PAGES = Number(__ENV.PAGES || 10);
const USER = __ENV.USER || 'chaos';
const RUN = `${Date.now()}`;

export const options = { vus: 1, iterations: 1 };

export default function () {
  for (let i = 0; i < DOCS; i++) {
    const tag = `${RUN}-${i}`;
    const res = http.post(
      `${BASE}/v1/documents`,
      { file: http.file(meetingPdf(tag, PAGES), `chaos-${tag}.pdf`, 'application/pdf') },
      { headers: { 'X-User-Id': USER } },
    );
    check(res, { 'upload 202': (r) => r.status === 202 });
    if (i === 0) console.log(`first job: ${json(res)?.latest_job?.id}`);
  }
}
