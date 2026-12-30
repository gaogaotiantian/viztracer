---
name: viztracer
description: "How to use VizTracer: record a Python run (its function calls on every thread, process and asyncio task, on one clock) into a trace file, then query it with SQL (vizquery, Perfetto). Trace a whole program, or only the region around a theory to confirm it cheaply. The trace is a portable file: record on another machine, in CI or at the user's site and analyze it here, or keep before/after traces to show a run or prove a fix. Read this before running viztracer or vizquery. Use it when a Python performance or behavior question can't be settled quickly and confidently from the code or one quick check: an unclear cause, which path led to a call, error or wrong result, what threads, processes or asyncio tasks were doing and who waited on whom, hangs, an issue that only reproduces elsewhere, or a run that must be shown to someone. Not for native-only profiling or memory leaks."
license: Apache-2.0
compatibility: "Python 3.11+, viztracer >= 2.0.0 (with vizquery). The first query downloads the Perfetto trace processor (network, curl; Linux x86_64 needs glibc 2.34+)."
metadata:
  perfetto-skill-commit: "c08bce1177386ac10290c1715df522d2528f3000"
---

# VizTracer

<!-- The Reporting section is adapted from the Perfetto Agent Skill (Apache-2.0),
google/perfetto at c08bce1177386ac10290c1715df522d2528f3000. See NOTICE.md. -->

If the code or one quick check (a timer, a print, a test) answers with
confidence, do that and stop. [Workflows](workflows.md): confirm a
theory, debug, profile, record elsewhere and analyze here, compare a fix.

No `vizquery`: `pip install -U "viztracer>=2.0.0"` or `uvx --from
"viztracer>=2.0.0" vizquery ...`. If the trace processor won't download, say
so; don't guess numbers.

## Record

**A stage, call or theory: trace only that region**, from a scratch driver
that runs the setup untraced (`PYTHONPATH=. python driver.py`):

```python
from viztracer import VizTracer
import mypkg

state = mypkg.setup(...)  # untraced
with VizTracer(output_file="trace.json", log_func_args=True):
    mypkg.suspect(state)
```

Most CLI options are also `VizTracer(...)` keywords (not `--log_exception`,
`--log_var`, ...); `min_duration` is µs; children need `ignore_multiprocess=False`.

**A whole run**: `viztracer [options] -o trace.json -- script.py <args>` or
`-m pkg -- <args>` (no `python`; `.json.gz` works); children are traced.
By question:

| Need | Option |
| --- | --- |
| asyncio tasks as tracks | `--log_async` |
| arguments, return values (reprs) | `--log_func_args`, `--log_func_retval` |
| raised exceptions, even caught | `--log_exception` (Python `raise`, not C) |
| a variable's values, attribute writes | `--log_var REGEX`, `--log_attr REGEX` |
| GC pauses | `--log_gc` |
| a hang | `timeout 60 viztracer ...` (saved on stop, stuck calls closed) |
| over ~1M calls | a region, or `--tracer_entries N` (a full buffer drops the oldest) |
| less noise | `--max_stack_depth N`, `--ignore_c_function`, `--min_duration 1ms` |

All options: [recording.md](references/recording.md); costs: [overhead.md](references/overhead.md).

## Query

```sh
vizquery query --format csv --no-agent -f "$SKILL/scripts/overview.sql" trace.json
vizquery query --format csv --no-agent trace.json "SELECT ..."  # SQL after the trace
```

`$SKILL` is this directory. `overview.sql` first (overflow drops the
earliest calls), then `top_self_time`, `top_total_time`,
`call_counts`, `threads`, `timeline_*`. Several queries: a warm session
([querying.md](references/querying.md)), killed after.

- A call is a `slice`, `category = 'FEE'`, named `qualname (file:line)`
  (`GLOB 'name (*'`); `ts`, `dur` in ns; leave `dur = -1` (open) out of
  totals. `EXTRACT_ARG(arg_set_id, 'args.func_args.<name>')`, `'args.return_value'`.
- Nested and recursive calls overlap: sum outermost calls only. Coroutines and
  generators get a slice per resume (slices ≠ calls).
- Source of traced files: `python3 $SKILL/scripts/source.py trace.json [file [first-last]]`.
- [sql-cookbook.md](references/sql-cookbook.md), [timeline.md](references/timeline.md) (order, concurrency).

## Golden rules

1. **Never read a trace file directly**: query it, aggregate, `LIMIT`.
2. **Untraced timing is the evidence for speed**: hooks inflate tiny, frequent
   calls and change scheduling; slices are wall time.
3. **Absence is conditional**: zero matches can be a filter, an overflow, the
   window or a missing process. Calls through C (`int(...)`, a `partial`, an
   `lru_cache` hit, `map(len, xs)`) leave no slice: count at the callers.
   **Order is not causality.**
4. **Read only the source lines** a query named. **Change code only if asked.**
5. A trace holds source and logged values (`--log_func_args` logs
   `os.environ` whole): share it only where secrets may go.

## Reporting

Trace numbers with their queries, theories apart from facts: command,
options, trace health; for speed the untraced baseline and the
[overhead estimate](references/overhead.md#measuring-overhead); each
hypothesis confirmed, refuted or unknown; supported next steps; what's
unverified; the trace path.
