# Recording traces

Checked against the VizTracer CLI and API on master `f971ea8`. Run
`viztracer --help` in the target environment if a flag is unclear; this file
lists only flags that exist there.

## Output format

Always write JSON: `-o trace.json`, or `-o trace.json.gz` to save disk.
The trace processor reads both.

- HTML output is not supported: `-o x.html` exits with `Only json and gz are supported`.
- `--compress` writes `.cvf`, which the trace processor cannot read. Use
  `viztracer --decompress x.cvf -o x.json` to get JSON back.

## Choosing what to record

Run the program the way it is actually run: same arguments, same environment,
same input size. A trace of a toy input can point at the wrong function.

Always put `--` between VizTracer's options and the program. Drop the
leading `python` from the command you are translating:

```sh
viztracer -o trace.json -- script.py -n 5000           # python script.py -n 5000
viztracer -o trace.json -m pytest -- tests/test_x.py   # python -m pytest tests/test_x.py
viztracer -o trace.json -c "import mypkg; mypkg.main()"
```

Without `--`, VizTracer parses options after the script name too: in
`viztracer -o trace.json script.py -o out.json`, VizTracer takes `-o out.json`
for itself, writes the trace there, and the script never sees the option.

Start with the defaults. Add the options below only when the trace shows the
default is too big or too little.

## Inline API (only without the CLI)

Wrap the code to record in the `VizTracer` context manager, from the
`viztracer` package's public API, in the project's own code:

```python
with VizTracer(output_file="trace.json", tracer_entries=2_000_000):
    run_the_slow_part()
```

Do not start `VizTracer` inside a process that is already traced by the CLI:
it raises `Another VizTracer is already tracing; use viztracer.get_tracer()`.
Under the CLI, call `get_tracer()` to log to the running tracer:

```python
tracer = get_tracer()  # the running tracer, from the public API
with tracer.log_event("load-config"):  # appears as a named slice
    load_config()
tracer.log_instant("cache-miss", {"key": key}, scope="t")  # instant event
```

The decorators `log_sparse`, `log_only` and `ignore_function` come from the
same public API and select functions for the modes below.

## Reducing overhead and size

Tracing adds cost to every call. Filter before you record, not after.

| Option | Use it to |
| --- | --- |
| `--include_files PATH ...` / `--exclude_files PATH ...` | Keep only your code, or drop noisy libraries. Cannot be combined with each other. |
| `--max_stack_depth N` | Keep the top N levels of the call tree. |
| `--ignore_c_function` | Drop builtins and C calls (`builtins.len`, `time.sleep`). Self time then lands on the caller. |
| `--ignore_frozen` | Drop frozen import machinery. |
| `--min_duration 10ms` | Drop calls shorter than the threshold (`0.3ms`, `13us` also work). Parents keep their full time, so self time of parents is inflated. |
| `--log_sparse` + `@log_sparse` | Record only the functions you decorate. |
| `--log_only` + `@log_only` | Record only the decorated functions and what they call. |

Options that add data and cost more:

- `--log_func_args`, `--log_func_retval`: repr of every argument and return
  value. Large overhead on hot code; use on a narrowed trace.
- `--log_gc`: garbage-collection counters.
- `--log_async`: one thread track per asyncio task (needed to see blocking
  in coroutines).
- `--log_var NAME ...` (instants on assignment), `--log_number NAME ...`
  (counter), `--log_attr NAME ...`, `--log_exception`, `--log_print`.

## Buffer size and overflow

The default `--tracer_entries` is 1,000,000. When the buffer fills, VizTracer
keeps the **newest** events and drops the oldest, and prints
`Circular buffer is full, you lost some early data`. The import reports no
error, so the trace looks complete. Check `json_metadata.viztracer_overflow`
(see [trace-model.md](trace-model.md)).

For a long run, narrow the trace first (`--include_files`, `--min_duration`).
If you still need the whole run, raise the buffer: `--tracer_entries 5000000`.
Roughly one entry is used per recorded event, and memory grows with the buffer size.

## Multiple processes and threads

- Child processes started with `multiprocessing` (fork, spawn, forkserver) or
  `subprocess` are traced and merged into the same output file. Use
  `--ignore_multiprocess` to record only the main process.
- Threads are recorded on their own tracks automatically.
- `viztracer --combine a.json b.json -o all.json` merges reports you recorded
  separately.

## Attaching to a running process

`--attach PID` exists but needs ptrace permission, and often gdb, on the host. Prefer recording the run from the start, or restart the program under
`viztracer` with the same arguments.

## Quiet output in scripts

`--quiet` hides the progress output and the buffer-full warning, so check the
overflow metadata instead of relying on the warning.
