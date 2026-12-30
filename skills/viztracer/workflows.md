# Workflows

Each one adds only what [SKILL.md](SKILL.md) doesn't say. Scratch files go in
`WORK=$(mktemp -d)`, not in the project.

## Confirm

Write the prediction first: what the trace shows if the theory is right, and
what it shows if it is wrong (a call count, an order, a value). Record only
that region or stage, run `overview.sql`, then the one query that decides it.
Report confirmed, refuted (and what the trace showed instead), or can't tell
(the event wasn't recorded: widen once). A speed theory still needs an
uninstrumented timing. Don't add instrumentation one guess at a time: if two
targeted traces haven't settled it, record the whole run.

## Debug

- Fix the question, the expected and observed outcome, and a bounded
  reproduction (a fixed number of requests, not a whole busy service).
- Log only what the question needs: arguments or returns for wrong values,
  exceptions for surprising control flow, `log_instant(..., scope="t")` markers
  for lock ownership and handoffs (edits need permission), both sides of a
  cross-process message. Logged reprs can leak secrets and call user code.
- For a hang or crash, also get a stack dump or logs. Ask before attaching to a
  live process ([recording.md](references/recording.md#configuration-and-advanced-collection)).
- A gap means no recorded slice, not idle; overlap is not parallel CPU; a long
  wait doesn't name the lock owner. A trace has no locals unless logged, no native stacks, lock owners,
  scheduler state, allocations or CPU samples: use a debugger, a sampling
  profiler or OS tools for those. See [timeline.md](references/timeline.md).
- A fixed race needs repeated runs and uninstrumented tests, not one clean
  trace.

## Profile

1. Write down what is slow, the exact command, and the input size. A slow
   test is a command; a service gets a fixed number of requests.
2. Baseline, untraced: `for i in 1 2 3; do /usr/bin/time -p <cmd>; done`
   ("real" is wall time, "user" CPU). Keep the median and spread.
3. Record with the same arguments; check health: overflow means narrow or
   raise `--tracer_entries` and record again; zero slices means record again.
4. In a warm session run `top_self_time` (start here), `top_total_time` (the
   phase that owns the time), `call_counts` (huge count, tiny average: per-call
   cost, batch it), `threads`. Note the top three with numbers.
5. For a function with a large call count, estimate how much of its self time
   is hook cost ([overhead.md](references/overhead.md#measuring-overhead));
   above about 50%, its rank is mostly tracing.
6. Open only the function a name points at (`sed -n '40,75p' file.py`), and
   test each suspicion with a query from
   [sql-cookbook.md](references/sql-cookbook.md): callers, callees, slowest
   instances, arguments, recursion.

## Compare

- Same machine, load, Python, command and input. Time both versions at least
  three times, alternating; report median and range. A difference smaller
  than the spread is "no measurable change".
- Trace both with the same options into separate files, healthy (no overflow),
  one warm session each.
  Match functions by qualname (before ` (`), not `file:line`, which shifts
  when code changes. Compare call counts too. A change that removes calls also
  removes their hook cost, so the trace diff overstates the gain; the timing
  gives its size.
- Check the top self-time entries of both for time that moved elsewhere. Run
  the project's tests on the change; don't weaken them.
- Keep both traces with the commands that made them.

## Share

When the problem shows up only elsewhere, give the person or CI job:

```sh
pip install "viztracer>=2.0.0"
viztracer -o trace.json.gz -- <their exact command, without "python">
python -VV
```

- Add only the options the question needs. Bound long runs; for a hang, use
  `timeout 60 viztracer ...`.
- If it comes and goes, record each attempt to its own file
  (`-o "run-$i.json.gz"`) and keep the failures. In CI, run the failing test
  under `viztracer -o trace.json.gz -m pytest -- tests/test_x.py` and upload
  the trace as an artifact.
- To send it back, `vizcloud upload trace.json.gz --share` prints a link
  (after `vizcloud auth login`; sharing source asks first, or needs `-y`
  without a terminal); here, `vizcloud download <link> -o trace.json.gz` needs
  no sign-in. A link publishes the trace, so suggest it only when the user is
  fine with that; `--scrub` drops the source and shortens paths, but logged
  values stay.
- For speed, also ask for the untraced time (three runs). Tell them the trace
  holds their source and logged values; with `--log_func_args`, their
  environment variables too.

Analyzing it: `json_metadata.viztracer_version` says what recorded it. Names
carry their paths: match by the part after the package root, and read the
source from the trace. Timings are that machine's; compare only with traces
from it. For a human, `vizviewer trace.json.gz` opens it; say which function,
thread or time range to look at.
