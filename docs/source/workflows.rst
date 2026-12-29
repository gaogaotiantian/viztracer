Common Workflows
================

Short recipes for the common tasks. Each one links to the page with the details.

Find What Is Slow
-----------------

.. code-block::

    viztracer -o result.json my_script.py
    vizviewer result.json

In the viewer, zoom in with ``W`` and look for the wide slices. Click a slice to see its duration and source code.
Select a range of slices and choose "Slice Flamegraph" for a summary.

Without a browser, or from an AI agent, ask the trace instead:

.. code-block::

    vizquery query result.json "
        SELECT name, count(*) AS calls, sum(dur) / 1e6 AS total_ms, max(dur) / 1e6 AS max_ms
        FROM slice GROUP BY name ORDER BY total_ms DESC LIMIT 20"

See :doc:`vizquery` for more queries.

Trace Only a Part of the Program
--------------------------------

Wrap the part in your code. Nothing else is recorded.

.. code-block:: python

    from viztracer import VizTracer

    with VizTracer(output_file="part.json"):
        the_part_you_care_about()

To keep the ``viztracer`` command and trace only some functions and what they call,
decorate them with ``@log_only`` and run with ``--log_only``. See :doc:`filter`.

.. code-block:: python

    from viztracer import log_only

    @log_only
    def the_part_you_care_about():
        ...

.. code-block::

    viztracer --log_only my_script.py

The Trace Is Too Large or Lost Its Beginning
--------------------------------------------

If VizTracer warns that the circular buffer is full, the oldest events are gone.
Record less, or make the buffer larger. Try these in order:

.. code-block::

    # Skip C functions like len() and list.append(), usually the biggest win
    viztracer --ignore_c_function my_script.py

    # Skip the calls that are too short to matter
    viztracer --min_duration 0.1ms my_script.py

    # Only the top levels of the call stack
    viztracer --max_stack_depth 10 my_script.py

    # Only your own code
    viztracer --include_files ./src -- my_script.py

    # A larger buffer, which takes more RAM
    viztracer --tracer_entries 10000000 my_script.py

``--ignore_c_function`` and ``--max_stack_depth`` also make tracing faster. See :doc:`filter`.

See the Values, Not Only the Timing
-----------------------------------

.. code-block::

    # Arguments and return value of every function, slow
    viztracer --log_func_args --log_func_retval my_script.py

    # Every assignment to variables named "total" or matching "count_.*"
    viztracer --log_var total "count_.*" -- my_script.py

    # print() calls and raised exceptions on the timeline
    viztracer --log_print --log_exception my_script.py

None of these need a change in your code. See :doc:`extra_log`.
To log your own events from the code, see :doc:`custom_event_intro`.

Trace a Program With Multiple Processes
---------------------------------------

The ``viztracer`` command traces the child processes started with ``subprocess``, ``multiprocessing``,
``concurrent.futures`` and ``os.fork()``, and puts everything in one trace:

.. code-block::

    viztracer my_multiprocess_script.py

Inline, ask for it:

.. code-block:: python

    with VizTracer(ignore_multiprocess=False):
        ...

For ``asyncio``, add ``--log_async`` to see each task on its own row. See :doc:`concurrency`.

Trace Processes That Don't Start Each Other
-------------------------------------------

For example a server and a client that you start in two terminals. Run a report server, and give its address to both:

.. code-block::

    # terminal 1, prints the address
    viztracer --report_server 127.0.0.1:9123 -o result.json

    # terminal 2
    viztracer --report_endpoint 127.0.0.1:9123 server.py

    # terminal 3
    viztracer --report_endpoint 127.0.0.1:9123 client.py

``result.json`` is written when the programs finished. See :ref:`report_server`.

Trace a Process That Is Already Running
---------------------------------------

On Linux, with ``gdb`` installed and ``viztracer`` importable in that process:

.. code-block::

    # Trace process 12345 for 10 seconds
    viztracer --attach 12345 -t 10 -o result.json

See :doc:`remote_attach`.

Trace a Long-Running Service
----------------------------

Tracing a service from start to end only keeps the most recent events. Save a trace per request or per job instead:

.. code-block:: python

    from viztracer import trace_and_save

    @trace_and_save(output_dir="./traces")
    def handle_request(request):
        ...

Every call writes a new file to ``./traces``, which you can browse with ``vizviewer ./traces``. See :doc:`decorator`.

Compare Two Runs
----------------

.. code-block::

    viztracer -o before.json my_script.py
    # change the code
    viztracer -o after.json my_script.py
    viztracer --align_combine before.json after.json -o compare.json
    vizviewer compare.json

The two runs are shown as two processes that start at the same time.

Share a Trace With Someone
--------------------------

.. code-block::

    vizcloud auth login
    # Leave out the source code and anonymize the paths, then print a public link
    vizcloud upload result.json --scrub --share

Anyone who has the link can view and download the trace. See :doc:`vizcloud`.
