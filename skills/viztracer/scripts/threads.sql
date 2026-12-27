-- Threads and processes that recorded slices. Join on utid/upid, not tid:
-- async tasks get fake tids (see references/trace-model.md).
-- utid 0 / upid 0 are Perfetto placeholders.
SELECT p.upid,
       p.pid,
       p.name AS process_name,
       th.utid,
       th.tid,
       th.name AS thread_name,
       COUNT(s.id) AS slices,
       SUM(s.depth = 0) AS top_level_slices,
       ROUND(SUM(CASE WHEN s.depth = 0 THEN s.dur END) / 1e6, 3) AS top_level_ms
FROM thread th
LEFT JOIN process p ON p.upid = th.upid
LEFT JOIN thread_track tt ON tt.utid = th.utid
LEFT JOIN slice s ON s.track_id = tt.id AND s.dur >= 0
WHERE th.utid != 0
GROUP BY th.utid
HAVING COUNT(s.id) > 0
ORDER BY slices DESC;
