# SQL cookbook for VizTracer traces

Every ```sql block here runs as written against a VizTracer JSON trace
(`skills/tests/test_scripts.py` enforces this). Run one by piping it to
`-f -`, which also keeps leading `--` comments from being read as options:

```sh
vizquery query --format csv --no-agent -f - trace.json <<'SQL'
... the query from a block ...
SQL
```

Blocks that name a function use `tiny` as the example. Replace it with the
name you are investigating. A function's name in the trace is
`qualname (file:line)`, so match it with `GLOB 'name (*'`. Replacing the name
only changes the literal; the rest of each block stays the same.

Units: `ts` and `dur` are nanoseconds. Divide by `1e6` for milliseconds.
Before you trust a block, run [overview.sql](../scripts/overview.sql) to check
overflow, open slices and import errors.

For event order, call paths that led to a call, and concurrency questions, see
[timeline.md](timeline.md).

## Self time

The scripts already do this: [top_self_time.sql](../scripts/top_self_time.sql).
Garbage collection spans (`category = 'GC'`) count as self time of their own,
not of the call that triggered them.
Self time per **process** (one row per pid):

```sql
WITH child AS (
  SELECT parent_id, SUM(dur) AS child_ns, SUM(dur < 0) AS open_children
  FROM slice WHERE parent_id IS NOT NULL GROUP BY parent_id
),
self_time AS (
  SELECT s.id, s.dur - COALESCE(c.child_ns, 0) AS self_ns
  FROM slice s LEFT JOIN child c ON c.parent_id = s.id
  WHERE s.category IN ('FEE', 'GC') AND s.dur >= 0 AND COALESCE(c.open_children, 0) = 0
)
SELECT p.pid, p.name AS process_name,
       COUNT(*) AS calls,
       ROUND(SUM(st.self_ns) / 1e6, 3) AS self_ms
FROM self_time st
JOIN slice s ON s.id = st.id
JOIN thread_track tt ON tt.id = s.track_id
JOIN thread th ON th.utid = tt.utid
JOIN process p ON p.upid = th.upid
GROUP BY p.upid
ORDER BY self_ms DESC;
```

## Inclusive (total) time

The scripts already do this: [top_total_time.sql](../scripts/top_total_time.sql).
Only the outermost call of each name on a stack is summed, so recursion is not
double-counted:

```sql
SELECT s.name, COUNT(*) AS outermost_calls, ROUND(SUM(s.dur) / 1e6, 3) AS total_ms
FROM slice s
WHERE s.category = 'FEE' AND s.dur >= 0
  AND NOT EXISTS (SELECT 1 FROM ancestor_slice(s.id) a WHERE a.name = s.name AND a.dur >= 0)
GROUP BY s.name
ORDER BY total_ms DESC
LIMIT 20;
```

## Call counts and per-call cost

The scripts already do this: [call_counts.sql](../scripts/call_counts.sql).
Distribution of one function's call durations, as powers of ten. One slow
outlier and many small calls look different here:

```sql
SELECT CAST(ROUND(LOG10(MAX(dur, 1))) AS INT) AS ten_to_the_ns, COUNT(*) AS calls
FROM slice
WHERE name GLOB 'tiny (*' AND dur >= 0
GROUP BY ten_to_the_ns
ORDER BY ten_to_the_ns;
```

## Callers of a function

Direct callers, with how often each one called it:

```sql
SELECT p.name AS caller, COUNT(*) AS calls
FROM slice s
JOIN slice p ON p.id = s.parent_id
WHERE s.name GLOB 'tiny (*'
GROUP BY p.name
ORDER BY calls DESC
LIMIT 20;
```

## Callees of a function

What a function spends its time in, by direct child:

```sql
SELECT c.name AS callee, COUNT(*) AS calls, ROUND(SUM(c.dur) / 1e6, 3) AS total_ms
FROM slice s
JOIN slice c ON c.parent_id = s.id
WHERE s.name GLOB 'batch (*' AND s.dur >= 0
GROUP BY c.name
ORDER BY total_ms DESC
LIMIT 20;
```

## Slowest instances of a function

Individual calls, longest first, with their thread and process. Shows whether
slowness comes from a few calls or from all of them:

```sql
SELECT s.id, s.ts, ROUND(s.dur / 1e6, 3) AS dur_ms, s.depth,
       p.pid, th.name AS thread_name
FROM slice s
JOIN thread_track tt ON tt.id = s.track_id
JOIN thread th ON th.utid = tt.utid
JOIN process p ON p.upid = th.upid
WHERE s.name GLOB 'batch (*' AND s.dur >= 0
ORDER BY s.dur DESC
LIMIT 10;
```

## Arguments and return values

Requires `--log_func_args` and/or `--log_func_retval` at record time. Values are
repr strings:

```sql
SELECT s.ts, ROUND(s.dur / 1e3, 1) AS dur_us,
       EXTRACT_ARG(s.arg_set_id, 'args.func_args.n') AS n,
       EXTRACT_ARG(s.arg_set_id, 'args.return_value') AS return_value
