<!--
Adapted from google/perfetto, ai/skills/perfetto/infra-references/querying.md
and ai/skills/perfetto/environment-references/cli.md, at commit
c08bce1177386ac10290c1715df522d2528f3000. Licensed under Apache-2.0.
Modified for VizTracer's vizquery (query CLI, warm sessions, trace shapes).
See ../NOTICE.md for the full list of changes.
-->

# Querying VizTracer traces

`vizquery` runs the Perfetto trace processor, a SQL engine over the trace. It
is a passthrough: `vizquery query|server|interactive|export` behave exactly
like the trace processor, and `vizquery perfetto <command>` runs any other
Perfetto command.

## Setup check

```sh
vizquery --version              # viztracer and Perfetto versions, offline
vizquery perfetto --version     # runs the real binary
```

The first call that needs the binary downloads a prebuilt trace processor to
the Perfetto cache (`~/.local/share/perfetto/prebuilts`). That needs network
access and `curl`. Linux x86_64 needs glibc 2.34 or newer. musl and Windows
ARM are unsupported. If the download fails, say so and stop; do not work
around it.

If `vizquery` is missing, install a version that ships it:
`pip install -U "viztracer>=2.0.0"`, or run it without installing:
`uvx --from "viztracer>=2.0.0" vizquery ...`.

## Output modes

| Flag | Output |
| --- | --- |
| `--format csv --no-agent` | CSV on stdout, no row cap. Use this for scripts and for anything you parse. |
| `--format markdown` | Markdown tables. |
| default, with `CLAUDECODE` or `AI_AGENT` set and stdout not a TTY | Agent mode: markdown tables capped at 1000 rows / 10 KB, 500 characters per cell, with a truncation footer. Errors come back as JSON. |
| `--max-rows N`, `--max-bytes N` | Change the caps (`0` removes them). |

Progress lines (`Trace loaded`, `Query executed`) go to **stderr**; results go
to **stdout**. Read stdout only when you parse results. A failing statement
exits non-zero and prints the error.

Agent mode caps results. Add `LIMIT` and aggregate instead of dumping rows.
Use `--max-rows 0 --max-bytes 0` only when you need every row.

## One-off queries

```sh
vizquery query --format csv --no-agent trace.json "SELECT COUNT(*) FROM slice"
vizquery query --format csv --no-agent -f query.sql trace.json
vizquery query --format csv --no-agent -f - trace.json <<'SQL'
SELECT name, COUNT(*) AS calls FROM slice GROUP BY name ORDER BY calls DESC LIMIT 10;
SQL
```

Prefer `-f` (a file, or `-` for stdin) for anything longer than one line. A SQL
text that starts with a `--` comment is read as an option when it is passed as
an argument, which fails with `unrecognized option`. The SQL blocks in the
references work through `-f -`.

A file or string can hold several `;`-separated statements. CSV output prints
each result set, separated by a blank line.

Every call without a session re-parses the trace. A 1M-call trace takes about
0.7 s to load and about 425 MB of memory each time, so use a warm session for
more than one query.

## Warm session (repeated queries)

```sh
vizquery server unix --name vt-<short-id> --daemonize trace.json
vizquery query --remote vt-<short-id> --format csv --no-agent -f query.sql
vizquery query --remote vt-<short-id> --format csv --no-agent "SELECT COUNT(*) FROM slice"
vizquery server kill vt-<short-id>        # always, when you are done
```

- Use a unique name per trace. `server unix --name` fails if a session with
  that name still runs, and queries then reach the **old** trace. Run
  `vizquery server kill <name> 2>/dev/null` first if you reuse a name.
- Session state persists: a `CREATE PERFETTO TABLE` or `INCLUDE PERFETTO
  MODULE` done once is available to later calls.
- Load-time flags (`--full-sort`, `--add-sql-package`) go on `server unix`,
  not on `query --remote`.
- Two traces at once: start two sessions with two names and pass the matching
  name to each query. Start them in the background with `&` and `wait`.
- Idle sessions are reaped after 30 minutes. Kill yours anyway.

Use `vizquery perfetto ...` for any other trace processor command, for example
`vizquery perfetto server --help`.

## Discover the schema, don't guess

```sql
-- Exact columns of any table or view (no rows scanned):
SELECT * FROM slice LIMIT 0;

-- Search the standard library by keyword:
SELECT qualified_name, object_type, short_description
FROM __intrinsic_stdlib_objects
WHERE exposed = 1 AND regexp('slice|thread', summary, 'i')
LIMIT 20;
```

`__intrinsic_stdlib_objects` is an implementation detail: fine to use
interactively, do not put it in committed scripts.

Raw tables that matter for VizTracer traces: `slice` (every call, instant and
open call), `thread` and `process`, `thread_track` and `track`, `args`,
`instant`, `counter` and `counter_track`, `metadata` and `stats`. The
standard library module `slices.with_context` adds thread and process names
to each slice (`INCLUDE PERFETTO MODULE slices.with_context;` then
`thread_slice`). Prefer raw tables with explicit joins; they behave the same
across trace processor versions.

Field meanings, names, and the `json_metadata.viztracer_*` keys are in
[trace-model.md](trace-model.md).

## Rules of thumb

- Join on `utid` and `upid`, not `tid` and `pid`. Async tasks have fake tids
  (see the trace model).
- `dur = -1` means the call was still open when the trace ended. `dur = 0` can be an
  instant or a very fast call; use `category` (`'FEE'` for calls, `'INSTANT'`
  for instants) to tell them apart. Exclude `dur < 0` from totals, or say how many rows you excluded.
- Match names with `=` or `GLOB 'foo (*'`. Avoid `LIKE`: it is slow, and `_`
  is a wildcard.
- Aggregate (`COUNT`, `SUM`, `GROUP BY`, `LIMIT`) rather than dumping raw rows.
- Read arguments with `EXTRACT_ARG(arg_set_id, 'args.<key>')`. Logged function
  arguments and return values are repr strings; other arguments keep their
  JSON type (see the trace model).
- Make scripts re-runnable: `CREATE OR REPLACE PERFETTO TABLE|VIEW|FUNCTION`.
  Materialize expensive intermediates with `CREATE PERFETTO TABLE`.
- Slow query: `EXPLAIN QUERY PLAN`. `slice` is indexed on `ts` and `track_id`;
  filters on other columns scan.
- Per-row `CREATE PERFETTO FUNCTION` calls are expensive. Prefer plain SQL,
  CTEs and correlated subqueries such as
  `NOT EXISTS (SELECT 1 FROM ancestor_slice(s.id) a WHERE a.name = s.name AND a.dur >= 0)`.

## Working loop

1. State the question. Check trace health first: run
   [`scripts/overview.sql`](../scripts/overview.sql).
2. Check the schema (`LIMIT 0`) of each table you will use.
3. Draft the query, run it, read the error hint, fix, run again. Do not
   weaken the question to make a query pass.
4. Keep the validated SQL with its result. Distinguish what the trace shows
   from what you infer.

Scripts for the common questions are in `scripts/`; more patterns are in
[sql-cookbook.md](sql-cookbook.md).
