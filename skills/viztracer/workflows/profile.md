# Workflow: find out why a Python program is slow

Use this when the question is "why is X slow" or "what is it doing". Work
from the symptom to a measured cause, then stop. Change code only when the
user asked for a fix.

Scratch files (traces, outputs) go in a new temporary directory, not in the
project. Set `SKILL=<absolute path to the directory holding this skill>` once,
then use `$SKILL/scripts/...`.

## 1. Clarify the symptom

Write down, in one or two lines:

- what is slow, and how slow it is now versus what is expected;
- the exact command that shows it (script, module, test, or request);
- the input size that matters, and whether the slowness scales with it.

If the user cannot give a command, build a small one. A slow test is a command
too: run only that test.

## 2. Make a reproducible workload

- Use fixed input and the same arguments every run.
- Keep the workload to the part that matters. A few seconds is ideal; a few
  minutes is fine if the first minute is idle or irrelevant.
- For a long-running service, drive a fixed number of requests against a fixed
  entry point instead of profiling the whole server.

## 3. Uninstrumented baseline (primary evidence)

Time the untraced command at least three times:

```sh
for i in 1 2 3; do /usr/bin/time -p <command>; done   # "real" is wall time, "user" CPU time
```

Record the median and the spread. VizTracer measures wall time and adds
overhead to every call, so a traced run is for finding *where*, not *how much*.

## 4. Record

```sh
WORK=$(mktemp -d /tmp/viztracer-XXXX)
viztracer --quiet -o "$WORK/trace.json" -- script.py <args>
```

For `python -m pkg <args>` use `-m pkg -- <args>`. See
[recording.md](../references/recording.md) for other command forms.

- JSON only (`.json` or `.json.gz`). Never HTML, never `.cvf`.
- The file is large for long runs. If the run takes many seconds, narrow the
  trace first: `--include_files <project dir>` to drop library noise, or
  `--min_duration 1ms` to drop tiny calls. See
  [recording.md](../references/recording.md) for the full list.
- Keep the same arguments you used for the baseline.

## 5. Health check before any conclusion

```sh
vizquery query --format csv --no-agent -f "$SKILL/scripts/overview.sql" "$WORK/trace.json"
```

- `viztracer_overflow` = 1: the buffer dropped early events. Narrow the trace or
  raise `--tracer_entries`, then record again.
- `open_slices` > 0: calls were still running at the end. Expected for crashes
  and early exits; say so.
- Any `stats` row with `severity` not `info`: the timeline may be wrong; say so.
- Zero slices, or no metadata rows: the trace is not usable. Record again.

## 6. Warm session

```sh
SESSION=vt-$$
vizquery server unix --name "$SESSION" --daemonize "$WORK/trace.json"
```

Every query below uses the session:

```sh
vizquery query --remote "$SESSION" --format csv --no-agent -f "$SKILL/scripts/top_self_time.sql"
```

## 7. Overview: where does the time go

Run these, in this order:

1. `top_self_time.sql`: functions whose own code takes the time. Start here.
2. `top_total_time.sql`: inclusive time. Use it to find the phase that owns the
   time (a whole request handler, a loader, a serializer).
3. `call_counts.sql`: large call counts with tiny averages mean per-call
   overhead, a loop that could be batched, or a repeated lookup.
4. `threads.sql`: which threads and processes did work. Child processes show
   up as their own process (`pid`).

Write down the top three self-time entries with their numbers before going
further.

## 8. Map names to code

A name looks like `qualname (/path/file.py:LINE)`. Open only that function,
starting at the line in the name:

```sh
sed -n '40,75p' /path/file.py      # the function at line 40 and what it calls
```

Do not read whole files or whole traces. Read only the lines the query named.

## 9. Test each hypothesis with a query

Turn each suspicion into a query that could prove it wrong:

- "It is called too often": `call_counts.sql` for the count, then
  [sql-cookbook.md](../references/sql-cookbook.md) callers block to see who calls it.
- "A few calls are slow": the slowest-instances block and the duration
  distribution block.
- "It waits on something": the gaps block (idle time between calls) and the
  callees block (which children take the time).
- "Arguments make it slow": `--log_func_args` on a narrowed re-record, then
  `EXTRACT_ARG` on `args.func_args.*`.
- "Recursion": the recursion-depth block.

If the query cannot answer the question, re-record with a narrower filter
(`--include_files`, `--exclude_files`, `--max_stack_depth`, or
`--min_duration`), then query again. Do not edit the project's code just to
record a trace. Each hypothesis gets a verdict:
confirmed, refuted, or unknown with the reason.

Tracing overhead distorts small, frequent functions: 200,000 calls that each
gain about 1 µs of overhead add 0.2 s by themselves. A traced hotspot stays a
hypothesis until an uninstrumented measurement confirms it, for example timing
the suspect function or the workload with and without the change.

## 10. Report

Use the reporting format in [SKILL.md](../SKILL.md#reporting). Include the
baseline numbers, the overview checks, each query with its key output, the
verdict per hypothesis, and what remains unknown.

## 11. Clean up

```sh
vizquery server kill "$SESSION"
```

Do this on success, on error, and before you stop. Sessions idle for 30
minutes, but they hold memory until then.

Next: if you changed code to fix the problem, follow
[compare.md](compare.md) to verify the fix.