FROM slice s
WHERE s.name GLOB 'crunch (*'
ORDER BY s.dur DESC
LIMIT 10;
```

## Recursion depth

Deepest nesting of each function's own calls, counting only frames of the same
name on the stack. Recursive functions show a value above 1:

```sql
SELECT s.name, MAX(same_name_depth) AS max_recursion
FROM (
  SELECT s.id, s.name,
         1 + (SELECT COUNT(*) FROM ancestor_slice(s.id) a WHERE a.name = s.name)
           AS same_name_depth
  FROM slice s
  WHERE s.category = 'FEE' AND s.name GLOB 'fib (*'
) AS s
GROUP BY s.name;
```

Deepest call stack overall, per thread:

```sql
SELECT th.utid, th.name AS thread_name, MAX(s.depth) AS max_stack_depth
FROM slice s
JOIN thread_track tt ON tt.id = s.track_id
JOIN thread th ON th.utid = tt.utid
WHERE s.category = 'FEE'
GROUP BY th.utid
ORDER BY max_stack_depth DESC;
```

## Gaps between top-level calls (idle or untraced time)

Time on a track between the end of one top-level call and the start of the
next. A gap means no recorded slice: the thread may have been waiting, running
code that was not traced (for example after `--exclude_files` or
`--min_duration`), not started yet, or finished. It does not prove idle CPU or
name a blocking cause. [timeline_gaps.sql](../scripts/timeline_gaps.sql) gives
the per-thread view:

```sql
WITH top AS (
  SELECT s.track_id, s.ts, s.dur,
         LAG(s.ts + s.dur) OVER (PARTITION BY s.track_id ORDER BY s.ts) AS prev_end
  FROM slice s
  WHERE s.depth = 0 AND s.dur >= 0
)
SELECT track_id, ts, ROUND((ts - prev_end) / 1e6, 3) AS gap_ms
FROM top
WHERE prev_end IS NOT NULL
ORDER BY gap_ms DESC
LIMIT 10;
```

## Long top-level calls (possible blocking)

Top-level calls longer than 10 ms on any thread or task. Under `--log_async` each
asyncio task is its own track, so a blocked event loop shows up as one long
slice on a task track (or on the main thread) while the other tasks stall:

```sql
SELECT th.name AS thread_name, s.name, ROUND(s.dur / 1e6, 3) AS dur_ms, s.ts
FROM slice s
JOIN thread_track tt ON tt.id = s.track_id
JOIN thread th ON th.utid = tt.utid
WHERE s.depth = 0 AND s.dur > 10000000
ORDER BY s.dur DESC
LIMIT 20;
```

## Instants and counters

Instant events (`log_instant`, `--log_var`):

```sql
SELECT s.ts, s.name, EXTRACT_ARG(s.arg_set_id, 'args.key') AS key
FROM slice s
WHERE s.category = 'INSTANT'
ORDER BY s.ts
LIMIT 50;
```

Counter tracks, with value range (`VizCounter`, numeric `log_var`):

```sql
SELECT ct.name, COUNT(*) AS samples, MIN(c.value) AS min_value, MAX(c.value) AS max_value
FROM counter c
JOIN counter_track ct ON ct.id = c.track_id
GROUP BY ct.name
ORDER BY ct.name;
```

Garbage collection (`--log_gc`): how often each generation ran, and how
long it paused the program:

```sql
SELECT EXTRACT_ARG(arg_set_id, 'args.generation') AS generation,
       COUNT(*) AS collections,
       ROUND(SUM(dur) / 1e6, 3) AS total_ms,
       ROUND(MAX(dur) / 1e6, 3) AS max_ms
FROM slice
WHERE category = 'GC'
GROUP BY generation
ORDER BY generation;
```

## Import and overflow checks

Diagnostics that matter for completeness. Run this before any table above:

```sql
SELECT name, severity, source, value
FROM stats
WHERE value > 0 AND severity != 'info';
```

```sql
SELECT name, str_value, int_value
FROM metadata
WHERE name = 'json_metadata.viztracer_overflow';
```

## Per-thread view

Total top-level time per thread and process:

```sql
SELECT p.pid, p.name AS process_name, th.utid, th.name AS thread_name,
       ROUND(SUM(CASE WHEN s.depth = 0 THEN s.dur END) / 1e6, 3) AS top_level_ms,
       COUNT(s.id) AS slices
FROM thread th
JOIN thread_track tt ON tt.utid = th.utid
JOIN slice s ON s.track_id = tt.id AND s.dur >= 0
LEFT JOIN process p ON p.upid = th.upid
GROUP BY th.utid
ORDER BY top_level_ms DESC;
```
