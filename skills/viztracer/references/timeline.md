# SQL recipes: timeline, paths, concurrency, hot spots

Run a block with `vizquery query --format csv --no-agent -f - trace.json`
(stdin), with the names replaced by exact names from the trace. `ts`/`dur`
are ns; `upid`/`utid` tell reused OS ids apart. Run
[overview.sql](../scripts/overview.sql) first: overflow, open slices,
filters, `--min_duration` or import errors can invalidate an answer.

## Did it happen? When?

```sql
SELECT COUNT(*) AS observed_calls, MIN(ts) AS first_ts, MAX(ts) AS last_ts
FROM slice WHERE category = 'FEE' AND name GLOB 'target (*';
```

Zero means no *recorded* matching call: check the name, the window,
threads and processes, filters, sparse mode, `--min_duration` and overflow.
For each call's values, record with `--log_func_args`/`--log_func_retval`
(repr strings, possibly secret). A missing return value is an exception, an
open call or no logging, not `None`.

```sql
SELECT s.id, s.ts, s.dur, s.name, p.name AS caller,
       EXTRACT_ARG(s.arg_set_id, 'args.func_args.value') AS value,
       EXTRACT_ARG(s.arg_set_id, 'args.return_value') AS result
FROM slice s LEFT JOIN slice p ON p.id = s.parent_id
WHERE s.category = 'FEE' AND s.name GLOB 'target (*'
ORDER BY s.ts, s.id LIMIT 50;
```

## Which path led there?

`parent_id` is the nearest *recorded* parent, not necessarily the caller.
Each target call with its recorded ancestors, outermost first; then
`descendant_slice` (all depths) for the other direction:

```sql
SELECT s.id AS call_id, s.ts, a.depth, a.name AS ancestor
FROM slice s JOIN ancestor_slice(s.id) a
WHERE s.category = 'FEE' AND s.name GLOB 'target (*'
ORDER BY s.ts, s.id, a.depth LIMIT 100;
```

```sql
SELECT s.id AS parent_id, d.id AS descendant_id, d.ts, d.name
FROM slice s JOIN descendant_slice(s.id) d
WHERE s.name GLOB 'bad_path (*' AND d.name GLOB 'target (*'
ORDER BY d.ts, d.id LIMIT 50;
```

## What preceded an event?

A thread-scoped instant nests under the recorded call it was logged in
([timeline_instants.sql](../scripts/timeline_instants.sql) shows scopes):

```sql
SELECT e.id AS event_id, e.ts, e.name AS event, a.depth, a.name AS enclosing
FROM slice e JOIN ancestor_slice(e.id) a
WHERE e.category = 'INSTANT' AND e.name = 'swallowed'
ORDER BY e.ts, a.depth LIMIT 100;
```

Exception instants (`--log_exception`) are process-scoped and prints global:
they name no thread, so don't join them to a thread by timestamp. This lists
**candidate** enclosing calls (the exception's process from its track; any
process for a print); even the deepest is not proven the emitter, so label
the result ambiguous. Under `--log_async`, instants stay on the OS thread
while slices move to task tracks.

```sql
WITH events AS (
  SELECT e.id, e.ts, e.name, tr.type,
         EXTRACT_ARG(tr.dimension_arg_set_id, 'upid') AS upid
  FROM slice e JOIN track tr ON tr.id = e.track_id
  WHERE e.category = 'INSTANT'
    AND (e.name GLOB 'Exception - ValueError*' OR e.name GLOB 'print - caught*')
    AND tr.type IN ('chrome_process_instant', 'legacy_chrome_global_instants')
  ORDER BY e.ts LIMIT 10
)
SELECT e.id AS event_id, e.name AS event, e.ts, e.type AS event_scope,
       p.pid, th.utid, th.name AS thread_name, s.depth, s.name AS candidate
FROM events e JOIN slice s ON s.ts <= e.ts AND e.ts < s.ts + s.dur
JOIN thread_track tt ON tt.id = s.track_id JOIN thread th ON th.utid = tt.utid
LEFT JOIN process p ON p.upid = th.upid
WHERE s.category = 'FEE' AND s.dur > 0
  AND (e.type = 'legacy_chrome_global_instants' OR th.upid = e.upid)
ORDER BY e.ts, s.depth DESC LIMIT 100;
```

## What was each thread doing at time T?

The innermost completed call on each track containing T (here the first
`acquired` instant). No row means no recorded call, not idle; a thread can be
blocked inside its slice.

```sql
WITH anchor AS (
  SELECT MIN(ts) AS t FROM slice WHERE category = 'INSTANT' AND name = 'acquired'
)
SELECT p.pid, th.utid, th.name AS thread_name, s.id, s.name, s.ts, s.dur
FROM anchor, slice s
JOIN thread_track tt ON tt.id = s.track_id
JOIN thread th ON th.utid = tt.utid
LEFT JOIN process p ON p.upid = th.upid
WHERE s.category = 'FEE' AND s.dur >= 0 AND s.ts <= anchor.t AND anchor.t < s.ts + s.dur
  AND NOT EXISTS (
    SELECT 1 FROM slice c WHERE c.parent_id = s.id AND c.category = 'FEE'
      AND c.dur >= 0 AND c.ts <= anchor.t AND anchor.t < c.ts + c.dur
  )
ORDER BY p.pid, th.utid LIMIT 100;
```

