# Recording and options catalog

## Start here

Reproduce the real workload, inputs, environment and arguments. Start with JSON
and defaults; add options when you need less noise or more detail.

```sh
viztracer -o trace.json -- script.py -n 5000
viztracer -o trace.json -m pytest -- tests/test_x.py
viztracer -o trace.json -c "import mypkg; mypkg.main()"
```

Translate `python script.py ...` by dropping `python`. Put `--` before the
script and its arguments, or after the module name and before its arguments.
Otherwise VizTracer can consume the target's flags (including `-o`). This is
especially important for options taking lists. Flags take no value
(`--log_gc`, not `--log_gc=true`), and `--quiet` has no short form.

First choices: `--ignore_c_function`, `--max_stack_depth N`,
`--log_func_args`, and `--log_async`. Choose them for the question, not by
default. Check trace health after recording. For costs and
measurement see [overhead](overhead.md#cost-of-each-option); for using these
events to understand behavior see [debugging](../workflows.md#debug).

## Filtering what is traced

| Option | Effect and when to use |
| --- | --- |
| `--include_files PATH ...` | Record a call only if it and every traced caller are in the named files/directories, so include the entry script. Calls in worker threads, asyncio tasks, pytest tests and library callbacks are dropped, because their stacks start in other files. |
| `--exclude_files PATH ...` | Drop the named files/directories and everything they call, including callbacks into your code. Cannot be combined with include. |
| `--max_stack_depth N` | Keep only the top N stack levels from tracing start; use to limit deep call trees. The entry module consumes a level. |
| `--ignore_c_function` | Drop C/builtin calls (e.g. `builtins.len`); their time remains in the parent. |
| `--ignore_frozen` | Drop frozen functions such as import machinery. |
| `--min_duration 10ms` | Drop short function events. Units include `us` and `ms`; a bare number is microseconds. Parent durations remain inclusive, so filtered children inflate apparent self time. |
| `--log_sparse` | Record individual calls decorated with `@log_sparse`; see selection below. |
| `--log_only` | Record calls inside `@log_only` functions; see selection below. |

Example with two paths: `viztracer --include_files pkg/ app.py -- app.py`.
List options consume words until the next option or `--`; always use the
separator. Filters affect evidence: a missing slice does not mean the call
never happened. On threaded, async or pytest code a file filter can leave
only the main thread's entry frames; shrink those traces with
`--max_stack_depth`, `--min_duration` or a smaller input instead. Filters
shrink the trace, not the run: only
`--ignore_c_function` (on 3.12+) and `--log_sparse` remove hook cost. See
[filter costs](overhead.md#filters-reduce-size-not-overhead).

## Logging extra data

These settings can expose secrets and application data in the trace; store and
share it accordingly. `--log_func_args` logs the `self` of `os.environ` lookups
as the whole environment, values included, and asyncio makes such lookups.
Limit the scope and collect only what is needed.

| Option | Effect and use |
| --- | --- |
| `--log_func_args` | Python call arguments as repr strings in `args.func_args.<name>`. |
| `--log_func_retval` | Return repr in `args.return_value`; an exception exit has no return value. |
| `--log_func_with_objprint` | Use objprint formatting for the above instead of repr; requires objprint. |
| `--log_var REGEX ...` | Log matching assignments as instant events with repr values. |
| `--log_number REGEX ...` | Log matching numeric assignments as counters; non-numeric values become instants. |
| `--log_attr REGEX ...` | Log matching attribute writes as instants. |
| `--log_func_entry REGEX ...` | Add an instant at entry to matching functions. |
| `--log_func_exec REGEX ...` | Put matching functions' assignment steps in `args.exec_steps`. |
| `--log_exception` | Add an instant for each `raise` statement in the traced Python source (script, `-m`, `-c` and imported modules), caught or not. Exceptions raised inside C code, such as `int('x')`, are not logged. |
| `--log_print` | Replace `print` and log its output as instants while tracing; this changes normal print behavior. |
| `--log_gc` | Record each cyclic garbage collection as a `garbage collection` span, with its generation and counts, inside the call that triggered it. |
| `--log_audit REGEX ...` | Log matching Python audit events as instants. With no regex it logs all audit events. |
| `--log_exit` | Include exit-hook code such as `atexit` handlers. |

For example, `viztracer --log_var 'request_id' 'status' -- script.py`.
Quote regexes to prevent shell expansion. Variable, attribute, function-entry,
function-execution and exception logging instruments Python source; it is not a
general native-code probe. See [option costs](overhead.md#cost-of-each-option).

## Selecting code and adding events in Python

Without the CLI, wrap a region in the public API (the context manager saves):

```python
from viztracer import VizTracer

with VizTracer(output_file="trace.json", tracer_entries=2_000_000):
    run_the_slow_part()
```

Do not start another tracer inside a CLI-traced process. Use `get_tracer()`
instead; it can return `None` when no global tracer is registered.

```python
from viztracer import get_tracer

tracer = get_tracer()
if tracer is not None:
    with tracer.log_event("load-config"):
        load_config()
    tracer.log_instant("cache-miss", {"key": key}, scope="t")
    tracer.log_var("queue-size", queue_size)
```

A tracer started mid-run with `start()` (or the context manager) also records
threads that are already running on Python 3.12+; on 3.11 it records only the
calling thread and threads started later.

`log_event` adds a named duration; `log_instant` adds an instant with optional
arguments and thread (`t`), process (`p`), or global (`g`) scope. `log_var`
records numbers as counters and other values as instants (using objprint).
`tracer.add_func_args("key", value)` adds a field to the current function event.
These APIs and the extra logging flags can record sensitive values.

- `@log_sparse` with sparse mode records only the decorated function call, not
  its descendants. Explicitly logged events can still appear. `@log_only`
  with only mode records the function and its
  descendants; `@log_only(depth=N)` limits levels, with the function at level
  1. Each thread traces only calls within its own decorated functions. Only
  mode cannot decorate generator or async functions. The two modes are mutually
  exclusive. With an inline context manager, use
  `@log_sparse(dynamic_tracer_check=True)` or
  `@log_only(dynamic_tracer_check=True)` if the tracer is not registered when
  the function is decorated.
- `@ignore_function` skips a function and calls inside it. It needs a global
  tracer at call time or an explicit `tracer=`. `@trace_and_save`
  traces and saves each decorated call separately; it accepts VizTracer kwargs
  and `output_dir`. Don't layer an independent tracer onto an active CLI tracer.
- For explicit control, `start()`, `stop()`, `save()` and `terminate()` are
  available on a `VizTracer`; `set_afterfork(callback, *args, **kwargs)` sets a
  callback receiving the tracer first after a fork. Constructor kwargs include
  counterparts to many CLI options, `log_func_repr` for custom formatting, `process_name`, `file_info`,
  `register_global` and `verbose`. API `min_duration` is in microseconds.
  The API defaults to `ignore_multiprocess=True`, unlike the CLI.
- Upstream documents `VizCounter` and `VizObject` for attribute-driven events
  and `VizLoggingHandler` for Python logging. These are not exports of the
  top-level API used by this skill; consult the upstream docs if needed.
  Prefer `log_var` for a simple counter.
- `--magic_comment` enables source comments such as
  `# !viztracer: log_instant("checkpoint")`; only use on source you control.

## Concurrency

Threads are traced on separate tracks by default. `--log_async` puts asyncio
tasks on separate tracks so their interleaving is visible. The CLI traces and
merges supported child processes by default; `--ignore_multiprocess` suppresses
child tracing. When using the Python API, explicitly set
`ignore_multiprocess=False` to enable multiprocess support. See
[timeline](timeline.md) for interpreting concurrency.

## Output and buffer

- Use `-o trace.json` or `-o trace.json.gz`. Do not use HTML output; the CLI
  rejects it. `--compress input.json -o output.cvf` creates a compact format
  that the trace processor cannot query; convert back using
  `--decompress output.cvf -o output.json`.
- `--tracer_entries N` sets the circular buffer capacity (default 1,000,000).
  Memory is allocated as events are written, so a large buffer costs nothing
  until it fills. On overflow the oldest entries are lost. Check
  `json_metadata.viztracer_overflow`, especially with `--quiet`, which hides
  the warning. Each call takes about 150 bytes of JSON: 2M calls make a
  300 MB trace that loads in seconds, while 10M make one too large to query
  comfortably. Rather than raising the capacity past 2-3M, narrow the trace
  and record again.
- `--pid_suffix` appends a PID; `--output_dir DIR` directs output there.
  `--unique_output_file` (`-u`) generates a unique filename; it is mutually
  exclusive with `-o`. Both PID suffixes and unique names can be used with an
  output directory.
- `--combine a.json b.json -o merged.json` merges reports; use for separate
  captures on a common clock. `--align_combine a.json b.json -o aligned.json`
  instead aligns starts for side-by-side comparisons, so don't infer true
  cross-run temporal causality. Combining can copy events without validating
  them; check trace health after import.
- `--open` opens the resulting report in a browser. For headless analysis use
  `vizquery`; `vizviewer trace.json` is a human-facing fallback.

## Configuration and advanced collection

A `.viztracerrc` in the current working directory supplies defaults; choose a
file explicitly with `--rcfile PATH`. It is an INI file with a `[default]`
section, option names without leading dashes, boolean values, and whitespace-
separated lists. List entries are split on whitespace, so paths containing
spaces cannot be represented as a single list entry. Explicit command-line
values override configured defaults; there is no negative CLI form to turn off
a configured true boolean. For example:

```ini
[default]
ignore_c_function = yes
log_func_args = true
include_files = pkg/ app.py
tracer_entries = 2000000
```

Audit config files before collecting: they can silently change what is recorded.
`--plugins MODULE ...` loads installed plugins (quote a plugin plus its arguments
as one shell argument); load only trusted plugins, since they run code. `--log_torch`
requires PyTorch and adds supported torch profiler events. `--report_server`
and `--report_endpoint HOST:PORT` support collection across tracer instances;
`VIZTRACER_REPORT_SERVER_ENDPOINT` can supply the endpoint via environment.
These specialized facilities need a suitable environment; consult the upstream
documentation and validate their output before relying on it.

For an already running process, `--attach PID -t SECONDS` injects VizTracer;
Linux, ptrace permission, gdb, and an importable VizTracer in the target are
required. `--attach_installed PID` uses a tracer installed in the target and
its signal handlers; do not use it without those handlers, since its signals can
terminate the process. `--uninstall PID` removes an installed tracer. These
alter a running process: use only with authorization. Prefer recording from
start.
