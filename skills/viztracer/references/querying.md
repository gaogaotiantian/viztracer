<!--
Adapted from google/perfetto, ai/skills/perfetto/infra-references/querying.md
and ai/skills/perfetto/environment-references/cli.md, at commit
c08bce1177386ac10290c1715df522d2528f3000. Licensed under Apache-2.0.
Modified for VizTracer's vizquery (query CLI, warm sessions, trace shapes).
See ../NOTICE.md for the full list of changes.
-->

# Querying VizTracer traces

`vizquery` is a passthrough to the Perfetto trace processor:
`query|server|interactive|export` behave exactly like it, and
`vizquery perfetto <command>` runs any other Perfetto command.
`vizquery --version` works offline; the first call that needs the binary
downloads it to `~/.local/share/perfetto/prebuilts` (network and `curl`;
Linux x86_64 needs glibc 2.34+; musl and Windows ARM are unsupported). If the
download fails, say so and stop.

## Output

`--format csv --no-agent` prints CSV on stdout with no row cap: use it for
anything you parse. Without it, when `CLAUDECODE` or `AI_AGENT` is set and
stdout is not a TTY, agent mode caps results at 1000 rows / 10 KB and 500
characters per cell (`--max-rows N`, `--max-bytes N`; `0` removes a cap) and
returns errors as JSON. Progress lines go to stderr. A failing statement
exits non-zero. Aggregate and `LIMIT` instead of dumping rows.

## One-off queries

```sh
vizquery query --format csv --no-agent trace.json "SELECT COUNT(*) FROM slice"
vizquery query --format csv --no-agent -f - trace.json <<'SQL'
SELECT name, COUNT(*) AS calls FROM slice GROUP BY name ORDER BY calls DESC LIMIT 10;
SQL
```

Use `-f` (a file, or `-` for stdin) for more than one line: SQL passed as an
argument that starts with a `--` comment is read as an option. Several
`;`-separated statements print one result set each, blank-line separated.
Each call re-parses the trace (a 1M-call trace: about 0.7 s and 425 MB).

## Warm session (repeated queries)

```sh
vizquery server unix --name vt-<short-id> --daemonize trace.json
vizquery query --remote vt-<short-id> --format csv --no-agent -f query.sql
vizquery server kill vt-<short-id>        # always, when you are done
```

- Use a unique name per trace: if a session with that name still runs, the
  new one fails and queries reach the **old** trace (`vizquery server kill
  <name> 2>/dev/null` first when reusing a name).
- State persists: a `CREATE PERFETTO TABLE` or `INCLUDE PERFETTO MODULE` is
  available to later calls. Load-time flags (`--full-sort`,
  `--add-sql-package`) go on `server unix`.
- Two traces: two names, started in the background with `&` and `wait`.
  Idle sessions are reaped after 30 minutes.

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

(`__intrinsic_stdlib_objects` is internal: fine interactively, not in saved
scripts.) Tables that matter: `slice` (calls, instants, open calls), `thread`,
`process`, `thread_track`, `track`, `args`, `instant`, `counter`,
`counter_track`, `metadata`, `stats`. `INCLUDE PERFETTO MODULE
slices.with_context;` adds `thread_slice` with thread and process names, but
raw tables with explicit joins behave the same across versions. Field
meanings are in [trace-model.md](trace-model.md).

## Rules of thumb

- Join on `utid` and `upid`, not `tid` and `pid` (async tasks have fake tids).
- `dur = -1` is a call still open at the end; `dur = 0` can be an instant or
  a fast call (`category` `'FEE'` vs `'INSTANT'`). Exclude `dur < 0` from
  totals, or say how many rows you excluded.
- Match names with `=` or `GLOB 'foo (*'`, not `LIKE` (slow; `_` is a
  wildcard).
- `CREATE OR REPLACE PERFETTO TABLE|VIEW|FUNCTION` keeps scripts re-runnable.
  `slice` is indexed on `ts` and `track_id` only (`EXPLAIN QUERY PLAN`).
  Per-row `CREATE PERFETTO FUNCTION` calls are slow; prefer CTEs and
  correlated subqueries such as
  `NOT EXISTS (SELECT 1 FROM ancestor_slice(s.id) a WHERE a.name = s.name AND a.dur >= 0)`.
