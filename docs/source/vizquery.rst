Querying Traces with vizquery
=============================

``viztracer`` records, ``vizviewer`` views, and ``vizquery`` queries.
``vizquery`` is a thin passthrough to the bundled
`Perfetto Trace Processor <https://perfetto.dev/docs/analysis/trace-processor>`_,
which loads traces into SQL tables.

Run a Query
-----------

Record a trace, then query its function slices:

.. code-block::

    viztracer -o t.json my_script.py
    vizquery query t.json "SELECT name, dur FROM slice LIMIT 10"
    vizquery query t.json "SELECT count(*) FROM slice" --format csv

``query``, ``server``, ``interactive``, and ``export`` pass through to Perfetto
unchanged, including all arguments and flags. For example:

.. code-block::

    vizquery interactive t.json
    vizquery export sqlite -o trace.sqlite t.json
    vizquery query --help

Keep a Trace Loaded
-------------------

For repeated queries, keep the trace loaded in a named Unix socket session:

.. code-block::

    vizquery server unix --name s --daemonize t.json
    vizquery query --remote s "SELECT name, dur FROM slice LIMIT 10"
    vizquery query --remote s "SELECT count(*) FROM slice" --format csv
    vizquery server kill s

``--daemonize`` is POSIX only.

Other Perfetto Commands
-----------------------

``vizquery perfetto <args>`` runs Perfetto's ``trace_processor <args>``, so any
Perfetto command is available:

.. code-block::

    vizquery perfetto --help
    vizquery perfetto --version

``vizquery --help`` lists the top-level commands. ``vizquery --version`` reports
both the VizTracer and bundled Perfetto versions without running Perfetto or
requiring network access.

Requirements
------------

The first run of a Perfetto command downloads and caches Perfetto's prebuilt
trace processor. This requires network access and ``curl``. Subsequent runs use
the cached binary. On Linux x86_64, the prebuilt binary requires glibc >= 2.34.

``vizquery`` is powered by Perfetto Trace Processor.
