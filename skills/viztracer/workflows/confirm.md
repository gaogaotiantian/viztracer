# Workflow: confirm a theory with a targeted trace

Use this when you already suspect something specific ("`load` is called once
per row", "the second request waits for the first", "`flush` runs before
`commit`") and want one measurement that could prove it wrong. Trace only what
the theory is about. A small, targeted trace takes less time and fewer tokens
to record and query than a whole program, and it is easier to read.

If the code already settles the question with confidence, skip this and
answer.

Scratch files go in a new temporary directory, not in the project:
`WORK=$(mktemp -d /tmp/viztracer-XXXX)`.

## 1. Write the prediction

One or two lines: what the trace shows if the theory is right, and what it
shows if it is wrong. For example: "If rows are loaded one at a time, `load`
has 1,000 calls inside one `import_batch`; if they are batched, it has a few."
Pick the number or the order that tells them apart before recording.

## 2. Record only that

Choose the narrowest way that still captures the prediction:

- **A region, without editing the project.** Write `$WORK/driver.py`, which
  imports the project and runs the suspect call under the tracer:

  ```python
  from viztracer import VizTracer

  from mypkg.importer import import_batch

  rows = [...]  # the smallest input that shows the behavior
  with VizTracer(output_file="trace.json", log_func_args=True):
      import_batch(rows)
  ```

  Run it from the project root: `cd <project> && PYTHONPATH=. python
  "$WORK/driver.py"`. The constructor takes the CLI's options as keyword
  arguments (`log_func_args`, `max_stack_depth`, `ignore_c_function`, ...),
  with `min_duration` in microseconds. On Python 3.12+ the tracer also records
  threads that were already running; on 3.11 only the calling thread and
  threads started inside the block.
- **One stage of a whole run.** Run the normal command with the CLI and narrow
  it: `--max_stack_depth N` for the top of a deep run, `--log_func_args` and
  `--log_func_retval` for the values the theory is about, or
  `--include_files <entry script> <file>` for single-threaded code. See
  [filtering](../references/recording.md#filtering-what-is-traced).
- **Markers in a long run.** `@log_sparse` on two or three functions with
  `--log_sparse` records only those calls, at almost no cost; `log_event` or
  `log_instant` mark points in the run. Both need edits to the project: make
  them only with permission, and remove them afterwards
  ([selecting code](../references/recording.md#selecting-code-and-adding-events-in-python)).

## 3. Check, then ask one question

Run `scripts/overview.sql` on the trace: overflow or open calls change the
answer. Then run the one query that decides the prediction: a call count
(`scripts/call_counts.sql`), the callers or children of a function
([sql-cookbook.md](../references/sql-cookbook.md)), or the order of two events
([timeline.md](../references/timeline.md)).

## 4. Verdict

- **Confirmed**: report the prediction, the query and its numbers. If the
  theory is about speed, still confirm the size of the effect with
  uninstrumented timing ([compare.md](compare.md)).
- **Refuted**: say what the trace showed instead, and form the next theory
  from it.
- **Can't tell**: the region was too narrow, or the event wasn't recorded.
  Widen the recording once, or switch to [profile.md](profile.md) or
  [debug.md](debug.md) for a whole-run view.

Don't keep adding instrumentation one guess at a time. If two targeted traces
haven't settled it, record the whole run.
