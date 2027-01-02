Migrating from 1.x to 2.0
=========================

VizTracer 2.0 removes some features, makes the tracer stricter about how it's used, and changes
how multi-process tracing works. This page lists what you need to change when you upgrade from 1.x.

If you only run ``viztracer my_script.py`` and open the result with ``vizviewer``, you probably
don't need to change anything, unless you save HTML reports or view the trace from another machine.

Installation
------------

* Python 3.10 is not supported anymore. VizTracer 2.0 works with Python 3.11 to 3.15.
* The free-threaded build of 3.13 (``3.13t``) is not supported anymore. Use 3.14t or later.
* There are no wheels for Intel Macs anymore. The macOS wheels need Apple Silicon and macOS 14+.
* There are wheels for Windows ARM64 now, for Python 3.12+.
* The ``viztracer[full]`` extra is removed. VizTracer doesn't use ``orjson`` anymore, it writes
  the report in C, so install ``viztracer`` only.

Removed Features
----------------

HTML reports
~~~~~~~~~~~~

VizTracer can't save a standalone HTML report anymore. ``-o result.html`` and
``tracer.save("result.html")`` fail with ``Only json and gz are supported``. Save a ``.json`` or
``.json.gz`` report and open it with ``vizviewer``.

.. code-block::

    # 1.x
    viztracer -o result.html my_script.py

    # 2.0
    viztracer -o result.json my_script.py
    vizviewer result.json

``vizviewer`` can't open the HTML reports saved by 1.x either, and it doesn't list them in a directory.
You can still open these files directly in your browser.

The ``--flamegraph`` option of ``vizviewer`` is removed too. Select the slices in the UI and use
"Slice Flamegraph" instead.

Options of the report
~~~~~~~~~~~~~~~~~~~~~

These arguments of ``VizTracer`` and options of ``viztracer`` are removed. There is only one way to write a
report now, and it does what they were for. Just delete them.

==============================  ================================
``VizTracer`` argument          ``viztracer`` option
==============================  ================================
``minimize_memory``             ``--minimize_memory``
``dump_raw``                    ``--dump_raw``
``sanitize_function_name``      ``--sanitize_function_name``
\                               ``--file_info``
\                               ``--log_subprocess``
\                               ``--log_multiprocess``
==============================  ================================

``VizTracer`` raises ``TypeError`` for a removed argument, and ``viztracer`` exits with an error that
names the removed option. In ``.viztracerrc`` they are ignored.

Magic comments
~~~~~~~~~~~~~~

``--magic_comment`` is removed. ``# !viztracer:`` comments in your code do nothing now. Use ``--log_var``,
``--log_number`` or ``--log_attr`` to log a variable without changing your code, or log from the code:

.. code-block:: python

    # 1.x
    a = 3  # !viztracer: log if a == 3

    # 2.0
    from viztracer import get_tracer

    a = 3
    if tracer := get_tracer():
        tracer.log_var("a", a, cond=a == 3)

See :doc:`custom_event_intro`.

The cvf format
~~~~~~~~~~~~~~

``--compress`` writes an LZMA (``.xz``) file now, and ``--decompress`` only reads these files.
The default output file of ``--compress`` is ``result.xz`` instead of ``result.cvf``.

VizTracer 2.0 can't read the ``.cvf`` files of 1.x. Decompress them with 1.x before you upgrade.

Remote attach on macOS
~~~~~~~~~~~~~~~~~~~~~~

``--attach``, ``--attach_installed``, ``--uninstall`` and ``VizTracer.install()`` only work on Linux now.

Internal methods
~~~~~~~~~~~~~~~~

These methods were not documented, but you may have used them.

* ``VizTracer.load()`` is removed. Use ``save()`` and read the report.
* ``VizTracer.dump(filename)`` is now ``dump(f, pid, process_name)``, which writes the events to a
  binary file object without the surrounding JSON. Use ``save()`` to write a report.
* ``VizTracer.setpid()`` and ``VizTracer.label_file_to_write()`` are removed.
* The ``viztracer.report_builder`` and ``viztracer.vcompressor`` modules are removed. Use
  ``viztracer --combine`` to combine reports.

