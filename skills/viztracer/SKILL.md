---
name: viztracer
description: "Investigate Python runtime behavior and performance with VizTracer timelines and vizquery (Perfetto SQL). Use proactively when asked what code actually does, what happened and in what order, whether or how often something happened, why an exception or wrong result occurred, which caller or path led there, what arguments or returns differed, or what threads, processes or asyncio tasks were doing. Use for suspected races, hangs, deadlocks, blocking and cross-process ordering, and for profiling slow code, call counts and before/after verification, even if VizTracer is not mentioned. Not for native-only profiling or memory leaks."
license: Apache-2.0
compatibility: "Python 3.11+ with viztracer >= 2.0.0, which provides vizquery. The first query downloads the Perfetto trace processor and needs network access and curl. Linux x86_64 needs glibc 2.34 or newer; other platforms are not verified."
metadata:
  perfetto-skill-commit: "c08bce1177386ac10290c1715df522d2528f3000"
---

# VizTracer: evidence for Python behavior and performance

<!-- The Reporting section is adapted from the Perfetto Agent Skill (Apache-2.0),
google/perfetto at c08bce1177386ac10290c1715df522d2528f3000. See NOTICE.md. -->

Record a trace of the Python program with `viztracer`, then ask it questions
with `vizquery`, which runs SQL over the trace. Analysis powered by Perfetto
Trace Processor.

## When to use

Use it to understand what a Python script, test, command or service did: which
calls ran, when and how often; which caller or path led to an event; what
happened before an exception, hang or wrong result; how arguments and return
values differed; and what threads, processes and asyncio tasks were doing,
including who blocked on what. Use it to profile slow code and to check that a
change made things faster.

Do not use it for: native (C/C++) profiling, memory leaks or allocation
growth, GPU work, or non-Python traces. Say that another tool fits better.

## Setup check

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

## Pick a workflow

- What happened, in what order, by which path; an exception, hang, race or
  blocking between threads, processes or tasks: [workflows/debug.md](workflows/debug.md)
- Why code is slow: [workflows/profile.md](workflows/profile.md)
- Made a change, want to know if it helped: [workflows/compare.md](workflows/compare.md)

All use the same tools below. Load a reference only when you need it:

- [references/recording.md](references/recording.md): every recording option
  by category: filtering, extra logs, the inline API, concurrency, output and
  configuration.
- [references/overhead.md](references/overhead.md): what each option saves
  and still costs, and how to measure overhead. Read it before concluding
  from a slow run, a small trace, or a traced ranking.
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
   hangs can appear or vanish. Traces say where the time goes; timing says how
   much it matters ([overhead.md](references/overhead.md)).
6. **Wall time, not CPU time.** Time spent waiting, blocked, or sleeping shows
   up in wall time. Say which one you measured.
7. **Cite every claim** with the query and its numbers. Name the script or the
   cookbook block.
8. **Separate facts from hypotheses.** Label each suspicion, then test it with
   a query that could prove it wrong.
9. **Absence is conditional.** Zero recorded matches is not proof a call never
   ran: check filters, overflow, the recording window and process coverage.
10. **Order is not causality.** Overlap is not parallel CPU execution, and a
    long wait does not name the lock owner.
11. **Read targeted source.** Pick code by the names a query returned and your
    hypothesis. Never read a whole file to find a hotspot.
12. **Change code only when asked.** Verify with [compare.md](workflows/compare.md)
    or by re-recording ([debug.md](workflows/debug.md)).
13. **Kill every warm session** you started: `vizquery server kill <name>`.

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
