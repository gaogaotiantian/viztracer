---
name: viztracer
description: "Find out why Python code is slow or what it is doing, with evidence: record a VizTracer trace of a script, test, module or service, then query it with vizquery (Perfetto SQL) for hotspots, self and total time, call counts, deep call paths, blocking in asyncio, threading and multiprocessing behavior, and before/after verification. Use for any Python performance or 'why is this slow / what is it doing' question, even if VizTracer is not mentioned. Not for native-only profiling or memory leaks."
license: Apache-2.0
compatibility: "Python 3.11+ with viztracer >= 2.0.0, which provides vizquery. The first query downloads the Perfetto trace processor and needs network access and curl. Linux x86_64 needs glibc 2.34 or newer; other platforms are not verified."
metadata:
  perfetto-skill-commit: "c08bce1177386ac10290c1715df522d2528f3000"
---

# VizTracer: evidence for Python performance questions

<!-- The Reporting section is adapted from the Perfetto Agent Skill (Apache-2.0),
google/perfetto at c08bce1177386ac10290c1715df522d2528f3000. See NOTICE.md. -->

Record a trace of the Python program with `viztracer`, then ask it questions
with `vizquery`, which runs SQL over the trace. Analysis powered by Perfetto
Trace Processor.

## When to use

Use it for: a slow script, test, command, or service; CPU hotspots; too many
calls; deep or surprising call paths; blocking inside asyncio; what threads or
processes are doing; and checking that a change made things faster.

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

- Slow or unknown behavior, want the cause: [workflows/profile.md](workflows/profile.md)
- Made a change, want to know if it helped: [workflows/compare.md](workflows/compare.md)

Both use the same tools below. Load a reference only when you need it:

- [references/recording.md](references/recording.md): CLI forms, overhead
  reduction, buffer size, async and multiprocess recording.
- [references/trace-model.md](references/trace-model.md): what a slice, name,
  argument, instant, counter, and metadata row means.
- [references/querying.md](references/querying.md): output modes, one-off and
  warm-session queries, query rules.
- [references/sql-cookbook.md](references/sql-cookbook.md): tested SQL for
  common questions.
- Ready scripts: `scripts/overview.sql` (trace health, run first),
  `scripts/top_self_time.sql`, `scripts/top_total_time.sql`,
  `scripts/call_counts.sql`, `scripts/threads.sql`.

## Golden rules

1. **Record JSON only**: `viztracer -o trace.json ...` or `trace.json.gz`.
   HTML output is not supported. `.cvf` cannot be queried.
2. **Never read a trace file directly** (no `cat`, `head`, editor, or JSON
   parser). Query it. A 1M-call trace is about 180 MB.
3. **Check trace health first** with `scripts/overview.sql`: overflow, open
   calls, and import errors change every number that follows.
4. **Aggregate, and use LIMIT.** Never dump raw slices.
5. **Uninstrumented timing is the primary evidence.** VizTracer adds overhead to
   every call, so tiny, frequent functions look costlier than they are. Traces
   say where the time goes; timing says how much it matters.
6. **Wall time, not CPU time.** Time spent waiting, blocked, or sleeping shows
   up in wall time. Say which one you measured.
7. **Cite every claim** with the query and its numbers. Name the script or the
   cookbook block.
8. **Separate facts from hypotheses.** Label each suspicion, then test it with
   a query that could prove it wrong.
9. **Read code only at the lines a query named.** Never read a whole file to
   find a hotspot.
10. **Change code only when asked.** Verify with [compare.md](workflows/compare.md).
11. **Kill every warm session** you started: `vizquery server kill <name>`.

## Reporting

Answer with numbers from the trace and the query that produced them, and
keep model-generated theories clearly separate from measured facts.

Structure the answer as:

1. **Question and workload**: the command, the input, and the baseline timing (median, N runs).
2. **Trace health**: overflow, open calls, import errors, and what they mean for the result.
3. **Findings**: each with the query (or script name) and the key numbers.
4. **Hypotheses**: each marked confirmed, refuted, or unknown, with the reason.
5. **Next steps or fix**: only what the evidence supports. Say what you did not verify.

Keep the trace file path and the session names in the answer so the analysis
can be re-run.
