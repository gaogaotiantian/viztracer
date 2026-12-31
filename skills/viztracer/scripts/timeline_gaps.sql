-- Gaps between completed, depth-zero slices on each track. Unrecorded is not
-- idle: the thread may wait, run untraced or filtered code, or not exist yet.
-- Partial/open slices and capture boundaries are excluded.
WITH top AS (
  SELECT s.track_id, s.ts, s.dur,
         LAG(s.ts + s.dur) OVER (PARTITION BY s.track_id ORDER BY s.ts, s.id) AS prev_end
  FROM slice s JOIN thread_track tt ON tt.id = s.track_id
  WHERE s.depth = 0 AND s.dur >= 0 AND s.category = 'FEE'
)
SELECT p.pid, th.utid, th.name AS thread_name, top.prev_end AS gap_start,
       top.ts AS gap_end, ROUND((top.ts - top.prev_end) / 1e6, 3) AS gap_ms
FROM top JOIN thread_track tt ON tt.id = top.track_id
JOIN thread th ON th.utid = tt.utid LEFT JOIN process p ON p.upid = th.upid
WHERE top.prev_end IS NOT NULL AND top.ts > top.prev_end
ORDER BY gap_ms DESC LIMIT 50;
