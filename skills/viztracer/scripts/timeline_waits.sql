-- Candidate waits: inclusive wall time, not CPU time or proven blocking.
-- Nested rows overlap: never add different names together as total wait.
SELECT p.pid, th.utid, th.name AS thread_name, s.name,
       COUNT(*) AS calls, ROUND(SUM(s.dur) / 1e6, 3) AS inclusive_ms,
       ROUND(MAX(s.dur) / 1e6, 3) AS max_ms
FROM slice s
JOIN thread_track tt ON tt.id = s.track_id
JOIN thread th ON th.utid = tt.utid
LEFT JOIN process p ON p.upid = th.upid
WHERE s.category = 'FEE' AND s.dur >= 0
  AND (s.name IN ('_thread.lock.acquire', 'time.sleep', 'select.select',
                  'select.poll', 'socket.recv', 'socket.socket.recv')
       OR s.name GLOB 'Queue.get (*' OR s.name GLOB 'Thread.join (*'
       OR s.name GLOB 'Popen.wait (*')
GROUP BY th.utid, s.name
ORDER BY inclusive_ms DESC
LIMIT 50;
