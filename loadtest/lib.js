// Shared helpers for the k6 scenarios.
import http from 'k6/http';
import { check, sleep } from 'k6';

export const BASE = __ENV.BASE_URL || 'http://localhost:8000';
export const FAKE_GITHUB = __ENV.FAKE_GITHUB_URL || 'http://localhost:9000';

export function headers(user, extra = {}) {
  return { 'X-User-Id': user, 'Content-Type': 'application/json', ...extra };
}

export function json(res) {
  try {
    return res.json();
  } catch {
    return null;
  }
}

// Poll a job until it finishes. Returns the job, or null on timeout.
export function waitForJob(user, jobId, timeoutS = 300, everyS = 1) {
  const deadline = Date.now() + timeoutS * 1000;
  while (Date.now() < deadline) {
    const res = http.get(`${BASE}/v1/jobs/${jobId}`, {
      headers: headers(user),
      tags: { name: 'GET /v1/jobs/{id} (poll)' },
    });
    const job = json(res);
    if (job && (job.status === 'succeeded' || job.status === 'dead')) {
      return job;
    }
    sleep(everyS);
  }
  return null;
}

// Seconds between two ISO timestamps from the server (one clock, so no skew).
export function secondsBetween(a, b) {
  return (Date.parse(b) - Date.parse(a)) / 1000;
}

// A small valid PDF with `pages` pages of meeting notes. Each call can carry
// a unique tag, so uploads are not de-duplicated by their SHA-256.
export function meetingPdf(tag, pages = 1) {
  const enc = (s) => s.replace(/\\/g, '\\\\').replace(/\(/g, '\\(').replace(/\)/g, '\\)');
  const objects = ['<</Type/Catalog/Pages 2 0 R>>', null];
  const kids = [];
  const font = 3 + pages * 2;
  for (let p = 0; p < pages; p++) {
    const lines = [
      `Meeting ${tag} - page ${p + 1}`,
      '',
      'We reviewed the launch plan, the budget and the hiring pipeline.',
      'Action items:',
      `- Dana to send the updated deck for ${tag} by Friday`,
      `- Sam will book the venue (page ${p + 1})`,
      '- Review the budget (owner: Lee)',
      `TODO: renew the TLS certificate ${tag}-${p} by 2026-12-20`,
    ];
    const body =
      'BT /F1 11 Tf 50 780 Td 15 TL\n' + lines.map((l) => `(${enc(l)}) Tj T*`).join('\n') + '\nET';
    const pageNo = 3 + p * 2;
    kids.push(`${pageNo} 0 R`);
    objects.push(
      `<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]/Contents ${pageNo + 1} 0 R/Resources<</Font<</F1 ${font} 0 R>>>>>>`,
    );
    objects.push(`<</Length ${body.length}>>\nstream\n${body}\nendstream`);
  }
  objects[1] = `<</Type/Pages/Kids[${kids.join(' ')}]/Count ${pages}>>`;
  objects.push('<</Type/Font/Subtype/Type1/BaseFont/Helvetica/Encoding/WinAnsiEncoding>>');

  let out = '%PDF-1.4\n';
  const offsets = [];
  objects.forEach((obj, i) => {
    offsets.push(out.length);
    out += `${i + 1} 0 obj\n${obj}\nendobj\n`;
  });
  const xref = out.length;
  out += `xref\n0 ${objects.length + 1}\n0000000000 65535 f \n`;
  out += offsets.map((o) => `${String(o).padStart(10, '0')} 00000 n \n`).join('');
  out += `trailer\n<</Size ${objects.length + 1}/Root 1 0 R>>\nstartxref\n${xref}\n%%EOF\n`;
  return out; // ASCII only, so string length == byte length
}

export function meetingMarkdown(tag) {
  return [
    `# Meeting ${tag}`,
    '',
    '## Action items',
    `- [ ] Dana to send the deck for ${tag} by Friday`,
    '- [ ] Sam will book the venue',
    `TODO: renew the certificate ${tag} by 2026-12-20`,
    '',
  ].join('\n');
}

export function ok(res, name, code) {
  return check(res, { [`${name} ${code}`]: (r) => r.status === code });
}
