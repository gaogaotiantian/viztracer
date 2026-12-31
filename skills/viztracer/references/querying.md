<!--
Adapted from google/perfetto, ai/skills/perfetto/infra-references/querying.md
and ai/skills/perfetto/environment-references/cli.md, at commit
c08bce1177386ac10290c1715df522d2528f3000. Licensed under Apache-2.0.
Modified for VizTracer's vizquery (query CLI, warm sessions, trace shapes).
See ../NOTICE.md for the full list of changes.
-->

# Querying VizTracer traces

`vizquery` is a passthrough to the Perfetto trace processor
(`query|server|interactive|export`; `vizquery perfetto <command>` for the
rest). The first call downloads the binary to `~/.local/share/perfetto/prebuilts`
(network and `curl`; Linux x86_64 needs glibc 2.34+; no musl or Windows ARM).
If the download fails, say so and stop.

## Output and sessions

`--format csv --no-agent` prints uncapped CSV: use it for anything you parse.
Otherwise, with `CLAUDECODE` or `AI_AGENT` set and no TTY, agent mode caps
results at 1000 rows / 10 KB / 500 characters per cell (`--max-rows N`,
`--max-bytes N`; `0` removes a cap). Use `-f FILE` or `-f -` (stdin) for
more than one line: SQL passed as an argument that starts with a `--` comment
is read as an option. Several `;`-separated statements print one result set
each. Each call re-parses the trace (1M calls: about 0.7 s and 425 MB).

```sh
vizquery server unix --name vt-<short-id> --daemonize trace.json
vizquery query --remote vt-<short-id> --format csv --no-agent -f query.sql
vizquery server kill vt-<short-id>        # always, when you are done
```

Use a unique name per trace: if that name still runs, queries reach the
**old** trace. State persists (`CREATE PERFETTO TABLE`, `INCLUDE PERFETTO
MODULE`); load-time flags (`--full-sort`, `--add-sql-package`) go on
`server unix`. Idle sessions are reaped after 30 minutes.

## Tables

| VizTracer event | SQL |
| --- | --- |
| Function call | `slice`, `category = 'FEE'`, `ts`/`dur` in ns; `dur = -1` still open at the end |
| Instant (`log_instant`, non-numeric `log_var`) | `instant` plus a zero-duration `slice`, `category = 'INSTANT'` |
| Counter (`VizCounter`, numeric `log_var`) | `counter` joined to `counter_track(name)`, one track per key |
| Garbage collection (`--log_gc`) | `slice` `garbage collection`, `category = 'GC'`, inside the triggering call (in its inclusive, not self, time), `args.generation`, `args.collected`, `args.uncollectable` |
| VizObject snapshots | not in SQL (raw JSON only) |
| Metadata | `metadata`, `json_metadata.viztracer_*` (below) |

```sql
-- Exact columns of any table (no rows scanned):
SELECT * FROM slice LIMIT 0;

-- Each slice with its thread and process: join on utid/upid, not tid/pid.
SELECT s.name, s.ts, s.dur, th.utid, th.name AS thread_name, p.upid, p.name AS process_name
FROM slice s
JOIN thread_track tt ON tt.id = s.track_id
JOIN thread th ON th.utid = tt.utid
LEFT JOIN process p ON p.upid = th.upid
LIMIT 20;
```

- Instant scopes: `g` is on track type `legacy_chrome_global_instants`, `p` on
  `chrome_process_instant` (dimension arg `upid`), `t` on the thread's track.
  Exceptions (`--log_exception`) are process-scoped and prints global: neither
  names a thread or a stack. Thread instants have a `parent_id`.
- `log_var` numbers are counter track `<name> value`, other values thread
  instants with `args.object`. `--log_var v` instants are named
  `Variable Assign - v = <value>`; `--log_number v` gives a track named
  `Variable Assign - v Variable Assign - v` (doubled; read it as-is).
  `VizCounter(tracer, 'm')` with keys `a`, `b` gives tracks `m a` and `m b`.
  `--log_func_exec` steps are `args.exec_steps[0]`, ... on the call.
- Function arguments and returns are repr strings
  (`EXTRACT_ARG(arg_set_id, 'args.func_args.n')`, `'args.return_value'`);
  instant arguments (`'args.<key>'`) keep their JSON type.
- `--log_async`: each task gets a thread track named after it or `Task-N`,
  with a fake `tid` (`id(task) & 0xffffff`), split into segments at awaits.
- Children (fork, spawn, forkserver, `subprocess`) are their own process
  (`upid`) and threads (on Linux the main thread's tid is the pid), without
  the parent's thread names. Spawn and forkserver children are named
  `python -c`; a script subprocess after its script.
- `slice.ts` is a tracer clock; plus `json_metadata.viztracer_base_time_ns`
  it approximates wall-clock ns (not after `--align_combine`).

## Names

`qualname (file:first_line)`: `outer.<locals>.inner (/app/probe.py:28)`,
`<module> (/app/probe.py:1)`, `generated (<string>:1)`. C functions have no
suffix (`builtins.len`, `time.sleep`); that is a heuristic, a regex miss means
unknown. `<listcomp>` slices exist only on 3.11 and earlier.

```sql
SELECT name,
  regexp_extract(name, '^([^ ]+) \(.*:[0-9]+\)$') AS func,
  regexp_extract(name, '^[^ ]+ \((.*):[0-9]+\)$') AS file,
  regexp_extract(name, '^[^ ]+ \(.*:([0-9]+)\)$') AS line
FROM slice WHERE category = 'FEE'
GROUP BY name
LIMIT 20;
```

## Metadata and completeness

[overview.sql](../scripts/overview.sql) prints `viztracer_version`,
`viztracer_overflow` (1: the buffer dropped the oldest events, the newest
events' enclosing slices are truncated, and the import shows **no error**),
`viztracer_base_time_ns`, and the import errors in `stats`. Never select
`viztracer_file_info` (every traced file's source, often hundreds of KB):
`scripts/source.py` reads it. Overflow, `--min_duration` and file filters
each lose calls without a stats error. Partially overlapping `log_event`
blocks can't nest: Perfetto moves them to a `thread_overlapping_slice` track
(`slice_spill_overlapping_complete_event`), and their nesting and self time
are ambiguous.

## Rules of thumb

- Match names with `=` or `GLOB 'foo (*'`, not `LIKE` (slow; `_` is a
  wildcard). Exclude `dur < 0` from totals, or say how many rows you excluded.
- `slice` is indexed on `ts` and `track_id` only (`EXPLAIN QUERY PLAN`).
  Prefer CTEs and correlated subqueries such as
  `NOT EXISTS (SELECT 1 FROM ancestor_slice(s.id) a WHERE a.name = s.name AND a.dur >= 0)`
  over per-row `CREATE PERFETTO FUNCTION` calls.
