# Overhead: what tracing costs, and why a small trace can still be slow

A small trace does not mean a small overhead. Every hooked call costs time
whether or not it is recorded, and most options that shrink a trace do not
remove that cost. Measure before you conclude.

Numbers here were measured on one 32-vCPU Xeon Linux box, CPython 3.12.12 and
3.11.18: median of 5 runs, record time (start to stop) and save time apart.
They are orders of magnitude. Calibrate on your machine
([measuring overhead](#measuring-overhead)).

- A trace's size and the run's overhead are different numbers.
- Overhead follows the number of hooked calls, not the number of slices.
- `--ignore_c_function` and `@log_sparse` remove hooks. The other filters
  mostly do not.
- The uninstrumented run is the evidence. The trace says where, not how much.

## How VizTracer hooks calls

**Python 3.12 and newer: `sys.monitoring`.** VizTracer registers one C
callback per event: start and resume of a Python call, return, unwind, `CALL`
at a call site, and `C_RETURN`/`C_RAISE`. A Python call fires the start and
return callbacks, plus `CALL`, which returns at once for Python callees. A C
call fires `CALL` and `C_RETURN`. A recording callback enters the writer
(`writer_enter`), runs the filters (`prepare_before_trace`), reads the clock,
and writes one slot of the ring buffer. Measured: a Python-only loop got about 8 ns per call faster when
`--ignore_c_function` removed the `CALL` callback (145 ms to 137 ms, 1M calls).

**Python 3.11 and older: `PyEval_SetProfile`.** One profile function
(`tracer_tracefunc`) gets calls, returns, C calls and C
returns. With `--ignore_c_function` it still gets the C events and returns
early. Measured: code with no calls at all (a 20M-iteration loop) ran 1.7x
slower traced on 3.11, but 1.03x on 3.12.

**Where each option is evaluated.**

| Check | When |
| --- | --- |
| `max_stack_depth` | call |
| `include_files` / `exclude_files` (filename prefix) | call, outside an ignored subtree |
| `ignore_frozen`, `log_async` task lookup | call |
| Push the stack node; `--log_func_args` reprs each argument | call, after the filters |
| `min_duration` | return, after the call was pushed |
| `--log_func_retval` repr; event written to the ring buffer | return, recorded calls only |

The ring buffer holds `--tracer_entries` events and overwrites the oldest when
full. A rejected call still fires its callbacks, and so does every call inside
it; the rejection only skips the recording.

## Cost of each option

Costs are per hooked call, record time only. Save time is separate: about
140-240 ns and 100-200 bytes of JSON per recorded event (3.12).

| Option | What it saves | What it still costs | Measured (3.12; 3.11 where different) |
| --- | --- | --- | --- |
| *(default)* | nothing | about 105 ns per call, plus save | 1M `add()` calls: 37 ms plain, 144 ms traced (3.9x), 230 ms save, 193 MB JSON (3.11: 133 ns per call) |
| `--include_files P`, `--exclude_files P` | slices and save for filtered calls | the hook: about 75 ns per filtered call | library, 407k calls: 406,726 slices to 20,006; 1.27x to 1.14x (3.11: 1.41x to 1.25x) |
| `--max_stack_depth N` | slices below depth N | the hook: about 40 ns per deeper call | `fib(27)`, 636k slices to 20; 5.7x to 2.7x |
| `--ignore_c_function` | C-call hooks (not registered on 3.12+) and their slices | Python calls keep their hook | 3M C calls (`abs/len/min`): 4.1x to 1.06x (3.11: 4.2x to 2.0x) |
| `--ignore_frozen` | frozen-module slices | a prefix check per call | not measured |
| `--min_duration D` | slices shorter than D, and their save | every hook; about 30 ns less per call | `add()` 1M: 3 slices, 3.1x (3.11: 3.5x) |
| `--log_sparse` + `@log_sparse` | every undecorated call's hooks (none installed) | decorated calls only | library, 20k decorated calls: 1.00x (232 ms to 230 ms) |
| `--log_only` + `@log_only` | slices outside the decorated subtree | full hooks on every call | library: 1.17x, 400k slices |
| `--log_func_args` | nothing | repr of each argument, per recorded call | about 0.9-1.1 us per call with small int args; about 6 us with a 200-item list |
| `--log_func_retval` | nothing | repr of the return value, recorded calls only | about 50 ns per call |
| `--log_gc` | nothing | a Python callback and a span per collection | allocation loop, 859 collections: 0.42 s traced, 0.43 s with `--log_gc` (0.08 s plain) |
| `--log_async` | nothing | a task lookup per coroutine call, and a track per task | end to end: 200k coroutine calls, 0.20 s to 0.91 s |
| `--log_print` | nothing | a pause, format and instant per `print()` | end to end: 100k prints, 33 ms to 220 ms (about 1.9 us each) |
| `--log_var NAME` | nothing | an instant with the value per assignment | end to end: 1M assignments, 29 ms to 960 ms (about 0.9 us each) |
| `--log_exception` | nothing | an event per raised exception | end to end: 150k raises, 39 ms to 415 ms (about 2.5 us each) |
| `--tracer_entries N` | nothing; the buffer is allocated lazily | memory: peak RSS about 105 MB for 1M recorded events, with save | 100k calls: 28 MB RSS at 1M and at 6M entries |
| Sleep- or I/O-bound code | nothing | hooks, a tiny share of wall time | `time.sleep(1 ms)` x 200: 213 ms plain, 213 ms traced |

Two things make the default expensive. Many C calls: each one is a hook pair,
so a C-heavy loop slows the most. Large arguments with `--log_func_args`: the
cost is the repr of the arguments, so it grows with their size, not the call count.

## Filters reduce size, not overhead

A filter decides what reaches the trace. It does not decide whether the hook
runs. So a trace can be tiny while the run is slow:

- **Measured.** `overhead_library.py` (20k `Fraction` steps, about 407k hooked
  calls): `--include_files` on the workload file cut the trace by 95%, and the
  traced run from 1.27x to 1.14x of plain. The hooks on the filtered library
  calls still cost about half of a recorded call. A 20-slice trace of
  `fib(27)` with `--max_stack_depth 5` still ran 2.7x slower than plain (3.5x on 3.11).
- **The trace cannot count the hooked calls it dropped.** Estimate them from the
  per-call cost and the program's behavior, or record the same input unfiltered.
- **C calls are not filtered by file.** `len()` in your loop stays in the trace
  with `--include_files` on your file (`overhead_c_calls.py` kept all 3M slices).
  Use `--ignore_c_function` to drop them.
- **Time moves to the caller.** A filtered subtree leaves no slices, so its time
  becomes self time of the nearest recorded caller. With `--include_files` on
  your code, your functions' self time includes the library they call. That
  changes the ranking; it is not overhead.
- **`--min_duration` drops records, not work.** The child's time stays in its
  parent's self time, and every hook is still paid. The `add()` trace kept 3
  slices and still ran 3.1x (3.12).
- **What does reduce overhead:** `--ignore_c_function` (3.12+), `@log_sparse`
  on the few functions that matter, or a smaller input.

## Measuring overhead

1. **Uninstrumented timing, the primary evidence.** Same command and input,
   5 or more runs, median and range. Compare the same options and Python on both sides.

2. **Calibrate the per-call cost on this machine.** Run it with plain `python`,
   not under the `viztracer` CLI:

   ```python
   # calibrate.py: per-call cost of recording, on this machine and Python
   import sys
   import time

   from viztracer import VizTracer


   def f():
       pass


   def run(n):
       for _ in range(n):
           f()


   n = int(sys.argv[1]) if len(sys.argv) > 1 else 1_000_000
   t0 = time.perf_counter()
   run(n)
   plain = time.perf_counter() - t0
   tracer = VizTracer(verbose=0)
   tracer.start()
   t0 = time.perf_counter()
   run(n)
   traced = time.perf_counter() - t0
   tracer.stop()
   print(f"cost {(traced - plain) / n * 1e9:.0f} ns per recorded call")
   ```

   Measured: about 105 ns on 3.12 and 120 ns on 3.11 on this box. The CLI's
   total time includes save (about 200 ns per event), so calibrate from this, not the CLI.

3. **Trace health, then the estimate.** Run [overview.sql](../scripts/overview.sql)
   first. Then the block below, with your calibrated cost in place of `110`.
   It counts recorded calls only.

   ```sql
   -- Estimated record-time overhead of this trace: recorded calls x per-call cost.
   -- Replace 110 with your calibrated ns per recorded call.
   WITH cost AS (SELECT 110 AS ns_per_call),
   calls AS (SELECT COUNT(*) AS n FROM slice WHERE category = 'FEE')
   SELECT calls.n AS recorded_calls,
          ROUND(calls.n * cost.ns_per_call / 1e6, 1) AS est_overhead_ms,
          ROUND((SELECT MAX(ts + MAX(dur, 0)) - MIN(ts) FROM slice) / 1e6, 1) AS trace_span_ms
   FROM calls, cost;
   ```

   On the `overhead_tiny.py` trace this gives 1,000,014 calls and 110 ms;
   the measured record overhead was 107 ms. If the estimate is a large share of
   the plain run, the traced numbers are mostly overhead.

4. **Find the functions the hooks distort.** A leaf call has no recorded
   child, so its traced duration is mostly hook cost. On `overhead_tiny.py`,
   `add` averages 46 ns traced, while a whole loop iteration runs in 37 ns untraced.

   ```sql
   -- Leaf calls (no recorded child). Their traced duration is mostly hook cost.
   SELECT s.name, COUNT(*) AS leaf_calls, MIN(s.dur) AS min_ns,
          CAST(AVG(s.dur) AS INT) AS avg_ns
   FROM slice s
   WHERE s.category = 'FEE' AND s.dur >= 0
     AND s.id NOT IN (SELECT parent_id FROM slice WHERE parent_id IS NOT NULL)
   GROUP BY s.name
   ORDER BY leaf_calls DESC
   LIMIT 10;
   ```

5. **How much of each ranking is overhead.** For each function, the share of
   its traced self time that the estimated per-call cost explains. Above about
   50%, its rank is mostly tracing cost: confirm it uninstrumented before acting.
   A value over 100 means the estimate is larger than the traced time.

   ```sql
   -- Share of each function's traced self time explained by the estimated
   -- per-call cost. Above ~50%, the rank is mostly tracing cost.
   -- Replace 110 with your calibrated ns per recorded call.
   WITH child AS (
     SELECT parent_id, SUM(dur) AS child_ns, SUM(dur < 0) AS open_children
     FROM slice WHERE parent_id IS NOT NULL GROUP BY parent_id
   ),
   cost AS (SELECT 110 AS ns_per_call)
   SELECT s.name,
          COUNT(*) AS calls,
          ROUND(SUM(s.dur - COALESCE(c.child_ns, 0)) / 1e6, 3) AS self_ms,
          ROUND(COUNT(*) * cost.ns_per_call * 100.0
                / NULLIF(SUM(s.dur - COALESCE(c.child_ns, 0)), 0), 1) AS est_overhead_pct
   FROM slice s
   LEFT JOIN child c ON c.parent_id = s.id
   CROSS JOIN cost
   WHERE s.category = 'FEE' AND s.dur >= 0
     AND COALESCE(c.open_children, 0) = 0
   GROUP BY s.name
   ORDER BY self_ms DESC
   LIMIT 15;
   ```

   On a recursive `fib(27)` trace this gives about 83% for `fib`. Its
   uninstrumented run is about 15 ms, against 85 ms of traced self time. The
   function is almost all overhead, and the ranking says nothing about it.

6. **Confirm without VizTracer in the loop.** Time the suspect alone, with and
   without the change, uninstrumented. Or record it narrowly with `--include_files`
   and check that the estimate and the uninstrumented difference agree.

The estimate assumes one constant cost per call. Save time, the program's own
I/O, and noise are outside it.

## Decision guide

**The trace is small but the run was slow.** Expected when a filter or a limit
made the trace small: the hooks still ran. Time the plain run and the traced
run with the same options. Compare the traced run's extra time with
`recorded_calls` x calibrated cost. If the extra time is much larger, filtered
calls are a large part of it; record the same input unfiltered to count them.
Then cut the hooks, not only the trace: `--ignore_c_function`, `@log_sparse`
on the few functions that matter, or a smaller input.

**Choosing options for a question.** Every option changes what the trace shows, so pick by question:

| Question | Options | Distortion to read for |
| --- | --- | --- |
| Which of my functions is slow? | `--include_files <script> <your package>`, single-threaded code only | Library time moves into your callers' self time; calls under threads, tasks, pytest or library callbacks vanish |
| Is a C call (`json.dumps`, `re.match`) slow? | Default | `--ignore_c_function` moves C time into the caller |
| How often is my function called? | Default, or `--include_files` if every caller is in the listed files | Counts are exact only for calls whose whole stack is included |
| Where does the library spend time? | Default, `--exclude_files` for noisy parts | Hooks inflate the small calls; confirm with the plain run |
| How much does a fix save? | Uninstrumented timing, same options and input | Trace diffs overstate gains that remove calls |

**Before and after comparisons** ([compare.md](../workflows/compare.md)). Use
the same options on both sides and read the uninstrumented timing first. A
change that removes hooked calls shrinks the traced run more than the plain
run, so a trace diff can overstate the gain. Compare `recorded_calls` on both
sides, then check that the estimate explains the traced difference.

**Choosing flags for a trace** ([recording.md](recording.md#filtering-what-is-traced)).
That page covers syntax and what each flag records. This page covers what each
costs: a smaller trace is not a faster run.
