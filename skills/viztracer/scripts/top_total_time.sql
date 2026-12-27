-- Total (inclusive) time per function: wall time from call to return,
-- including children. Only the outermost call of each name on a stack is
-- counted, so recursion is not counted twice. Totals overlap across rows,
-- so do not add them up. Open slices are skipped; if overview.sql reports
-- open slices, these totals are partial.
SELECT s.name,
       COUNT(*) AS outermost_calls,
       ROUND(SUM(s.dur) / 1e6, 3) AS total_ms,
       ROUND(AVG(s.dur) / 1e3, 3) AS avg_us
FROM slice s
WHERE s.category = 'FEE'
  AND s.dur >= 0
  AND NOT EXISTS (
    SELECT 1 FROM ancestor_slice(s.id) a
    WHERE a.name = s.name AND a.dur >= 0
  )
GROUP BY s.name
ORDER BY total_ms DESC
LIMIT 30;
