# Timeline questions in Perfetto SQL

These queries run as written with `vizquery query --format csv --no-agent -f - trace.json`;
pipe a block into stdin. Replace example names with the exact names found in
the trace. `ts` and `dur` are nanoseconds, `id` identifies a slice within one
trace, and `upid`/`utid` distinguish reused OS IDs. See
[trace-model.md](trace-model.md) for event types and arguments. Start with
[overview.sql](../scripts/overview.sql); incomplete buffers, open slices,
filters, minimum duration, or import errors can invalidate conclusions.
Use bounded queries, not raw trace dumps.

## Did it happen? When?

```sql
SELECT COUNT(*) AS observed_calls, MIN(ts) AS first_ts, MAX(ts) AS last_ts
FROM slice WHERE category = 'FEE' AND name GLOB 'target (*';
```

`COUNT(*)` is zero on no matches, while first/last are NULL. Zero means no
*recorded matching* call, not proof it was never called: check spelling,
recording window, subprocess/thread coverage, sparse mode, filters, minimum
duration and overflow. A call can begin before the capture and remain open.

To inspect individual calls and compare values, enable argument and return
logging before recording; they are repr strings, potentially sensitive and
expensive. A missing return value can mean an exception, missing logging or
an open call, not necessarily a Python `None` return.

```sql
SELECT s.id, s.ts, s.dur, s.name, p.name AS caller,
       EXTRACT_ARG(s.arg_set_id, 'args.func_args.value') AS value,
       EXTRACT_ARG(s.arg_set_id, 'args.return_value') AS result
FROM slice s LEFT JOIN slice p ON p.id = s.parent_id
WHERE s.category = 'FEE' AND s.name GLOB 'target (*'
ORDER BY s.ts, s.id LIMIT 50;
```

## Which path led there?

A `parent_id` is the nearest recorded parent, which can differ from the actual
caller if frames were omitted. This prints each observed target call followed
by its recorded ancestors in outer-to-inner order. The target itself is not an
ancestor. `descendant_slice(id)` is the inverse and includes descendants at all
depths, not just immediate children.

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

Thread-scoped instants can be nested under a recorded call. This lists each
instant and its recorded enclosing stack, outermost first. Use
[timeline_instants.sql](../scripts/timeline_instants.sql) to discover scopes.

```sql
SELECT e.id AS event_id, e.ts, e.name AS event, a.depth, a.name AS enclosing
FROM slice e JOIN ancestor_slice(e.id) a
WHERE e.category = 'INSTANT' AND e.name = 'swallowed'
ORDER BY e.ts, a.depth LIMIT 100;
```

Do **not** blindly join a process-scoped exception or global print to a thread
by timestamp: several threads can be executing enclosing calls. In the tested
version exception events are process-scoped and print events global, so their
thread and stack are not uniquely available from the instant. Narrow to a
known process if present, compare candidate calls by interval and independent
markers, and label the result ambiguous. Under async logging, instant events
may stay on the OS thread while function slices move to task tracks; do not
assume their parent is the logical task.

For process/global instants, this instead lists **candidate** enclosing calls.
The exception's process is constrained by its track dimension; a global print
has no process constraint. Even the deepest candidate is not necessarily the
emitting thread. Limit the event pattern and time window for large traces.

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

This uses the first `acquired` thread instant as an example T. It returns the
innermost recorded completed function on each track containing T; replace the
anchor name or supply a trace-relative timestamp. A missing track has no
recorded call at T, not necessarily an idle thread. An open call (`dur = -1`)
is excluded. A thread may be blocked or descheduled within its slice.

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

Compare intervals on different tracks in the same process. The query reports
one row per intersecting pair and intersection length, not CPU time. Nested
calls multiply rows; use a specific call/marker pair and do not sum the
results without deduplicating intervals. Empty means no observed overlap for
these names, not proof of global serialization.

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

Slices describe elapsed wall time, not which thread held the GIL or ran on a
CPU. A long wait call or overlapping elapsed intervals alone does not establish
lock ownership, concurrent CPU execution, a race, or a deadlock. Instrument
lock ownership and handoffs with thread-scoped instants; compare them with the
wait slice. A contended `with lock:` fires no call event, so its wait shows
only as the caller's own time; an explicit `lock.acquire()` appears as a C
slice. So a slow call that is all its own time, with no slow child, is
usually waiting where the trace shows no call: a `with lock:`, the GIL held by
another thread's C call, or garbage collection (record with `--log_gc`). Different Python versions and C implementations can
show different names; inspect names rather than relying on a fixed list. Run
[timeline_waits.sql](../scripts/timeline_waits.sql) for candidate calls and
[timeline_gaps.sql](../scripts/timeline_gaps.sql) for unrecorded gaps. Waiting
inside `Queue.get`, `Thread.join` or `Popen.wait` can contain nested C calls;
do not add their inclusive durations together. Socket/select and native waits
may appear only as a C call or not at all; kernel causes need OS-level tools.

## Across processes and asyncio

For an automatically combined multiprocess capture, sort handoff markers by
`ts` and include process identity. This example's marker names are from a
parent/child pipeline; establish causality with the actual send/receive or
other synchronization, not timestamp order alone.

```sql
SELECT s.ts, s.name, p.upid, p.pid, th.utid, th.name AS thread_name
FROM slice s JOIN thread_track tt ON tt.id = s.track_id
JOIN thread th ON th.utid = tt.utid JOIN process p ON p.upid = th.upid
WHERE s.category = 'INSTANT' AND s.name IN
  ('parent sending', 'child received', 'child sending', 'parent received')
ORDER BY s.ts, s.id LIMIT 50;
```

In the tested same-host spawn capture, send/receive ordering agrees across
processes. For separately captured reports, check clock/base-time metadata and
how they were combined. `--align_combine` shifts each trace to its explicit
sync marker, or to its first event if no marker was set. Start alignment does
not preserve real inter-run start offsets; independently chosen sync markers
only establish order if they actually represent the same synchronized event.
Different hosts' clocks need independent synchronization and uncertainty.

For asyncio, enable task logging and inspect task tracks for the synchronous
call alongside other tasks' segments. For example a `time.sleep` in task
`blocker` overlapping the interval between another task's start and resume
supports loop blocking, but scheduled timers and missing events must be
considered. Task tracks use synthetic tids and may be split at awaits; they
are not independent OS threads. Confirm with instrumentation and a repeat run.
