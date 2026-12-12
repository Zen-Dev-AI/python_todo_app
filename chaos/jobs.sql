-- Job states for one owner: psql -v owner=chaos -f chaos/jobs.sql
SELECT status, count(*) AS jobs, max(attempts) AS max_attempts,
       min(updated_at)::time(0) AS oldest_update, string_agg(DISTINCT error_code, ',') AS errors
FROM import_jobs WHERE owner_id = :'owner' GROUP BY status ORDER BY status;
