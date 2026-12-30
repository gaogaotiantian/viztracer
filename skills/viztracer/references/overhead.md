# Overhead: what tracing costs, and why a small trace can still be slow

Every hooked call costs time whether or not it is recorded, and most options
that shrink a trace don't remove that cost. Overhead follows hooked calls, not
slices; the uninstrumented run is the evidence for speed, the trace says where.

Numbers below: one 32-vCPU Xeon Linux box, CPython 3.12.12 and 3.11.18, median
of 5 runs, record time apart from save time. They are orders of magnitude;
calibrate on your machine ([measuring overhead](#measuring-overhead)).

## How calls are hooked

On 3.12+ VizTracer uses `sys.monitoring`: a Python call fires start and return
callbacks (plus `CALL` at the call site), a C call fires `CALL` and
`C_RETURN`. `--ignore_c_function` unregisters `CALL`, so it also makes Python
calls about 8 ns cheaper. On 3.11 one profile function gets every call and
return, C calls included even with `--ignore_c_function`; code with no calls
at all ran 1.7x slower traced on 3.11, 1.03x on 3.12.

`max_stack_depth`, file filters, `ignore_frozen` and the `--log_async` task
lookup run at each call; `--log_func_args` reprs arguments after the filters;
`min_duration` and `--log_func_retval` run at return. On 3.12+ file filters
disable a filtered function's events; a call rejected by the other filters
still fires its callbacks, and so does every call inside it.

## Cost of each option

Per hooked call, record time. Save adds about 140-240 ns and 100-200 bytes of
JSON per recorded event (3.12).

| Option | What it saves | What it still costs | Measured (3.12; 3.11 where different) |
| --- | --- | --- | --- |
| *(default)* | nothing | about 105 ns per call, plus save | 1M `add()` calls: 37 ms plain, 144 ms traced (3.9x), 230 ms save, 193 MB JSON (3.11: 133 ns per call) |
| `--include_files P`, `--exclude_files P` | slices, save and (3.12+) most hooks of filtered functions | the hook on 3.11 | library, 407k calls: 406,693 slices to 20,005; 1.32x to 1.04x |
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

The default is most expensive on C-heavy loops (a hook pair per C call) and,
with `--log_func_args`, on large arguments (the repr grows with their size).

## Most filters reduce size, not overhead

- A tiny trace can come from a slow run. File filters are the exception on
  3.12+ (the library run went from 1.32x to 1.04x), but a 20-slice
  `--max_stack_depth 5` trace of `fib(27)` still ran 2.7x (3.5x on 3.11).
  The trace can't count the hooked calls it dropped; record the same input
  unfiltered to count them.
- C calls go with their caller: `len()` in your loop stays with
  `--include_files` on your file. Use `--ignore_c_function`.
- Time moves to the caller: a skipped function's time becomes self time of the
  nearest recorded caller, so with `--include_files` on your code your
  functions' self time includes the library they call. That changes the
  ranking; it is not overhead.
- `--min_duration` drops records, not work: every hook is still paid.
- What reduces overhead: `--ignore_c_function` and file filters (3.12+),
  `@log_sparse` on the few functions that matter, or a smaller input.

## Measuring overhead

1. Time the uninstrumented run: same command and input, 5 or more runs,
   median and range.
2. After `overview.sql` says the trace is healthy, run
   `python $SKILL/scripts/overhead.py trace.json [ns_per_call]` with the same
   Python as the traced run. It calibrates the per-call cost on this machine
   (unless given), then prints recorded calls x cost against the trace span,
   and per function the share of its traced self time that cost explains. If the
   estimate is a large share of the plain run, the traced numbers are mostly
   overhead; a function above about 50% ranks mostly on tracing cost (a
   recursive `fib(27)` gives about 83%: 85 ms traced self time, 15 ms plain).
3. Confirm without VizTracer in the loop: time the suspect alone, with and
   without the change.

The estimate assumes one constant cost per recorded call; save time, the
program's own I/O, noise and filtered calls are outside it.

## Decision guide

**Choosing options for a question.** Every option changes what the trace shows:

| Question | Options | Distortion to read for |
| --- | --- | --- |
| Which of my functions is slow? | `--include_files <your package>` | Library time moves into your callers' self time |
| Is a C call (`json.dumps`, `re.match`) slow? | Default | `--ignore_c_function` moves C time into the caller |
| How often is my function called? | Default, or `--include_files` on its file | Calls through C (an `lru_cache` hit, a `partial`) leave no slice |
| Where does the library spend time? | Default, `--exclude_files` for noisy parts | Hooks inflate the small calls; confirm with the plain run |
| How much does a fix save? | Uninstrumented timing, same options and input | Trace diffs overstate gains that remove calls |

**Before and after** ([compare](../workflows.md#compare)): same options on both
sides, uninstrumented timing first. A change that removes hooked calls
shrinks the traced run more than the plain one; compare the estimate on both
sides.
