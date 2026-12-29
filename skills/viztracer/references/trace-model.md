# VizTracer traces in Perfetto SQL

Verified on VizTracer master `f971ea8` with the bundled Perfetto trace
processor v59.1. Examples call `vizquery query`, the passthrough to the trace
processor.

Record `.json` or `.json.gz` only (see [recording.md](recording.md)).
`.cvf` (`--compress`) cannot be queried: run `viztracer --decompress x.cvf -o x.json`
first.

## Tables and units

| VizTracer event | SQL representation |
| --- | --- |
| Function call | `slice` row, `category = 'FEE'`, `ts` and `dur` in **nanoseconds** |
| Instant (`log_instant`, non-numeric `log_var`) | `instant` table plus a zero-duration `slice` with `category = 'INSTANT'` |
| Counter (`VizCounter`, numeric `log_var`) | `counter` rows joined to `counter_track(name)`, one track per key |
| Garbage collection (`--log_gc`) | `slice` row named `garbage collection`, `category = 'GC'`, inside the call that triggered it, with `args.generation`, `args.collected` and `args.uncollectable` |
| Thread and process metadata | `thread` and `process` tables |
| Trace metadata | `metadata` table, `json_metadata.viztracer_*` names (below) |
| VizObject snapshots (`N`/`O`/`D` events) | **not in SQL**; they exist only in the raw JSON |
| Open call | `slice` row with `dur = -1`: still running when the trace stopped, not a negative duration |

Join slices to threads and processes through `utid`/`upid`:

```sql
SELECT s.name, s.ts, s.dur, th.utid, th.name AS thread_name, p.upid, p.name AS process_name
FROM slice s
JOIN thread_track tt ON tt.id = s.track_id
JOIN thread th ON th.utid = tt.utid
LEFT JOIN process p ON p.upid = th.upid
LIMIT 20;
```

Instant scopes: `g` lands on track type `legacy_chrome_global_instants`,
`p` on `chrome_process_instant` (dimension arg `upid`), `t` on the thread's
own `thread_execution` track. Filter by `track.type` when you join.

Exception events (`--log_exception`) are process-scoped and print events
(`--log_print`) are global, so neither names a thread or a call stack.
Explicit thread-scoped instants have a `parent_id` and recorded ancestors;
with `--log_async`, task slices sit on their own tracks while instants stay on
the OS thread. `log_var` records numbers as counters (track `<name> value`) and
other values as thread-scoped instants with `args.object`. `--log_func_exec`
stores assignment steps on the function slice as `args.exec_steps[0]`, ...;
`--log_audit` records audit events as instants. More in
[timeline.md](timeline.md).

`slice.ts` is a tracer-clock timestamp, not the Unix epoch, and not
necessarily zero at the start. For an unshifted trace, adding
`json_metadata.viztracer_base_time_ns` (below) gives an approximate
wall-clock time in nanoseconds. `--align_combine` shifts each input trace to
its sync marker, or to its first event, so cross-trace wall-clock order does
not survive it.

## Names

Python functions are named `qualname (file:first_line)`:

```
outer.<locals>.inner (/app/probe.py:28)
Example.method (/app/probe.py:35)
<module> (/app/probe.py:1)
generated (<string>:1)
```

C functions have no ` (file:line)` suffix: `builtins.len`, `str.rstrip`,
`time.sleep`. This is a heuristic, not a type tag: names are stored
verbatim, so a dynamically generated C name could contain anything. Split the
Python form with:

```sql
SELECT name,
  regexp_extract(name, '^([^ ]+) \(.*:[0-9]+\)$') AS func,
  regexp_extract(name, '^[^ ]+ \((.*):[0-9]+\)$') AS file,
  regexp_extract(name, '^[^ ]+ \(.*:([0-9]+)\)$') AS line
FROM slice WHERE category = 'FEE'
GROUP BY name
LIMIT 20;
```

A regex miss means "unknown", never "proof of a C call". `<listcomp>` slices
exist only on Python 3.11 and earlier; 3.12+ inlines comprehensions (PEP 709).

## Arguments and return values

With `--log_func_args` and `--log_func_retval` the values are repr strings
under flat keys, with a literal `args.` prefix:

```sql
SELECT name,
  EXTRACT_ARG(arg_set_id, 'args.func_args.n') AS n,
  EXTRACT_ARG(arg_set_id, 'args.return_value') AS retval
FROM slice WHERE name GLOB 'fib (*'
LIMIT 20;
```

Instant and custom-event arguments use the same pattern,
`EXTRACT_ARG(arg_set_id, 'args.<key>')`, but keep their JSON type: a number
logged with `log_instant` comes back as a number. Only function arguments and
return values are repr strings.

