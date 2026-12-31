Command Line Reference
======================

viztracer
---------

.. code-block::

    viztracer [options] script.py [script args]
    viztracer [options] -m module [module args]
    viztracer [options] -c "code" [args]
    viztracer [options] -- script.py [script args]

``python -m viztracer`` is the same command.

* Options go before the script. Without ``--``, an argument after the script that is also a ``viztracer`` option
  is taken by ``viztracer``, so use ``--`` when your script has options of the same name.
* ``--`` ends the options. It's also required after an option that takes a list, marked with ``...`` below.
* The trace is written when the program exits, also when it exits with an exception or ``sys.exit()``.
* The exit code is the one of your program. It's ``1`` if the program succeeded but the trace can't be saved.
* If the output file can't be written, ``viztracer`` fails before it runs the program.

Most options are also arguments of :py:class:`VizTracer` with the same name.

**What to run**

.. list-table::
    :header-rows: 1
    :widths: 35 65

    * - Option
      - Description
    * - ``-m <module>``
      - Run a module, like ``python -m``.
    * - ``-c <code>``
      - Run a string of code, like ``python -c``.
    * - ``--rcfile <file>``
      - Read default options from this file instead of ``.viztracerrc``, see :doc:`basic_usage`.

**Output**

.. list-table::
    :header-rows: 1
    :widths: 35 65

    * - Option
      - Description
    * - ``-o``, ``--output_file <file>``
      - The trace file, ending with ``.json`` or ``.gz``. Default ``result.json``.
    * - ``-u``, ``--unique_output_file``
      - Name the file ``<script>_<date>_<time>_<pid>.json``. Can't be used with ``-o``.
    * - ``--output_dir <dir>``
      - Put the trace file in this directory. Ignored if ``-o`` is an absolute path.
    * - ``--pid_suffix``
      - Add the pid to the file name, like ``result_1234.json``.
    * - ``--open``
      - Open the trace with ``vizviewer`` after saving.
    * - ``--quiet``
      - Only print when it waits for child processes to finish or when trace data is lost.

**What to record**

.. list-table::
    :header-rows: 1
    :widths: 35 65

    * - Option
      - Description
    * - ``--tracer_entries <n>``
      - Size of the circular buffer in events. Default ``1000000``.
    * - ``--min_duration <time>``
      - Only record the calls that take at least this long, like ``0.2ms``. See :doc:`filter`.
    * - ``--max_stack_depth <n>``
      - Only record the calls up to this depth.
    * - ``--include_files <path>...``
      - Only record the functions in these files or directories.
    * - ``--exclude_files <path>...``
      - Don't record the functions in these files or directories.
    * - ``--ignore_c_function``
      - Don't record C functions.
    * - ``--ignore_frozen``
      - Don't record the functions of frozen modules, like the import machinery.
    * - ``--log_sparse``
      - Only record the functions decorated with ``@log_sparse``.
    * - ``--log_only``
      - Only record the functions decorated with ``@log_only`` and what they call.
    * - ``--ignore_multiprocess``
      - Don't trace child processes. See :doc:`concurrency`.
    * - ``--log_async``
      - Show every ``asyncio`` or ``trio`` task as its own thread.
    * - ``--stream_interval <seconds>``
      - Let the traced processes send their trace while they run, see :py:meth:`VizTracer.flush`. Off by default.
    * - ``--report_endpoint <host:port>``
      - Send the trace to a report server instead of writing a file. See :ref:`report_server`.

**Extra logs**, see :doc:`extra_log`

.. list-table::
    :header-rows: 1
    :widths: 35 65

    * - Option
      - Description
    * - ``--log_func_args``
      - Log the arguments of every Python function. Slow.
    * - ``--log_func_retval``
      - Log the return value of every Python function.
    * - ``--log_func_with_objprint``
      - Use ``objprint`` instead of ``repr`` for the two options above.
    * - ``--log_print``
      - Log ``print()`` calls instead of printing.
    * - ``--log_gc``
      - Log every garbage collection as a span.
    * - ``--log_exception``
      - Log the exceptions raised with ``raise``.
    * - ``--log_exit``
      - Also trace the functions that run at exit.
    * - ``--log_var <regex>...``
      - Log assignments to the matching variables.
    * - ``--log_number <regex>...``
      - Log assignments to the matching variables as counters.
    * - ``--log_attr <regex>...``
      - Log assignments to the matching attributes.
    * - ``--log_func_entry <regex>...``
      - Log when the matching functions are called.
    * - ``--log_func_exec <regex>...``
      - Log every assignment in the matching functions.
    * - ``--log_audit [<regex>...]``
      - Log the matching audit events, or all of them without a regex.
    * - ``--magic_comment``
      - Log from ``# !viztracer:`` comments. See :doc:`custom_event_intro`.
    * - ``--log_torch``
      - Log PyTorch native calls and GPU events.
    * - ``--plugins <plugin>...``
      - Use plugins. See :doc:`plugins`.

**Work with trace files**, without running a program. The output is ``-o``, or ``result.json`` by default.

.. list-table::
    :header-rows: 1
    :widths: 35 65

    * - Option
      - Description
    * - ``--combine <file>...``
      - Merge traces into one. Takes ``.json`` files only.
    * - ``--align_combine <file>...``
      - Merge traces and make them start at the same time.
    * - ``--compress <file>``
      - Compress a json trace. The default output is ``result.xz``.
    * - ``--decompress <file>``
      - Decompress a trace made by ``--compress``.

**Collect the traces of other processes**, see :ref:`report_server`

.. list-table::
    :header-rows: 1
    :widths: 35 65

    * - Option
      - Description
    * - ``--report_server [<host:port>]``
      - Run a report server that writes the traces it receives to ``-o``. Without an address, it uses a free port on ``127.0.0.1``.

**Attach to a running process**, Linux only, see :doc:`remote_attach`

.. list-table::
    :header-rows: 1
    :widths: 35 65

    * - Option
      - Description
    * - ``--attach <pid>``
      - Trace a running process. Takes ``-o`` and the options under "What to record".
    * - ``--attach_installed <pid>``
      - Trace a running process that called ``tracer.install()``.
    * - ``-t <seconds>``
      - How long to trace the attached process. Without it, until Ctrl+C.
    * - ``--uninstall <pid>``
      - Remove the tracer from an attached process.

vizviewer
---------

.. code-block::

    vizviewer [options] <trace file or directory>

Serves the trace on ``http://localhost:9001`` and opens it in the browser. It runs until Ctrl+C.
The file is a ``.json`` or ``.gz`` trace. With a directory, it lists the traces in it.

.. list-table::
    :header-rows: 1
    :widths: 35 65

    * - Option
      - Description
    * - ``-p``, ``--port <port>``
      - The port to serve on. Default ``9001``.
    * - ``--host <address>``
      - The address to listen on. Default ``127.0.0.1``. ``0.0.0.0`` lets other machines read the trace.
    * - ``-s``, ``--server_only``
      - Don't open the browser.
    * - ``--once``
      - Exit after the trace is loaded once.
    * - ``--timeout <seconds>``
      - With ``--once``, exit if the trace is not loaded in this time. Default ``10``.
    * - ``--use_external_processor``
      - Load the trace outside of the browser, for a very large trace. Serves on port ``10000``.
        Can't be used with ``--once`` or a directory.

vizquery
--------

.. code-block::

    vizquery query <trace file> "<SQL>"

See :doc:`vizquery`.

vizcloud
--------

.. code-block::

    vizcloud upload <trace file>

See :doc:`vizcloud`.
