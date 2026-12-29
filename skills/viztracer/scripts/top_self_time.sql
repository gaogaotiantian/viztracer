-- Self time per function: wall time inside the function excluding its
-- recorded child calls. Ranks where the time is actually spent.
-- Garbage collection spans (--log_gc) are listed too: their time is
-- subtracted from the call that triggered them.
-- Excludes open slices (dur = -1) and parents with open children, so partial
-- data cannot inflate or shrink a total. Wall time, not CPU time.
-- Tracing overhead inflates very small, very frequent functions; confirm
-- with an uninstrumented run before acting on them (references/overhead.md).
WITH child AS (
  SELECT parent_id, SUM(dur) AS child_ns, SUM(dur < 0) AS open_children
  FROM slice
  WHERE parent_id IS NOT NULL
  GROUP BY parent_id
)
SELECT s.name,
       COUNT(*) AS calls,
       ROUND(SUM(s.dur - COALESCE(c.child_ns, 0)) / 1e6, 3) AS self_ms,
       ROUND(SUM(s.dur - COALESCE(c.child_ns, 0)) * 100.0
             / (SELECT SUM(dur) FROM slice WHERE depth = 0 AND dur >= 0), 1) AS self_pct
FROM slice s
LEFT JOIN child c ON c.parent_id = s.id
WHERE s.category IN ('FEE', 'GC')
  AND s.dur >= 0
  AND COALESCE(c.open_children, 0) = 0
GROUP BY s.name
ORDER BY self_ms DESC
LIMIT 30;
