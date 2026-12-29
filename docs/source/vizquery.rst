Querying Traces with vizquery
=============================

``vizquery`` runs SQL on a trace file. It's a thin wrapper of the bundled
`Perfetto Trace Processor <https://perfetto.dev/docs/analysis/trace-processor>`_,
so everything in Perfetto's documentation applies.

Run a Query
-----------

.. code-block::

    viztracer -o t.json my_script.py
    vizquery query t.json "SELECT name, dur FROM slice ORDER BY dur DESC LIMIT 10"

The output is CSV, or a markdown table when an AI agent runs it. Choose with ``--format csv`` or ``--format markdown``.

What VizTracer records ends up in these tables:

.. list-table::
    :header-rows: 1
    :widths: 20 80

    * - Table
      - Content
    * - ``slice``
      - One row per function call or duration event. ``name`` is ``function (file:line)`` for Python functions
        and the qualified name like ``builtins.len`` for C functions. ``ts`` and ``dur`` are in nanoseconds.
        ``depth`` and ``parent_id`` give the call stack. Instant events are slices with a ``dur`` of 0.
    * - ``args``
      - Extra data of a slice, joined by ``arg_set_id``. With ``--log_func_args`` and ``--log_func_retval``,
        the keys are ``args.func_args.<argument name>`` and ``args.return_value``.
    * - ``counter``, ``counter_track``
      - Counter events, like the ones of ``--log_number``.
    * - ``thread``, ``process``
      - The threads and processes. A slice finds its thread through ``thread_track``.

Useful Queries
--------------

The functions that take the most time in total:

.. code-block:: sql

    SELECT name, count(*) AS calls, sum(dur) / 1e6 AS total_ms, max(dur) / 1e6 AS max_ms
    FROM slice
    GROUP BY name
    ORDER BY total_ms DESC
    LIMIT 20

The slowest calls, and the thread and process they ran in:

.. code-block:: sql

    SELECT s.name, s.dur / 1e6 AS ms, t.name AS thread, p.pid
    FROM slice s
    JOIN thread_track tt ON s.track_id = tt.id
    JOIN thread t USING (utid)
    JOIN process p USING (upid)
    ORDER BY s.dur DESC
    LIMIT 20

The arguments and return value of the calls of a function, recorded with
``--log_func_args --log_func_retval``:

.. code-block:: sql

    SELECT s.id, s.dur, a.key, a.display_value
    FROM slice s
    JOIN args a USING (arg_set_id)
    WHERE s.name LIKE 'my_function %'

The direct children of a call, to see where its time went:

.. code-block:: sql

    SELECT name, dur / 1e6 AS ms FROM slice WHERE parent_id = 42 ORDER BY dur DESC

Keep a Trace Loaded
-------------------

Loading a large trace takes time. For repeated queries, keep it loaded in a named session:

.. code-block::

    vizquery server unix --name s --daemonize t.json
    vizquery query --remote s "SELECT count(*) FROM slice"
    vizquery query --remote s "SELECT name, dur FROM slice LIMIT 10"
    vizquery server kill s

This uses a Unix socket and ``--daemonize``, so it's POSIX only.

Commands
--------

.. list-table::
    :header-rows: 1
    :widths: 35 65

    * - Command
      - What it does
    * - ``vizquery query <trace> "<SQL>"``
      - Run SQL and print the result. ``-f <file>`` reads the SQL from a file.
    * - ``vizquery interactive <trace>``
      - Open a SQL shell.
    * - ``vizquery server ...``
      - Keep a trace loaded, see above.
    * - ``vizquery export sqlite -o <out> <trace>``
      - Export the tables to a SQLite database.
    * - ``vizquery perfetto <args>``
      - Run Perfetto's ``trace_processor <args>``, for anything else.
    * - ``vizquery --version``
      - Print the VizTracer and the bundled Perfetto versions.

The first four pass all their arguments to Perfetto unchanged. Use ``--help`` on any of them
for the full list of flags, for example ``vizquery query --help``.

Requirements
------------

The first run downloads Perfetto's prebuilt trace processor and caches it, which needs
network access and ``curl``. On Linux x86_64, the binary needs glibc >= 2.34.
``vizquery --help`` and ``vizquery --version`` work without it.
