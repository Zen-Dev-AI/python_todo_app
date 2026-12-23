# Scaling and cost

Two questions the design leaves open: what breaks first at ten times the load,
and what running this would cost. Load numbers come from
[load-test.md](load-test.md) and [design.md, section 3](design.md#3-scale-estimates).
What wasn't measured is marked as such.

## At 10x

10x the design means 150 req/s at peak, 10,000 documents a day (5,000 in the
peak hour) and 500 repositories. In the order things break:

### 0. One host

Before any number: by default the API and the parse worker share uploads through
a Docker volume. That works on one machine only, and the parsing below needs
several. **Change:** `TODO_STORAGE_BACKEND=s3`, which needs only a bucket
([design.md, section 6](design.md#document-import-flow)). `compose.s3.yaml` runs
the app that way. It has been tested against a local S3-compatible server, not
against AWS.

### 1. Parsing: already at its limit at 1x

- Measured: 1.6 s per page per process, two processes keep 4 CPUs busy, about
  15 five-page PDFs a minute.
- At 1x, the peak hour (500 documents x 10 pages) is 8,000 process-seconds, or
  2.2 processes. There are 2.
- At 10x it is 80,000 process-seconds an hour: **22 processes, 44 CPUs, about
  31 GB** at the measured 1.4 GB each. With today's 2, one peak hour takes 11
  hours to drain.

**Change:** run 11 copies of the worker and scale them on
`todo_queue_depth{queue="parse"}`, not on CPU (a busy worker is always at 100 %,
whether 1 or 1,000 jobs wait). Nothing in the code stops this: claims make extra
workers safe. Next, make a page cheaper: PDFs with a text layer may not need the
layout models, which would need its own quality test.

### 2. Database connections: broken by the fix for parsing

- Today at most 52 of 97 are used (40 API, 4 parse, 8 sync).
- 22 parse processes at 2 each take 44: **92 of 97**. A second API replica
  (+40) goes over.

**Change:** PgBouncer in transaction mode between the app and Postgres. psycopg's
prepared statements need checking against it first. As a stopgap, a pool of 1 in
the parse workers: a worker process runs one job at a time.

### 3. GitHub's rate limit: only on a cold start

- Steady state is fine: 500 repositories every 15 minutes is 2,000 syncs an
  hour, and unchanged ones are `304`s, which are free. 50 warm syncs finished
  in 2.6 s (p95) with a 200 ms GitHub.
- A backfill isn't. At the cap of 50 requests, 500 big repositories need 25,000
  requests against 5,000 an hour per token: 5 hours.

**Change:** a GitHub App, so each installation has its own limit, and a limit on
how many backfills run at once.

### 4. The sweeper after a Redis loss

It re-publishes up to 100 jobs per pass, every 30 s. If Redis lost 5,000 queued
jobs, the last would go out about 25 minutes after the 10-minute wait. **Change:**
a bigger batch. Each job is its own short transaction, so a bigger batch doesn't
hold locks for longer.

### What doesn't break

- **The API.** 150 req/s is well under the ~360 req/s that 2 CPUs served at
  p95 of about 100 ms with every trace kept (~430 with 10 %). A second replica is
  for availability, not load.
- **Postgres CPU**, probably. It stayed under 40 % of 2 CPUs at the API's limit.
  But the test tables were small: 10x is about 50M tasks and 50 GB, and that
  wasn't measured. Test it before trusting it.

## Monthly cost on AWS

A rough estimate at **1x** load. Nothing is deployed: AWS is out of scope for now
([plan.md](plan.md)), so this is arithmetic, not a bill.

**Assumptions:** `us-east-1`, on-demand prices, no free tier or savings plan, 730
hours a month, everything always on, one availability zone for the database.
Tasks run in public subnets with public IPs and closed security groups, which
avoids a NAT gateway. Documents go to S3 and are deleted after 30 days; v1
doesn't delete them yet. S3's requests add about $0.30:
a put, a copy, a get and a delete per document.

| Item | Size | Price | $/month |
| --- | --- | --- | ---: |
| API | Fargate, 2 x (1 vCPU, 2 GB) | $0.04048 per vCPU-hour, $0.004445 per GB-hour | 72.08 |
| Parse worker | Fargate, 4 vCPU, 8 GB (the smallest memory for 4 vCPU) | same | 144.16 |
| Sync worker | Fargate, 1 vCPU, 2 GB | same | 36.04 |
| Beat | Fargate, 0.25 vCPU, 0.5 GB | same | 9.01 |
| Postgres | RDS `db.t4g.medium`, single-AZ | $0.065 per hour | 47.45 |
| Postgres disk | 50 GB gp3 | $0.115 per GB-month | 5.75 |
| Redis | ElastiCache `cache.t4g.small` | $0.032 per hour | 23.36 |
| Load balancer | 1 ALB, 1 LCU on average | $0.0225 + $0.008 per hour | 22.27 |
| Public IPv4 | 7 addresses (5 tasks, 2 for the ALB) | $0.005 per hour each | 25.55 |
| Documents | S3, 60 GB (2 GB a day for 30 days) | $0.023 per GB-month | 1.38 |
| Logs | CloudWatch, 5 GB (a guess, not measured) | $0.50 per GB | 2.50 |
| **Total** | | | **~$390** |

**Not included:** Grafana, metrics and traces, data transfer, image storage,
backups beyond the free allowance, tax, and anyone's time.

What moves the total:

- **Parsing is the biggest line, and mostly idle.** 10,000 pages a day at 1.6 s
  is 4.4 process-hours, or 2.2 hours of a two-process worker. Scaled to zero when
  the queue is empty, at roughly 3 hours a day, it costs about $18 instead of
  $144. The price is a cold start (3.9 GB image, model load) for the first
  document.
- **A standby database** (Multi-AZ) adds about $52. Production should have it.
- **ARM Fargate** is 20 % cheaper: about $52 off. The worker image has only been
  built and run on x86.
- **At 10x, parsing** needs about 22 worker-hours a day: about $130 a month if it
  scales with the queue, against about $1,590 for 11 workers always on. The
  autoscaling matters more than any discount.

**Sources**, read on 2026-12-23 from AWS's public price list for `us-east-1`
(published 10 to 18 December 2026):
[Fargate](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonECS/current/us-east-1/index.csv),
[RDS](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonRDS/current/us-east-1/index.csv),
[ElastiCache](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonElastiCache/current/us-east-1/index.csv),
[ALB](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AWSELB/current/us-east-1/index.csv),
[public IPv4](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonVPC/current/us-east-1/index.csv),
[S3](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonS3/current/us-east-1/index.csv),
[CloudWatch](https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/AmazonCloudWatch/current/us-east-1/index.csv).
Prices change, so check them again before relying on this.