VizTracer
---------

Arguments are keyword-only
~~~~~~~~~~~~~~~~~~~~~~~~~~

Only ``tracer_entries`` can be passed by position.

.. code-block:: python

    # 1.x
    tracer = VizTracer(1000000, 0, 10)

    # 2.0
    tracer = VizTracer(1000000, verbose=0, max_stack_depth=10)

``tracer_entries`` has to be positive, ``VizTracer`` raises ``ValueError`` for zero or a negative number.

save() stops the tracer
~~~~~~~~~~~~~~~~~~~~~~~

In 1.x, ``save()`` on a running tracer stopped it, saved the report, and started it again. In 2.0, it
stays stopped. Call ``start()`` again if you want to keep tracing.

.. code-block:: python

    tracer.start()
    do_something()
    tracer.save("first.json")
    tracer.start()  # needed in 2.0
    do_something_else()
    tracer.save("second.json")

A tracer that sends its data to a report server, like one with ``ignore_multiprocess=False``, is the
exception, it starts again after saving.

``save()`` doesn't keep the events in ``tracer.data`` anymore, they are written to the file directly.

* ``tracer.data`` is not set by ``save()``. Read the report instead. ``parse()`` still sets it, but it's
  only kept for compatibility and we don't recommend it.
* ``parse()`` doesn't change what's saved. ``save()`` ignores the changes you make to ``tracer.data``.
  The events also stay in the buffer, call ``clear()`` after ``parse()`` if you don't want them in the
  next trace.
* A second ``save()`` of a stopped tracer wrote the same events again in 1.x. In 2.0 it prints a
  warning and doesn't write the file. If you need the same trace in two files, copy the file.

``save()`` only takes a path now. In 1.x you could pass a file object like ``io.StringIO()``, in 2.0
it raises ``ValueError``. It also doesn't print the number of entries and the ``vizviewer`` command
for a single process anymore, only a warning when the buffer was full.

``fork_save()`` stops the tracer too, and the tracer stays stopped in the parent process.

pid_suffix
~~~~~~~~~~

``pid_suffix`` only applies to the ``output_file`` of the tracer now. A file name that you pass to
``save()`` is used as it is.

.. code-block:: python

    tracer = VizTracer(pid_suffix=True)
    tracer.save("worker.json")
    # 1.x: worker_<pid>.json
    # 2.0: worker.json

If several processes save with the same explicit name, add the pid yourself. For a ``.json.gz``
file, the pid is now before the extensions, ``result_<pid>.json.gz``.

The tracer has to be stopped to clear it
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``clear()`` raises ``RuntimeError`` on a running tracer, call ``stop()`` first. ``parse()`` and
``save()`` stop the tracer for you.

The settings of what to record, like ``max_stack_depth`` or ``log_func_args``, can't be changed while
tracing either. Stop the tracer, change them and start it again.

The methods that log events need a started tracer as well. ``add_raw()`` and ``with tracer.log_event()``
recorded an event on a stopped tracer in 1.x, in 2.0 they do nothing until ``start()``.

Only one tracer at a time
~~~~~~~~~~~~~~~~~~~~~~~~~

In 1.x, starting a second tracer printed a warning and took over the tracing. In 2.0, ``start()`` raises
``RuntimeError`` if another tracer is tracing in the process. Stop the first one, or log to it.

Creating a ``VizTracer`` still registers it as the global tracer, so get the running tracer with
``viztracer.get_tracer()`` before you create another one, or create the other one with
``register_global=False``.

``with VizTracer()`` also unregisters the global tracer when it exits. In 1.x, ``get_tracer()`` still
returned that tracer after the block.

The methods that control the tracer, like ``start()``, ``stop()``, ``save()`` and ``clear()``, also raise
``RuntimeError`` when two threads call them at the same time, or when they are called from code that the
tracer runs, like the ``__repr__`` of an argument with ``log_func_args`` or the ``__del__`` of a logged object. See
:ref:`tracer_threads` for details.

