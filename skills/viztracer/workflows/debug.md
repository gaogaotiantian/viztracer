# Understand or debug runtime behavior

Use a timeline to answer what executed, in what order, which path led there,
or how threads, processes and tasks interacted. A trace is evidence from one
instrumented execution, not a replay of every possible execution.

If the code already answers the question with confidence, answer without
tracing. To check one specific theory, [confirm.md](confirm.md) is cheaper.
If the problem happens only on another machine, record it there
([share.md](share.md)).

1. **State a falsifiable question.** Identify the expected and observed
   outcome, relevant input, execution window, suspect call/marker, and what
   result would distinguish the hypotheses. Reproduce safely; use a bounded
   representative workload rather than recording an entire busy service.
2. **Choose evidence before recording.** Start with ordinary function calls;
   add arguments/returns for differing values, exception or print events for
   surprising control flow, or explicit thread-scoped instants for lock
   ownership, requests and handoffs. Capture both sides of a cross-process
   message. For asyncio capture task tracks. See
   [logging extra data](../references/recording.md#logging-extra-data),
   [concurrency](../references/recording.md#concurrency), and
   [filtering](../references/recording.md#filtering-what-is-traced) for syntax
   and limitations. Instrumentation and reprs can leak secrets or call user
   code; sanitize inputs and guard access to traces. Add instrumentation to
   application code only with permission.
3. **Record the reproduction.** For example, from the environment running the
   application, record a JSON trace, with options before the script:

   ```sh
   viztracer --log_exception --log_func_args --log_func_retval -o trace.json -- app.py
   ```

   Use only logging needed for the question. Function arguments and returns can
   be particularly expensive and alter behavior. Preserve command, inputs,
   options, Python/VizTracer versions, and outcome. Ask before instrumenting a
   live process; do not assume an attached trace will survive a killed or hung
   process. Never use installed-attach mode unless the target has explicitly
   installed VizTracer's signal handlers: otherwise the signals can kill it.
   For hangs or crashes use an independent stack dump or logs as well.
4. **Check health before interpreting absence.** Run
   `vizquery query --format csv --no-agent -f scripts/overview.sql trace.json`
   with `scripts/` resolved from the installed skill. Inspect overflow, open
   calls, errors and process/thread coverage. A zero count is only zero
   *recorded matches*; a filtered call, too-small buffer, incomplete window,
   or missing process can hide it. Retry with a larger buffer or narrower,
   carefully chosen recording when warranted.
5. **Query and test the hypotheses.** Use
   [timeline.md](../references/timeline.md) for counts, first/last, recorded
   caller and ancestor paths, exception/print scope, activity at T, interval
   overlap and cross-process markers. Use
   [timeline_waits.sql](../scripts/timeline_waits.sql),
   [timeline_instants.sql](../scripts/timeline_instants.sql), and
   [timeline_gaps.sql](../scripts/timeline_gaps.sql) to find leads; drill down
   using bounded queries. Consult code at the named locations to establish
   what a call or handoff means. A long wait is elapsed wall time, not proof
   of the lock owner; temporal order and overlap alone are not causality or
   proof of parallel CPU execution. A gap means no recorded slice, not idle.
6. **Report evidence and limits.** Give the workload, trace path, recording
   options, health, query or script, matching counts/IDs/timestamps, observed
   path and process/thread identity. Distinguish observation, hypothesis and
   unknown; say whether events or values might be missing. Note that tracing
   changes scheduling and can suppress or create races. See
   [measuring overhead](../references/overhead.md#measuring-overhead) and
   [option costs](../references/overhead.md#cost-of-each-option).
7. **Verify any requested fix.** Re-run the same workload and recording with
   the same options. Show the changed event/count/path and intended outcome,
   and inspect trace health again; do not equate a single clean run with proof
   that a race or deadlock is fixed. Repeat and corroborate with uninstrumented
   tests. For timing improvements, use [compare.md](compare.md).

A trace does not contain arbitrary local values unless explicitly logged, nor
native stack internals, lock owners, scheduler state, allocation history, or
CPU samples. Use a debugger, logs, sampling profiler, OS scheduler/lock tools,
or memory profiler when those are the evidence needed. GIL behavior and C
waits cannot be established solely from elapsed Python call slices. Tracing is
not sampling: it records selected call events and perturbs their timing. See
[how hooks work](../references/overhead.md#how-viztracer-hooks-calls).
