-- Trace health. Run this first, before trusting any other number.
-- Each result set answers one question. Run it with:
--   vizquery query --format csv --no-agent -f overview.sql trace.json

-- 1. Recording metadata. viztracer_overflow = 1 means the circular buffer
--    dropped the oldest events (raise --tracer_entries). No rows at all means
--    the file was not written by VizTracer or is not a VizTracer trace.
SELECT name, str_value, int_value FROM metadata
WHERE name GLOB 'json_metadata.viztracer_*'
  AND name NOT GLOB '*viztracer_file_info';

-- 2. Import problems. Any row here means the timeline may not match the code.
SELECT name, severity, source, value FROM stats
WHERE value > 0 AND severity != 'info';

-- 3. Open slices: calls still running when the trace stopped (dur = -1).
SELECT COUNT(*) AS open_slices FROM slice WHERE dur = -1;

-- 4. Shape. Only threads that recorded slices are counted: Perfetto adds
--    placeholder rows (utid 0, and a pid-as-tid row on macOS).
SELECT (SELECT COUNT(*) FROM slice) AS slices,
       (SELECT COUNT(*) FROM process WHERE upid != 0) AS processes,
       (SELECT COUNT(DISTINCT tt.utid) FROM slice s
        JOIN thread_track tt ON tt.id = s.track_id) AS threads,
       (SELECT MIN(ts) FROM slice) AS first_ts_ns,
       (SELECT MAX(ts + MAX(dur, 0)) FROM slice) AS last_ts_ns,
       ROUND(((SELECT MAX(ts + MAX(dur, 0)) FROM slice)
              - (SELECT MIN(ts) FROM slice)) / 1e6, 3) AS span_ms;
