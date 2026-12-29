---
name: viztracer
description: "How to use VizTracer: record a Python run (every call, on every thread, process and asyncio task, on one clock) into a trace file, then query it with SQL (vizquery, Perfetto). Trace a whole program, or only the region around a theory to confirm it cheaply. The trace is a portable file: record on another machine, in CI or at the user's site and analyze it here, or keep before/after traces to show a run or prove a fix. Read this before running viztracer or vizquery. Use it when a Python performance or behavior question can't be settled quickly and confidently from the code or one quick check: an unclear cause, which path led to a call, error or wrong result, what threads, processes or asyncio tasks were doing and who waited on whom, hangs, an issue that only reproduces elsewhere, or a run that must be shown to someone. Not for native-only profiling or memory leaks."
license: Apache-2.0
compatibility: "Python 3.11+ with viztracer >= 2.0.0, which provides vizquery. The first query downloads the Perfetto trace processor and needs network access and curl. Linux x86_64 needs glibc 2.34 or newer; other platforms are not verified."
metadata:
  perfetto-skill-commit: "c08bce1177386ac10290c1715df522d2528f3000"
---

# VizTracer: record a Python run, analyze the trace anywhere

<!-- The Reporting section is adapted from the Perfetto Agent Skill (Apache-2.0),
google/perfetto at c08bce1177386ac10290c1715df522d2528f3000. See NOTICE.md. -->

`viztracer` records every Python and C call of a run, on every thread and
process, on one clock, into a JSON trace. `vizquery` runs SQL over it.

If the code or one quick check (a timer, a print, a test) answers the question
with confidence, do that and stop. [Workflows](workflows.md): confirm a
theory, debug, profile, record elsewhere and analyze here, compare a fix.

## Setup

`vizquery --version` works offline. If `vizquery` is missing:
`pip install -U "viztracer>=2.0.0"`, or `uvx --from "viztracer>=2.0.0"
vizquery ...`. If it runs, use it whatever version it reports. The first query
downloads the trace processor (network and curl). If that fails, say why,
don't guess numbers, and offer the human `vizviewer trace.json`.

## Record

**A stage, call or theory: trace only that region**, not the whole program.
A scratch driver imports the project, runs what comes before the region
untraced (so the state matches a normal run), then traces the region. Run it
from the project root: `PYTHONPATH=. python driver.py`.

```python
from viztracer import VizTracer

import mypkg

state = mypkg.setup(...)  # untraced
with VizTracer(output_file="trace.json", log_func_args=True):
    mypkg.suspect(state)
```

Most CLI options are keyword arguments too, but not `--log_exception`,
`--log_var` and the other source-rewriting ones (CLI only); `min_duration` is
in µs, and child processes need `ignore_multiprocess=False`.

**A whole run**: `viztracer [options] -o trace.json -- script.py <args>`, or
`-m pkg -- <args>`: drop `python`, options go before `--`. `trace.json.gz`
works too; nothing else can be queried. Child processes (fork, spawn,
`subprocess`) are traced by default. Pick options by question:

| Need | Option |
| --- | --- |
| asyncio tasks on their own tracks | `--log_async` |
| arguments, return values (repr strings) | `--log_func_args`, `--log_func_retval` |
| raised exceptions, caught or not | `--log_exception` (Python `raise` only, not C) |
| a variable's values | `--log_var REGEX` |
| a hang | `timeout 60 viztracer ...`: saved on stop; stuck calls end then, not `dur = -1` |
| over ~1M calls | a region, or `--tracer_entries N` (a full buffer drops the oldest) |
| less noise | `--max_stack_depth N`, `--ignore_c_function`, `--min_duration 1ms` |

Other options: [recording.md](references/recording.md); costs:
[overhead.md](references/overhead.md).

## Query

```sh
vizquery query --format csv --no-agent -f "$SKILL/scripts/overview.sql" trace.json
vizquery query --format csv --no-agent trace.json "SELECT ..."  # SQL after the trace
```

`$SKILL` is this directory. Run `overview.sql` before trusting any count:
overflow means the earliest calls were dropped. Other scripts:
`top_self_time`, `top_total_time`, `call_counts`, `threads`,
`timeline_instants`, `timeline_waits`, `timeline_gaps`. For several queries
use a warm session ([querying.md](references/querying.md)).

- A call is a `slice` row, `category = 'FEE'`, named `qualname (file:line)`:
  match with `GLOB 'name (*'`. `ts` and `dur` are ns; `dur = -1` is a call
  still open at the end, so leave it out of totals.
- Nested and recursive calls overlap: sum `dur` only over the outermost call
  of a name (`top_total_time.sql`). Self time subtracts children
  (`top_self_time.sql`).
- A coroutine or generator gets one slice per run segment (the call and each
  resume), so its slice count is not its call count.
- Arguments: `EXTRACT_ARG(arg_set_id, 'args.func_args.<name>')`, and
  `'args.return_value'`.
- The trace holds the source of every traced file
  ([read it](references/trace-model.md#source-of-the-traced-files)).
- More: [trace-model.md](references/trace-model.md),
  [sql-cookbook.md](references/sql-cookbook.md),
  [timeline.md](references/timeline.md) (order, paths, concurrency).

## Golden rules

1. **Never read a trace file directly** (`cat`, `head`, a JSON parser): query
   it. Aggregate, and use `LIMIT`.
2. **Uninstrumented timing is the evidence for speed.** Hooks make tiny,
   frequent calls look costly and change scheduling. Slices are wall time.
3. **Absence is conditional**: zero matches can be a filter, an overflow, the
   window or a missing process. **Order is not causality.**
4. **Read only the source lines** a query named.
5. **Change code only when asked.** A trace holds source and logged values:
   share it only where the code may go.
6. **Kill every warm session**: `vizquery server kill <name>`.

## Reporting

Answer with trace numbers and the queries behind them, theories kept apart
from facts. Give: the command, input and recording options; trace health; for
speed, the uninstrumented baseline and the
[overhead estimate](references/overhead.md#measuring-overhead); each finding
with its query and numbers; each hypothesis as confirmed, refuted or unknown;
then only the next steps the evidence supports, and what you did not verify.
Keep the trace path and session names so the analysis can be re-run.
