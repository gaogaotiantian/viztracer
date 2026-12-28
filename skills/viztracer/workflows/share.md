# Workflow: record elsewhere, analyze here; show a run

A trace is a file, so recording and analysis don't have to happen in the same
place. Use this when:

- the problem shows up only in CI, on another machine, OS or Python version,
  or in the user's environment;
- it happens only now and then, so you need the one run where it happened;
- you need to show someone what a run did, or prove that a fix works.

## 1. Ask for a recording

Give the person (or the CI job) the exact commands, on the machine where the
problem happens:

```sh
pip install "viztracer>=2.0.0"
viztracer -o trace.json.gz -- <the exact command, without "python">
python -VV
```

- Keep their command, input and environment exactly. Add only the options the
  question needs ([recording.md](../references/recording.md)): for example
  `--log_async` for asyncio, `--log_func_args` for wrong values.
- Bound long runs: a fixed number of requests or items. For a hang, use
  `timeout 60 viztracer -o trace.json.gz -- ...`; the trace is saved when the
  program is stopped, with the stuck calls in it.
- For a problem that comes and goes, record every attempt to its own file
  (`viztracer -o "run-$i.json.gz" ...` in a loop) and keep the ones that failed.
- In CI, run the failing test under `viztracer -o trace.json.gz -m pytest --
  tests/test_x.py` and upload the trace as a job artifact.
- For a performance question, also ask for the same command's uninstrumented
  time (three runs). The trace says where the time goes, not how much tracing
  added.
- Tell them the trace contains the source of every traced file and any logged
  values, so they can decide whether it may be shared.

## 2. Analyze here

`vizquery` needs only the file. Run `scripts/overview.sql` first. Then:

- `json_metadata.viztracer_version` says which VizTracer recorded it
  ([trace-model.md](../references/trace-model.md#trace-metadata-overflow-and-completeness)).
- Names carry the recording machine's paths: `qualname (/their/path/pkg/mod.py:LINE)`.
  Match them to your checkout by the part after the package root.
- The trace carries each traced file's source as it was at recording time.
  Read the lines a query named from there
  ([source of the traced files](../references/trace-model.md#source-of-the-traced-files)),
  especially if your checkout may differ from theirs.
- Timings are that machine's. Compare traces only with traces from the same
  machine, and report them as such.

The rest is the usual workflow: [debug.md](debug.md) or [profile.md](profile.md),
from step "health check" on.

## 3. Show a run or prove a fix

- Keep the trace files and the exact commands that made them next to the
  report: `before.json.gz` and `after.json.gz` from the same machine and input.
- Lead with the uninstrumented before/after timing ([compare.md](compare.md)),
  then the queries and their numbers from both traces. The trace explains the
  difference; the timing measures it.
- For a human, `vizviewer trace.json.gz` opens the trace in a browser. Say
  what to look at: the function, thread or time range your query named.