pause() and resume() work on the current thread
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

On Python 3.12+, ``pause()`` only pauses the tracing of the thread that calls it, the other threads
are still traced. In 1.x it paused all of them. ``@ignore_function`` uses ``pause()``, so it only
ignores the calls in its own thread too, which is what you would expect.

``pause()`` returns whether it paused the tracing. If you pair ``pause()`` and ``resume()`` yourself, only
call ``resume()`` when ``pause()`` returned ``True``, so nested pauses work.

log_sparse
~~~~~~~~~~

You need to start the tracer for ``@log_sparse`` to log now, like in any other mode. In 1.x, an
inline tracer with ``log_sparse=True`` logged the decorated functions without ``start()``, and
``start()`` made it trace everything.

.. code-block:: python

    tracer = VizTracer(log_sparse=True)

    @log_sparse
    def function_with_log_sparse():
        ...

    tracer.start()  # needed in 2.0
    function_with_log_sparse()
    tracer.save()

``with VizTracer(log_sparse=True):`` and ``viztracer --log_sparse`` start the tracer for you, so you
don't need to change them.

``@log_sparse(stack_depth=...)`` doesn't trace the calls in the function anymore. A positive
``stack_depth`` emits a ``FutureWarning`` and only logs the function itself, like ``@log_sparse``.
To trace the function and what it calls, use the new ``@log_only`` with ``--log_only``.

.. code-block:: python

    # 1.x, with viztracer --log_sparse
    @log_sparse(stack_depth=5)
    def function_you_want_to_trace():
        ...

    # 2.0, with viztracer --log_only
    @log_only(depth=5)
    def function_you_want_to_trace():
        ...

Unlike ``stack_depth``, ``@log_only`` functions can be nested. ``@log_only`` only works on regular
functions, it raises ``TypeError`` when it decorates a generator or an ``async`` function.
See :doc:`filter` for details.

include_files and exclude_files
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Only the functions in the filtered out files are skipped now. In 1.x, everything that a skipped
function called was skipped too. In 2.0, what it calls is still recorded if its own file passes
the filter.

.. code-block:: python

    # lib.py
    def call(callback):
        return callback()

    # my_script.py
    tracer = VizTracer(exclude_files=["./lib.py"])
    tracer.start()
    lib.call(my_function)
    # 1.x: neither call() nor my_function() is recorded
    # 2.0: call() is skipped, my_function() is recorded

So ``include_files=["./src"]`` records the functions in ``./src`` even when a library calls them,
and ``exclude_files`` doesn't hide your code that an excluded library calls back. You may get
more events than before. If you used ``exclude_files`` to cut a whole subtree, use
``@ignore_function`` on the function instead. The skipped functions don't count for
``max_stack_depth`` anymore either.

The paths are also converted to absolute paths when the tracer is created, and a folder only
matches the files under it. In 1.x, ``include_files=["pkg"]`` also matched ``pkgextra/a.py`` when
``pkg`` was a folder. If you relied on that, list every folder.

A path is a folder if it ends with a path separator, or if it's an existing folder when the tracer
is created.

Other changes
~~~~~~~~~~~~~

* ``run()`` runs the command in the namespace of ``__main__`` instead of the one of VizTracer, and it
  saves the report when the command raises.
* ``add_variable(name, var, event="counter")`` logs a non-number as an instant event instead of
  raising ``ValueError``.
* ``log_gc`` logs each garbage collection as a span named ``garbage collection`` in the category
  ``GC``, with ``generation``, ``collected`` and ``uncollectable`` in its ``args``. In 1.x it was a
  counter event.
* The ``min_duration`` attribute of the tracer is in ``us``, like the argument. In 1.x, reading it
  back gave ``ns``.
* ``@trace_and_save`` saves the trace when the function raises.
* ``register_exit()`` keeps the ``SIGTERM`` handler that you set before, it only replaces the
  default action. In 1.x it always replaced your handler.
* ``terminate()``, which ``with VizTracer()`` calls on exit, also undoes ``register_exit()``.