## Trace metadata, overflow and completeness

```sql
SELECT name, str_value, int_value FROM metadata
WHERE name GLOB 'json_metadata.viztracer_*' AND name NOT GLOB '*file_info';
```

- `json_metadata.viztracer_version` (str)
- `json_metadata.viztracer_overflow` (int 0 or 1). **1** means the circular
  buffer (`--tracer_entries`, default 1,000,000) filled up and dropped the
  oldest events. The enclosing slices of the newest events are truncated, and
  the import shows **no error**. Check this before trusting any total.
- `json_metadata.viztracer_base_time_ns` (int)
- `json_metadata.viztracer_file_info` (str): the source text of every traced
  file, often hundreds of KB. Never select it wholesale; the overview script
  excludes it. To read it, see [below](#source-of-the-traced-files).

### Source of the traced files

The trace keeps each traced file as it was when recorded, under
`$.files."<path>"` as `[source, line_count]`, so its code can be read on a
machine that doesn't have it. List the files:

```sql
SELECT f.key AS file, json_extract(f.value, '$[1]') AS lines
FROM metadata m, json_each(m.str_value, '$.files') f
WHERE m.name = 'json_metadata.viztracer_file_info'
ORDER BY f.key
LIMIT 50;
```

Then print one file, with the path exactly as listed, and read only the lines
a query named:

```sh
vizquery query --format csv --no-agent trace.json \
  "SELECT json_extract(str_value, '$.files.\"/path/to/app.py\"[0]') FROM metadata
   WHERE name = 'json_metadata.viztracer_file_info'" \
  | python3 -c 'import csv, sys; print(list(csv.reader(sys.stdin))[1][0])' \
  > "$WORK/app.py"
sed -n '40,75p' "$WORK/app.py"
```

Completeness has three separate sources of loss: buffer overflow (above),
`--min_duration` (short calls are dropped, their parents keep their time), and
filters such as `--include_files`/`--exclude_files`. No stats error proves a
trace is complete.

Import diagnostics:

```sql
SELECT name, idx, severity, source, value FROM stats
WHERE value > 0 AND severity != 'info';
```

Partially overlapping complete events (for example two `log_event` blocks
that start and stop out of order) cannot nest on one thread. Perfetto moves
them to a `thread_overlapping_slice` track and reports
`slice_spill_overlapping_complete_event` (severity `error`). Nesting and self
time on those tracks are ambiguous; say so in the report.

## Counters, instants, async tasks

- `VizCounter(tracer, 'm')` with keys `a`, `b` gives counter tracks `m a` and `m b`.
- `--log_gc` gives one `garbage collection` slice (`category = 'GC'`) per
  collection, on the thread that ran it, nested in the call that triggered it.
  Its time is part of that call's inclusive time, not its self time.
- `--log_var v` gives instants named `Variable Assign - v = <value>` (the value is in the name).
- `--log_number v` gives a counter track currently named
  `Variable Assign - v Variable Assign - v` (a doubled name; known oddity, read it as-is).
- `--log_async`: each asyncio task gets its own thread track, named after the
  task (`blocker`) or `Task-N`. Its `tid` is a fake id (`id(task) & 0xffffff`),
  not an OS tid. A task that awaits shows up as several slice segments on its track.

## Multiprocessing

Fork, spawn, forkserver and `subprocess` children are recorded and combined
into one report, each as its own process (`upid`). Each child's slices are on
its own thread (a tid that is not the parent's; on Linux the tid equals the child's
`pid`, on macOS it does not), and the parent's thread names
are not inherited. Spawn, forkserver and `subprocess` children are named
`python -c`; that is the interpreter's bootstrap command, not a meaningful name.

Join through `upid` for processes. Join through `utid` for threads.

```sql
-- slices per process
SELECT p.upid, p.pid, p.name, COUNT(*) AS slices
FROM slice s JOIN thread_track tt ON tt.id = s.track_id
JOIN thread th ON th.utid = tt.utid JOIN process p ON p.upid = th.upid
GROUP BY p.upid;
```

## Self time and sessions

Self time, inclusive time, and call counts are in
[sql-cookbook.md](sql-cookbook.md) and `scripts/`. They are wall time, not CPU
time. Tracing adds overhead to every hooked call, recorded or not, so very
frequent small functions look more expensive than they are; check the
uninstrumented timing and [overhead.md](overhead.md#measuring-overhead).

Scale: about 1M calls record in under 1 s into a ~180 MB JSON. The trace
processor loads that in ~0.7 s (peak RSS ~425 MB) and aggregates in ~0.2 s.
Use a warm session for repeated queries ([querying.md](querying.md)).
