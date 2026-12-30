# Recording and options catalog

Reproduce the real workload, inputs, environment and arguments. Start with
defaults and add options for the question ([costs](overhead.md#cost-of-each-option)).

```sh
viztracer -o trace.json -- script.py -n 5000
viztracer -o trace.json -m pytest -- tests/test_x.py
viztracer -o trace.json -c "import mypkg; mypkg.main()"
```

Put `--` before the script, or after the module name: otherwise VizTracer can
consume the target's flags (including `-o`), and list options consume words
until the next option. Flags take no value (`--log_gc`, not
`--log_gc=true`); `--quiet` has no short form.

## Filtering what is traced

| Option | Effect |
| --- | --- |
| `--include_files PATH ...` | Record only the functions in the named files/directories, wherever they are called from: worker threads, asyncio tasks, pytest and library callbacks included. A C function goes with its caller. |
| `--exclude_files PATH ...` | Skip the functions in the named files/directories; what they call is still recorded if its own file passes. Cannot be combined with include. |
| `--max_stack_depth N` | Keep the top N stack levels from tracing start; the entry module takes a level. |
| `--ignore_c_function` | Drop C/builtin calls (`builtins.len`); their time stays in the parent. |
| `--ignore_frozen` | Drop frozen functions such as import machinery. |
| `--min_duration 10ms` | Drop short calls (`us`, `ms`; a bare number is µs). Parents stay inclusive, so dropped children inflate self time. |
| `--log_sparse` | Record only calls decorated with `@log_sparse` (below). |
| `--log_only` | Record only calls inside `@log_only` functions (below). |

A missing slice under a filter doesn't mean the call never happened. Most
filters shrink the trace, not the run: on 3.12+ file filters and
`--ignore_c_function` remove hooks, `--log_sparse` does everywhere
([why](overhead.md#most-filters-reduce-size-not-overhead)).

## Logging extra data

Logged values can hold secrets: `--log_func_args` logs the `self` of
`os.environ` lookups as the whole environment (asyncio makes such lookups).

| Option | Effect |
| --- | --- |
| `--log_func_args` | Call arguments as repr strings in `args.func_args.<name>`. |
| `--log_func_retval` | Return repr in `args.return_value`; an exception exit has none. |
| `--log_func_with_objprint` | objprint formatting for the above (needs objprint). |
| `--log_var REGEX ...` | Matching assignments as instants with repr values. |
| `--log_number REGEX ...` | Matching numeric assignments as counters. |
| `--log_attr REGEX ...` | Matching attribute writes as instants. |
| `--log_func_entry REGEX ...` | An instant at entry to matching functions. |
| `--log_func_exec REGEX ...` | Matching functions' assignment steps in `args.exec_steps`. |
| `--log_exception` | An instant per Python `raise` in traced source, caught or not; not exceptions raised in C (`int('x')`). |
| `--log_print` | Replaces `print` and logs its output as instants. |
| `--log_gc` | Each garbage collection as a `garbage collection` span (generation, counts) inside the call that triggered it. |
| `--log_audit REGEX ...` | Matching audit events as instants; no regex logs all. |
| `--log_exit` | Include exit hooks such as `atexit` handlers. |

Quote regexes: `viztracer --log_var 'request_id' 'status' -- script.py`. The
variable, attribute, entry, exec and exception options instrument Python
source, not native code.

## The Python API

```python
from viztracer import VizTracer, get_tracer

with VizTracer(output_file="trace.json", tracer_entries=2_000_000):
    run_the_slow_part()

tracer = get_tracer()  # inside a CLI-traced process; None without one
if tracer is not None:
    with tracer.log_event("load-config"):
        load_config()
    tracer.log_instant("cache-miss", {"key": key}, scope="t")
    tracer.log_var("queue-size", queue_size)
```

Don't start another tracer inside a CLI-traced process; use `get_tracer()`.
A tracer started mid-run records threads already running on 3.12+; on 3.11
only the calling thread and later ones. `log_instant` scopes: thread (`t`),
process (`p`), global (`g`); `log_var` records numbers as counters, other
values as instants; `tracer.add_func_args("key", value)` adds a field to the
current call.

- `@log_sparse` records only the decorated call, not its descendants.
  `@log_only` records the function and its descendants (`depth=N` limits
  levels; not for generator or async functions); each thread traces only
  within its own decorated calls. The modes are exclusive. Pass
  `dynamic_tracer_check=True` if the tracer isn't registered at decoration.
- `@ignore_function` skips a function and its calls in the global tracer or
  `tracer=` (with neither, it just runs); `@trace_and_save` saves each decorated call
  separately (VizTracer kwargs plus `output_dir`).
- `start()`, `stop()`, `save()`, `terminate()`, and
  `set_afterfork(callback, *args, **kwargs)` for a callback after fork.
  Kwargs mirror most CLI options, plus `log_func_repr`, `process_name`,
  `file_info`, `register_global`, `verbose`. API `min_duration` is in µs.
- `VizCounter`, `VizObject` and `VizLoggingHandler` are documented upstream
  but not top-level exports; prefer `log_var` for a counter.
- `--magic_comment` enables comments such as
  `# !viztracer: log_instant("checkpoint")`; only on source you control.

## Concurrency

Threads get their own tracks; `--log_async` gives asyncio tasks theirs. The
CLI traces and merges child processes (`--ignore_multiprocess` stops it); the
API needs `ignore_multiprocess=False`. See [timeline](timeline.md).

## Output and buffer

- `-o trace.json` or `.json.gz`; HTML is rejected. `--compress in.json -o
  out.xz` makes an xz file the trace processor can't query (`--decompress`
  converts back).
- `--tracer_entries N` (default 1,000,000) is a circular buffer; memory grows
  with the events written. On overflow the oldest entries are lost. Check
  `json_metadata.viztracer_overflow`, especially with `--quiet`, which hides
  the warning. About 150 bytes of JSON per call: 2M calls is 300 MB and loads
  in seconds, 10M is too large to query comfortably; past 2-3M, narrow the
  trace instead.
- `--pid_suffix`, `--output_dir DIR`, `--unique_output_file` (`-u`, not with
  `-o`).
- `--combine a.json b.json -o merged.json` merges captures on one clock;
  `--align_combine` aligns their starts for side-by-side views (no cross-run
  causality). Check the health of a combined trace.
- `--open` opens the report in a browser; headless, use `vizquery` (a human
  can use `vizviewer trace.json`).

## Configuration and advanced collection

`.viztracerrc` in the working directory (or `--rcfile PATH`) supplies
defaults: INI, a `[default]` section, option names without dashes, boolean
values, whitespace-separated lists (so no paths with spaces). Command-line
values override it, but a configured true boolean can't be turned off.
Audit it before recording.

```ini
[default]
ignore_c_function = yes
include_files = pkg/ app.py
tracer_entries = 2000000
```

`--plugins MODULE ...` loads trusted plugins (quote a plugin and its
arguments as one argument); `--log_torch` adds torch profiler events;
`--report_server`, `--report_endpoint HOST:PORT` (or
`VIZTRACER_REPORT_SERVER_ENDPOINT`) collect across tracer instances. Validate
these before relying on them.

`--attach PID -t SECONDS` injects VizTracer into a running process (Linux,
ptrace permission, gdb, VizTracer importable in the target);
`--attach_installed PID` needs a tracer with its signal handlers installed in
the target (otherwise the signal can kill it); `--uninstall PID` removes it.
These alter a live process: only with authorization; prefer recording from
the start.
