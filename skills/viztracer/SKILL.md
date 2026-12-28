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

`viztracer` records every Python call (and C call) a run makes, on every
thread, process and asyncio task, with timestamps on one clock, into a JSON
trace file. `vizquery` runs SQL over that file. Analysis powered by Perfetto
Trace Processor.

## When to use it

If reading the code, or one quick check (a timer, a print, a single test),
answers the question with confidence, do that and stop. Don't trace for its
own sake. Reach for VizTracer when:

- **You have a theory and want one measurement that could prove it wrong.**
  Trace only the region it is about: [workflows/confirm.md](workflows/confirm.md).
- **The code doesn't tell you what happened at runtime**: which path led to a
  call, an error or a wrong result; what threads, processes or tasks were doing,
  and who waited on whom; where a hang stopped. [workflows/debug.md](workflows/debug.md)
- **Something is slow and the cause isn't clear**: [workflows/profile.md](workflows/profile.md).
- **The issue happens somewhere else** (CI, another machine or Python, the
  user's environment, only now and then): record there, analyze here.
  [workflows/share.md](workflows/share.md)
- **A run or a fix has to be shown**, to the user, a reviewer or yourself:
  before/after traces with their numbers. [workflows/compare.md](workflows/compare.md)

Not for native (C/C++) profiling, memory leaks or allocation growth, GPU
work, or non-Python traces. Say that another tool fits better.

## How to use VizTracer

### Setup check

```sh
vizquery --version            # viztracer and Perfetto versions, offline
vizquery perfetto --version   # runs the trace processor (first call downloads it)
```

- `vizquery` missing: the installed viztracer is too old. Say so, and suggest
  `pip install -U "viztracer>=2.0.0"`, or running it without installing with
  `uvx --from "viztracer>=2.0.0" vizquery ...`. If `vizquery` runs, use it
  whatever version it reports.
- `vizquery perfetto --version` fails (no network, no curl, unsupported
  platform): say why. Do not guess at numbers. Offer the human the viewer:
  `vizviewer trace.json`, which opens the trace in a browser.

### Record

- **A whole run**: drop `python` and put `--` before the script:
  `viztracer -o trace.json -- script.py <args>`, or
  `viztracer -o trace.json -m pkg -- <args>`. Options go before `--`.
- **Only a region**, without editing the project: a scratch driver that wraps
  the suspect call.

  ```python
  from viztracer import VizTracer

  import mypkg

  with VizTracer(output_file="trace.json"):
      mypkg.suspect(...)
  ```

  Run it from the project root with `PYTHONPATH=. python driver.py`.
- **A hang**: `timeout 60 viztracer -o trace.json -- script.py`. The trace is
  saved when the program is stopped, with the stuck calls in it.
- What to record (filters, arguments and return values, variables, exceptions,
  asyncio tasks, child processes, buffer size): [recording.md](references/recording.md).
  What tracing costs: [overhead.md](references/overhead.md).

### Query

```sh
vizquery query --format csv --no-agent -f "$SKILL/scripts/overview.sql" trace.json
```

`$SKILL` is the directory holding this file. Run `overview.sql` first (trace
health), then the scripts and references below. For more than a couple of
queries, load the trace once into a warm session
([querying.md](references/querying.md)).

- [references/trace-model.md](references/trace-model.md): what a slice, name,
  argument, instant, counter, and metadata row means.
- [references/querying.md](references/querying.md): output modes, one-off and
  warm-session queries, query rules.
- [references/sql-cookbook.md](references/sql-cookbook.md): tested SQL for
  common profiling questions.
- [references/timeline.md](references/timeline.md): tested SQL for ordering,
  call paths, event context, thread overlap and cross-process questions.
- Ready scripts: `scripts/overview.sql` (trace health, run first),
  `scripts/top_self_time.sql`, `scripts/top_total_time.sql`,
  `scripts/call_counts.sql`, `scripts/threads.sql`; for debugging
  `scripts/timeline_instants.sql`, `scripts/timeline_waits.sql`,
  `scripts/timeline_gaps.sql`.

### A trace is a file

`trace.json.gz` works everywhere `trace.json` does. The file carries the
VizTracer version and the source of every traced file, so it can be queried
on a machine that doesn't have the code. A human can open it with
`vizviewer trace.json`. Because it holds source code and any logged values,
share it only where the code may go.

## Golden rules

1. **Record JSON only**: `viztracer -o trace.json ...` or `trace.json.gz`.
   HTML output is not supported. `.cvf` cannot be queried.
2. **Never read a trace file directly** (no `cat`, `head`, editor, or JSON
   parser). Query it. A 1M-call trace is about 180 MB.
3. **Check trace health first** with `scripts/overview.sql`: overflow, open
   calls, and import errors change every number that follows.
4. **Aggregate, and use LIMIT.** Never dump raw slices.
5. **Uninstrumented timing is the primary evidence.** VizTracer adds overhead to
   every hooked call, recorded or not, so tiny, frequent functions look
   costlier than they are, and a small trace (from a filter or a limit) does
   not mean a small overhead. Tracing also changes scheduling, so races and
   hangs can appear or vanish ([overhead.md](references/overhead.md)).
6. **Wall time, not CPU time.** Time spent waiting, blocked, or sleeping shows
   up in wall time. Say which one you measured.
7. **Cite every claim** with the query and its numbers. Separate facts from
   hypotheses, and test each hypothesis with a query that could prove it wrong.
8. **Absence is conditional.** Zero recorded matches is not proof a call never
   ran: check filters, overflow, the recording window and process coverage.
9. **Order is not causality.** Overlap is not parallel CPU execution, and a
   long wait does not name the lock owner.
10. **Read targeted source.** Pick code by the names a query returned and your
    hypothesis. Never read a whole file to find a hotspot.
11. **Change code only when asked.** Record through a scratch driver instead of
    editing the project; remove any temporary instrumentation you were allowed
    to add.
12. **Kill every warm session** you started: `vizquery server kill <name>`.

## Reporting

Answer with numbers from the trace and the query that produced them, and
keep model-generated theories clearly separate from measured facts.

Structure the answer as:

1. **Question and workload**: the command, the input, and the recording options;
   for performance, the uninstrumented baseline timing (median, N runs).
2. **Trace health**: overflow, open calls, import errors, and what they mean for
   the result. For a slow run, also the overhead estimate
   ([overhead.md](references/overhead.md#measuring-overhead)).
3. **Findings**: each with the query (or script name) and the key numbers.
4. **Hypotheses**: each marked confirmed, refuted, or unknown, with the reason.
5. **Next steps or fix**: only what the evidence supports. Say what you did not verify.

Keep the trace file path and the session names in the answer so the analysis
can be re-run.
