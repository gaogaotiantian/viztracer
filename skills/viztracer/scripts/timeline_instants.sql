-- Only thread-scoped instants have a thread track and stack parent.
-- Process/global instants have no unique thread; NULL is intentional.
SELECT e.id, e.ts, e.name, tr.type AS track_type, p.pid,
       th.utid, th.name AS thread_name, parent.name AS enclosing_call
FROM slice e
JOIN track tr ON tr.id = e.track_id
LEFT JOIN thread_track tt ON tt.id = tr.id
LEFT JOIN thread th ON th.utid = tt.utid
LEFT JOIN process p ON p.upid = COALESCE(th.upid, EXTRACT_ARG(tr.dimension_arg_set_id, 'upid'))
LEFT JOIN slice parent ON parent.id = e.parent_id
WHERE e.category = 'INSTANT'
ORDER BY e.ts
LIMIT 100;
