# VizTracer traces in Perfetto SQL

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

Exception events (`--log_exception`) are process-scoped and prints global:
neither names a thread or a stack ([timeline.md](timeline.md)). Thread-scoped
instants have a `parent_id`. `log_var` records numbers as counters (track
`<name> value`), other values as thread instants with `args.object`.
`--log_func_exec` steps are `args.exec_steps[0]`, ... on the call's slice.

`slice.ts` is a tracer clock, not the epoch and not zero at the start; plus
`json_metadata.viztracer_base_time_ns` it approximates wall-clock ns (not
after `--align_combine`).

## Names

Python functions are named `qualname (file:first_line)`: `outer.<locals>.inner (/app/probe.py:28)`, `<module> (/app/probe.py:1)`,
`generated (<string>:1)`.

C functions have no ` (file:line)` suffix: `builtins.len`, `str.rstrip`,
`time.sleep` (a heuristic: names are stored verbatim). Split the Python form:

```sql
SELECT name,
  regexp_extract(name, '^([^ ]+) \(.*:[0-9]+\)$') AS func,
  regexp_extract(name, '^[^ ]+ \((.*):[0-9]+\)$') AS file,
  regexp_extract(name, '^[^ ]+ \(.*:([0-9]+)\)$') AS line
FROM slice WHERE category = 'FEE'
GROUP BY name
LIMIT 20;
```

A regex miss means unknown, not a C call. `<listcomp>` slices exist only on
3.11 and earlier (3.12+ inlines comprehensions).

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

Instant and custom-event arguments, `EXTRACT_ARG(arg_set_id, 'args.<key>')`,
keep their JSON type; only function arguments and returns are reprs.

## Trace metadata, overflow and completeness

[overview.sql](../scripts/overview.sql) prints these metadata rows and the
import errors in `stats`:

- `json_metadata.viztracer_version` (str)
- `json_metadata.viztracer_overflow` (int 0 or 1). **1** means the circular
  buffer (`--tracer_entries`, default 1,000,000) filled up and dropped the
  oldest events: the enclosing slices of the newest events are truncated, and
  the import shows **no error**.
- `json_metadata.viztracer_base_time_ns` (int)
- `json_metadata.viztracer_file_info` (str): the source text of every traced
  file, often hundreds of KB: never select it wholesale ([read it](#source-of-the-traced-files)).

### Source of the traced files

Each traced file as recorded: list or print them with
`python3 $SKILL/scripts/source.py trace.json [path-or-suffix [first-last]]`.

Overflow, `--min_duration` and file filters each lose calls with no stats
error. Partially overlapping events (two `log_event` blocks closed out of
order) can't nest: Perfetto moves them to a `thread_overlapping_slice` track
and reports `slice_spill_overlapping_complete_event`; their nesting and self
time are ambiguous, so say so.

## Counters, instants, async tasks

- `VizCounter(tracer, 'm')` with keys `a`, `b` gives counter tracks `m a` and `m b`.
- A `--log_gc` span is in its triggering call's inclusive time, not its self time.
- `--log_var v` gives instants named `Variable Assign - v = <value>` (the value is in the name).
- `--log_number v` gives a counter track currently named
  `Variable Assign - v Variable Assign - v` (doubled; read it as-is).
- `--log_async`: each asyncio task gets its own thread track, named after the
  task or `Task-N`, with a fake `tid` (`id(task) & 0xffffff`); a task that
  awaits shows up as several slice segments.

## Multiprocessing

Fork, spawn, forkserver and `subprocess` children are combined into one
report, each its own process (`upid`) and threads (on Linux the main thread's
tid is the child's pid), without the parent's thread names. Spawn and
forkserver children are named `python -c` (the bootstrap command), a script
subprocess after its script.

```sql
-- slices per process
SELECT p.upid, p.pid, p.name, COUNT(*) AS slices
FROM slice s JOIN thread_track tt ON tt.id = s.track_id
JOIN thread th ON th.utid = tt.utid JOIN process p ON p.upid = th.upid
GROUP BY p.upid;
```