## Overlap or serialization?

One row per intersecting pair on different tracks of a process, with the
intersection length (wall time, not CPU). Nested calls multiply rows: don't
sum them. Empty means no observed overlap for these names.

```sql
SELECT a.id AS a_id, b.id AS b_id, a.ts AS a_ts, b.ts AS b_ts,
       MAX(a.ts, b.ts) AS overlap_start, MIN(a.ts + a.dur, b.ts + b.dur) AS overlap_end,
       MIN(a.ts + a.dur, b.ts + b.dur) - MAX(a.ts, b.ts) AS overlap_ns
FROM slice a JOIN thread_track at ON at.id = a.track_id
JOIN thread ta ON ta.utid = at.utid
JOIN slice b ON a.track_id != b.track_id
JOIN thread_track bt ON bt.id = b.track_id
JOIN thread tb ON tb.utid = bt.utid AND tb.upid = ta.upid
WHERE a.name GLOB '*holder (*' AND b.name GLOB '*contender (*'
  AND a.category = 'FEE' AND b.category = 'FEE' AND a.dur > 0 AND b.dur > 0
  AND a.ts < b.ts + b.dur AND b.ts < a.ts + a.dur
ORDER BY overlap_ns DESC LIMIT 50;
```

Overlap or a long wait doesn't prove lock ownership, parallel CPU, a race or
a deadlock: log ownership and handoffs with thread-scoped instants. A
contended `with lock:` fires no call event (its wait is the caller's own
time); `lock.acquire()` shows as a C slice. A slow call that is all self time
is usually waiting where no call is recorded: a `with lock:`, the GIL held by
another thread's C call, or GC (`--log_gc`). Names differ across versions:
inspect them. [timeline_waits.sql](../scripts/timeline_waits.sql) lists
candidate waits, [timeline_gaps.sql](../scripts/timeline_gaps.sql) unrecorded
gaps; nested waits (`Queue.get`, `Thread.join`, `Popen.wait`) must not be
added up. Socket and native waits may show only as a C call or not at all.

## Across processes and asyncio

Handoff markers of a combined multiprocess trace, in `ts` order with process
identity; causality comes from the send/receive itself, not order alone:

```sql
SELECT s.ts, s.name, p.upid, p.pid, th.utid, th.name AS thread_name
FROM slice s JOIN thread_track tt ON tt.id = s.track_id
JOIN thread th ON th.utid = tt.utid JOIN process p ON p.upid = th.upid
WHERE s.category = 'INSTANT' AND s.name IN
  ('parent sending', 'child received', 'child sending', 'parent received')
ORDER BY s.ts, s.id LIMIT 50;
```

Same-host children share the clock. Separately captured traces need their
base time checked; `--align_combine` shifts each to its sync marker or first
event, so it keeps no real offsets, and other hosts need clock sync.

For asyncio, record with `--log_async`: a synchronous call (a `time.sleep`)
in one task overlapping another task's start-to-resume interval supports a
blocked loop. Task tracks use synthetic tids, split at awaits, and are not OS
threads; confirm with instrumentation and a repeat run.

## Hot spots

Blocks name the function `tiny`, `batch`, `crunch` or `fib`; replace the
literal. The scripts already rank self time, total time and call counts.
Duration spread of one function (one slow outlier vs many small calls),
direct callers, and what a function spends its time in:

```sql
SELECT CAST(ROUND(LOG10(MAX(dur, 1))) AS INT) AS ten_to_the_ns, COUNT(*) AS calls
FROM slice
WHERE name GLOB 'tiny (*' AND dur >= 0
GROUP BY ten_to_the_ns
ORDER BY ten_to_the_ns;
```

```sql
SELECT p.name AS caller, COUNT(*) AS calls
FROM slice s
JOIN slice p ON p.id = s.parent_id
WHERE s.name GLOB 'tiny (*'
GROUP BY p.name
ORDER BY calls DESC
LIMIT 20;
```

```sql
SELECT c.name AS callee, COUNT(*) AS calls, ROUND(SUM(c.dur) / 1e6, 3) AS total_ms
FROM slice s
JOIN slice c ON c.parent_id = s.id
WHERE s.name GLOB 'batch (*' AND s.dur >= 0
GROUP BY c.name
ORDER BY total_ms DESC
LIMIT 20;
```

Slowest calls with their thread and process (a few calls, or all of them?):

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

Recursion depth (above 1: recursive), and top-level calls over 10 ms, which
under `--log_async` show a blocked event loop as one long task slice:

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

```sql
SELECT th.name AS thread_name, s.name, ROUND(s.dur / 1e6, 3) AS dur_ms, s.ts
FROM slice s
JOIN thread_track tt ON tt.id = s.track_id
JOIN thread th ON th.utid = tt.utid
WHERE s.depth = 0 AND s.dur > 10000000
ORDER BY s.dur DESC
LIMIT 20;
```

Counter ranges, GC per generation (`--log_gc`; GC spans count as their own
self time, not the trigger's), and self time per process:

```sql
SELECT ct.name, COUNT(*) AS samples, MIN(c.value) AS min_value, MAX(c.value) AS max_value
FROM counter c
JOIN counter_track ct ON ct.id = c.track_id
GROUP BY ct.name
ORDER BY ct.name;
```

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