Report Format
-------------

If you read the JSON report with your own tools, the keys other than ``traceEvents`` moved.
All the data of VizTracer is in the top-level ``metadata`` now. ``tracer.data`` has the same layout
after ``parse()``, with the version, the overflow flag and the sync marker.

=================================================  ==================================================
1.x                                                2.0
=================================================  ==================================================
``viztracer_metadata.version``                     ``metadata.viztracer_version``
``viztracer_metadata.overflow``                    ``metadata.viztracer_overflow``
``viztracer_metadata.sync_marker``                 ``metadata.viztracer_sync_marker``
``viztracer_metadata.baseTimeNanoseconds``         ``metadata.viztracer_base_time_ns``
``file_info``                                      ``metadata.viztracer_file_info``
=================================================  ==================================================

The events changed a little too:

* The ``cat`` of an event is always upper case, like ``FEE`` and ``INSTANT``. The ``viztracer`` command
  of 1.x wrote ``fee`` and ``instant``.
* An instant event without arguments has ``"args": null``.
* Each process has a ``process_sort_index`` metadata event.

The ``.json`` and ``.json.gz`` reports of 1.x can still be opened by the ``vizviewer`` of 2.0, but the
source code is not shown for them.

``viztracer --combine`` copies the events of the 2.0 reports instead of parsing them, so it doesn't
validate them. It still takes the reports of 1.x, but it doesn't read their ``viztracer_metadata``
and ``file_info``, so ``--align_combine`` ignores their sync markers. Combine the old reports with 1.x.
The output file can't be one of the input files.

Plugins
-------

The handler of the ``handle_data`` action doesn't get the recorded events anymore. For ``pre-save``,
``data`` starts as ``{"traceEvents": [], "metadata": {}}``. The events that you append and the metadata
keys that you set are added to the report.

.. code-block:: python

    def handler(data):
        # 1.x: data["traceEvents"] had all the events, and you could change them
        # 2.0: data["traceEvents"] is empty, you can only add events
        data["traceEvents"].append(my_event)
        data["metadata"]["my_plugin_version"] = "1.0"

A ``pre-save`` handler that reads, rewrites or deletes the recorded events won't work with 2.0.

viztracer Command
-----------------

The program runs like it does with python
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

* ``sys.path[0]`` is what ``python`` sets it to: the absolute path of the folder of the script, the
  current folder for ``-m``, and ``""`` for ``-c``. The entry of ``viztracer`` itself is not in
  ``sys.path`` anymore.
* ``__file__`` is not set for ``-c``.

Options that change the source code
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

``--log_var``, ``--log_number``, ``--log_attr``, ``--log_func_entry`` and
``--log_func_exec`` only worked when ``viztracer`` ran a script in 1.x, for
the script and the modules that it imported without a bytecode cache. They now apply to every module
that is compiled while tracing, including the libraries that your program imports, with ``-m`` and
``-c``, and in the child processes.

* VizTracer skips the bytecode cache while they are on, so the modules that were skipped because
  they were cached are changed too. You may get more events than before, use a more specific regex
  if a name matches in other modules. Imports are also slower.
* ``--log_number`` logs a non-numeric value as an instant event instead of raising an exception.
* ``--attach`` fails with these options and with ``--log_exit``, because the program already started.

Log exceptions
~~~~~~~~~~~~~~

``--log_exception`` doesn't change the source code anymore, and it needs Python 3.12+. It also works with
``--attach`` and ``VizTracer(log_exception=True)``.

* The events are named ``Exception - ValueError('x')``, without the source code of the ``raise`` statement.
* A bare ``raise`` is not logged anymore.
* Only the exceptions raised in the functions that are traced are logged, so the filters apply to them,
  except ``--min_duration``.
* A failed ``assert`` is logged too.

Config file
~~~~~~~~~~~

A boolean option in ``.viztracerrc`` follows its value now. In 1.x, any value turned the option on,
so ``log_print = False`` enabled ``--log_print``. In 2.0, ``True``, ``yes``, ``on`` and ``1`` turn it on,
``False``, ``no``, ``off`` and ``0`` leave it off, and anything else is an error. Check that your config
file doesn't have a ``False`` that you rely on.

