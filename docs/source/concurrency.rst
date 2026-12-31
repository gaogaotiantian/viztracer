Concurrency
===========

VizTracer traces threads, ``asyncio`` tasks and child processes, and puts them in one trace.

.. list-table::
    :header-rows: 1
    :widths: 40 30 30

    * -
      - ``viztracer`` command
      - Inline ``VizTracer``
    * - ``threading``
      - yes
      - yes
    * - ``asyncio``
      - yes, clearer with ``--log_async``
      - yes, clearer with ``log_async=True``
    * - ``subprocess``, ``multiprocessing``, ``concurrent.futures``, ``os.fork()``, ``loky``
      - yes
      - with ``ignore_multiprocess=False``
    * - Python started by a shell script or a native program
      - yes, see :ref:`below <startup_hook>`
      - with ``ignore_multiprocess=False``

asyncio
-------

``asyncio`` code is traced like any other code, but all the tasks run in one thread, so their calls
are mixed together in the trace. ``--log_async`` shows every task as its own "thread" instead. It works for ``trio`` tasks too.

.. code-block::

    viztracer --log_async my_script.py

.. code-block:: python

    tracer = VizTracer(log_async=True)

Multi Thread
------------

On Python 3.12+, all the threads are traced. You don't need to do anything.

On Python 3.11, the threads of the ``threading`` module are traced if they start after the tracer does.
For a thread that starts earlier or is not created by ``threading``, like a PyQt thread,
call ``enable_thread_tracing()`` in that thread:

.. code-block:: python

    from viztracer import get_tracer

    class YourThread:
        def run(self):
            get_tracer().enable_thread_tracing()

Multi Process
-------------

.. code-block::

    viztracer my_script_using_multiprocess.py

``viztracer`` traces the child processes too and waits for them to finish before it writes the trace.
Press Ctrl+C to stop waiting. To trace only the main process, use ``--ignore_multiprocess``.

An inline tracer only traces its own process by default. Pass ``ignore_multiprocess=False`` to trace
the child processes that start while it's tracing:

.. code-block:: python

    with VizTracer(ignore_multiprocess=False):
        with multiprocessing.Pool(4) as pool:
            pool.map(work, range(10))

The child processes are traced with the same options as the main process.

subprocess
----------

Child processes that run Python are traced, for example ``subprocess.run(["python", "script.py"])``,
``subprocess.run("python script.py", shell=True)`` and console scripts.

.. _startup_hook:

other ways to start Python
--------------------------

Python processes that are started in other ways are traced too, for example with ``os.system()``, by a shell script
or by a native program or library.

VizTracer installs a startup hook for this, ``viztracer.pth`` and ``viztracer.start`` in ``site-packages``.
Python runs it whenever it starts. It does nothing unless the environment variable ``VIZTRACER_CHILD_KWARGS`` is set,
which VizTracer does while it traces child processes.

These processes are not traced:

* A process that doesn't inherit the environment variable, for example because it's started with its own environment
  or by a daemon that was already running.
* A process whose Python doesn't have VizTracer installed, or runs with ``-S``, ``-E`` or ``-I``.

Use a `Report Server`_ or `generic multi process support`_ for them.

In a process that only the hook traces, the options that change the source code, like ``--log_var``, work for the
modules it imports but not for its main script.

Some of these processes only exit after the main process does. When only processes traced by the hook are left, the main
process waits for them for 5 seconds. Then it exits, and the report is saved in the background when they have exited.
If the report is saved while the program is still running, for example with ``tracer.save()``, they are left out of it instead.

multiprocessing and concurrent.futures
--------------------------------------

All the start methods are supported: ``fork``, ``spawn`` and ``forkserver``.

On Windows, ``multiprocessing.Pool`` is not supported, because its workers are killed before they can save the trace.

To change the settings of the tracer in the child processes, see :py:meth:`VizTracer.set_afterfork`.

os.fork()
---------

The forked process is traced. If it calls one of the ``os.exec*()`` functions, the trace is saved before the new program starts.
If the new program runs Python, it's traced too.

When the main process calls ``os.exec*()``, the new program is not traced, unless the process reports to a
`Report Server`_ that is still running.

loky
----

``loky>=3.0.0`` works out of the box.

Save on SIGTERM
---------------

``viztracer`` and the child processes it traces save the trace when they get ``SIGTERM``.
The process is then terminated by the signal like it is without VizTracer.

An inline tracer doesn't touch your signal handlers. Call ``tracer.register_exit()`` to save the trace
when the process exits or gets ``SIGTERM``.

.. _generic_multi_process:

generic multi process support
-----------------------------

When you start processes in a way that VizTracer doesn't know, you can connect them yourself.

The main process has to run with ``viztracer`` or an inline ``VizTracer(ignore_multiprocess=False)``.
Pass ``get_tracer().init_kwargs`` to your child process. It's a ``dict`` that works with ``pickle`` and ``json``.

In the child process:

.. code-block:: python

    from viztracer import VizTracer

    # init_kwargs is the dict from the main process
    tracer = VizTracer(**init_kwargs)
    tracer.register_exit()
    tracer.start()

The trace of the child process is sent to the main process when the child exits, and ends up in the same file.

.. _report_server:

Report Server
-------------

To put processes that don't start each other in one trace, for example a server and its clients that you
start by hand, run a report server. It collects the traces that the processes send and writes one file.

Start the server first. It prints the address it listens on:

.. code-block::

    viztracer --report_server -o result.json
    # Report server started at 127.0.0.1:48135

Without an address, it picks a free port on ``127.0.0.1``. To choose it, use ``--report_server 127.0.0.1:9123``.

Then run every program with that address, in one of these ways:

.. code-block::

    # with an option
    viztracer --report_endpoint 127.0.0.1:48135 server.py

    # with an environment variable
    VIZTRACER_REPORT_SERVER_ENDPOINT=127.0.0.1:48135 viztracer client.py

.. code-block:: python

    # inline
    with VizTracer(report_endpoint="127.0.0.1:48135", process_name="client"):
        # the code to trace

* The server writes the trace and exits when the first program that connected has finished and no other
  program is connected. So start the program that runs the longest first, or keep the programs overlapping.
* Press Ctrl+C on the server to write what it has received so far.
* A program that can't reach the server prints a message and runs without tracing.
* The output file is the one of the server. ``-o`` and ``output_file`` of the programs are ignored.
* The child processes of the programs are traced the same way as without a report server.

.. warning::

    Anyone who can connect to this server can change the report and include files that you can read.

combine reports
---------------

You can also trace each process on its own and combine the traces later.

.. code-block::

    viztracer -o ./temp_dir/process1.json process1.py
    viztracer -o ./temp_dir/process2.json process2.py
    viztracer --combine ./temp_dir/*.json -o result.json

When the same command runs many times, ``-u`` or ``--pid_suffix`` gives every run its own file name:

.. code-block::

    viztracer --pid_suffix --output_dir ./temp_dir worker.py