Errors and exit code
~~~~~~~~~~~~~~~~~~~~

* ``viztracer`` checks the output file before it runs your program. If the file can't be written,
  it exits with an error right away, instead of failing after the program finished.
* ``viztracer`` exits with code 1 when it can't save the trace, unless your program already failed.
  In 1.x it printed a traceback and exited with 0. A child process that can't send its data keeps
  its own exit code.
* ``--min_duration`` only takes a number with an optional unit, like ``0.3ms`` or ``13us``. Values
  like ``1e3`` are rejected.

SIGTERM
~~~~~~~

In 1.x, ``viztracer`` turned ``SIGTERM`` into ``sys.exit(0)``, so the program exited with code 0 and
ran its ``atexit`` callbacks. In 2.0, VizTracer saves the trace and then terminates the process by
``SIGTERM``, like an untraced program. The exit status says that the process was killed by ``SIGTERM``
(143 in a shell on Linux and macOS), and the ``atexit`` callbacks don't run.

The main process still raises ``SystemExit`` first when it traces child processes, which is the
default, so ``finally`` blocks and context managers run and can stop the child processes. With
``--ignore_multiprocess``, and in the traced child processes, the trace is saved in the signal
handler and the process terminates right away, without running ``finally`` blocks.

If your program sets its own ``SIGTERM`` handler or ignores the signal, VizTracer keeps it.
See :py:meth:`VizTracer.register_exit` for details.

Multi Process
-------------

The child processes don't write temporary files for the main process anymore. VizTracer starts a
report server in a separate process, and every traced process sends its data to it with a TCP
connection on ``127.0.0.1``. You use it the same way, but notice that:

* The loopback network has to work. A child process that can't connect to the report server
  prints a message to stderr and runs without tracing.
* The report server keeps the data of each process in a temporary file next to the output file until
  it writes the trace, instead of the system temporary folder. The folder of the output file needs
  the space for it.
* The child processes get the address from ``--report_endpoint``, or from the environment variable
  ``VIZTRACER_REPORT_SERVER_ENDPOINT``.

Inline ``VizTracer`` can trace child processes too now, with ``ignore_multiprocess=False``. It's ``True`` by
default, so an inline tracer works like before.

.. code-block:: python

    if __name__ == "__main__":
        with VizTracer(ignore_multiprocess=False):
            with multiprocessing.Pool(4) as pool:
                pool.map(work, range(10))

See :doc:`concurrency` for details.

vizviewer
---------

``vizviewer`` listened on all the interfaces in 1.x. In 2.0 it only listens on ``127.0.0.1``, and
only accepts the requests to ``localhost``, ``127.0.0.1`` or ``[::1]``, because the trace has your
source code in it.

If you open the trace from another machine, or from outside of a Docker container, forward the port
with ssh, or listen on the address explicitly. For a directory, forward the ports of the traces
as well, see :doc:`basic_usage`.

.. code-block::

    # 1.x
    vizviewer --server_only result.json

    # 2.0, anyone who can reach the address can read the trace
    vizviewer --server_only --host 0.0.0.0 result.json

In directory mode, ``vizviewer`` only serves the files inside the directory, and a link out of it
is not followed.

New Features
------------

You don't need these to migrate, but they are new in 2.0:

* ``vizquery`` queries a trace with SQL using the Perfetto trace processor. See :doc:`vizquery`.
* ``vizcloud`` uploads a trace to `viztracer.dev <https://viztracer.dev>`_ and shares it with a link.
  It only takes the traces of 2.0. See :doc:`vizcloud`.
* ``@log_only`` and ``--log_only`` trace only the selected functions and what they call. See :doc:`filter`.
* ``ignore_multiprocess=False`` makes inline ``VizTracer`` trace child processes. See :doc:`concurrency`.
* ``vizviewer --host`` chooses the address to listen on.
* VizTracer ships ``py.typed``, so type checkers use its type annotations.
