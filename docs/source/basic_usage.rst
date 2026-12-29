Basic Usage
===========

Command Line
------------

Put ``viztracer`` in front of what you normally give to ``python``:

.. code-block::

    # python my_script.py arg1 arg2
    viztracer my_script.py arg1 arg2

    # python -m my_module arg1
    viztracer -m my_module arg1

    # python -c "import my_module; my_module.main()"
    viztracer -c "import my_module; my_module.main()"

    # console scripts found in PATH work too
    viztracer flask run

This writes ``result.json`` to the current directory when the program exits,
which you can open with ``vizviewer result.json``.

Options for ``viztracer`` go before the script. Use ``--`` to end them when it's
ambiguous: after an option that takes a list of values, or when the script
has an option with the same name.

.. code-block::

    viztracer --include_files ./src -- my_script.py
    viztracer -o result.json -- my_script.py -o output_for_my_script.json

Choose the output file with ``-o``. It has to end with ``.json`` or ``.gz`` (a gzipped json).

.. code-block::

    viztracer -o other_name.json my_script.py
    viztracer -o other_name.json.gz my_script.py

    # A new file name for every run, like my_script_20260101_120000_1234.json
    viztracer -u my_script.py
    viztracer -u --output_dir ./my_reports my_script.py

All the options are listed in :doc:`cli`.

Inline
------

To trace only a part of your program, or when you can't change how it's started,
use ``VizTracer`` in your code.

.. code-block:: python

    from viztracer import VizTracer

    with VizTracer(output_file="result.json"):
        # the code to trace

Or start and stop it yourself:

.. code-block:: python

    tracer = VizTracer(output_file="result.json")
    tracer.start()
    # the code to trace
    tracer.stop()
    tracer.save()

``VizTracer`` takes most of the command line options as arguments, see :doc:`viztracer`.
Inline tracing only traces the current process by default, see :doc:`concurrency`.

Jupyter
-------

This needs ``ipywidgets`` (``pip install ipywidgets``).

.. code-block:: python

    %load_ext viztracer

.. code-block:: python

    %%viztracer
    # the code to trace

A ``VizTracer Report`` button appears under the cell. Click it to open the report.

``%%viztracer`` takes these options: ``--port`` (``-p``), ``--output_file``, ``--max_stack_depth``,
``--ignore_c_function``, ``--ignore_frozen``, ``--log_func_args``, ``--log_print``,
``--log_sparse`` and ``--log_only``. The trace is saved to ``./viztracer_report.json`` by default.

.. code-block:: python

    %%viztracer -p 8888 --max_stack_depth 10
    # the code to trace

PyTorch
-------

``--log_torch`` adds the native calls and GPU events of PyTorch to the trace, using ``torch.profiler``.

.. code-block::

    viztracer --log_torch your_model.py

.. code-block:: python

    with VizTracer(log_torch=True):
        # your torch code

Display Report
--------------

.. code-block::

    vizviewer result.json

``vizviewer`` serves the trace on ``http://localhost:9001`` and opens it in your browser.
It keeps running until you press Ctrl+C. The UI is `Perfetto <https://perfetto.dev/>`_:
use ``W`` ``A`` ``S`` ``D`` to zoom and move.

.. code-block::

    # Trace and open the report right away
    viztracer --open my_script.py

    # Browse all the traces in a directory
    vizviewer ./my_reports

    # Don't open the browser
    vizviewer --server_only result.json

    # Exit after the trace is loaded once
    vizviewer --once result.json

    # Another port
    vizviewer --port 10000 result.json

    # A very large trace that the browser can't load
    vizviewer --use_external_processor result.json

``--use_external_processor`` can't be used with ``--once`` or a directory. It always serves
on port ``10000``, and runs the trace processor on port ``9001``, so both ports must be free.

**View a trace on a remote machine**

``vizviewer`` only accepts connections from the same machine. Forward the port with ssh
and open ``http://localhost:9001`` in your local browser.

.. code-block::

    # on your local machine
    ssh -L 9001:localhost:9001 user@remote
    # on the remote machine
    vizviewer --server_only result.json

For a directory, also forward ports ``9002`` to ``9011``, which serve the individual traces.

To connect directly, for example at ``http://remote:9001`` or from outside a Docker container,
listen on another address with ``--host``. Anyone who can reach that address can read the trace,
which includes your source code.

.. code-block::

    vizviewer --host 0.0.0.0 result.json

Circular Buffer Size
--------------------

VizTracer stores the events in a circular buffer. When the buffer is full, the oldest events are overwritten
and VizTracer prints a warning when it saves the trace, so you always have what happened most recently.

The buffer holds 1,000,000 events by default. Change it with ``tracer_entries``:

.. code-block::

    viztracer --tracer_entries 5000000 my_script.py

.. code-block:: python

    tracer = VizTracer(tracer_entries=5000000)

A full default buffer takes about 100MiB of RAM while tracing and about 150MiB on disk.
Both grow with ``tracer_entries``, and so does the time to load the trace.

To keep more of your program in the same buffer, record less with :doc:`filter`.

Configuration File
------------------

``viztracer`` reads default options from ``.viztracerrc`` in the current directory,
or from the file you give with ``--rcfile``.

.. code-block:: ini

    [default]
    output_file = vizreport.json
    max_stack_depth = 10
    ignore_c_function = True
    log_var = a.* latest

* The ``[default]`` section is required.
* The keys are the long option names without ``--``.
* Flags take a boolean: ``True``, ``yes``, ``on`` or ``1`` to turn it on,
  ``False``, ``no``, ``off`` or ``0`` to leave it off.
* Options that take a list of values take them separated by spaces.

Options on the command line override the file.

Combine Reports
---------------

``--combine`` merges traces into one, for example the traces of different processes.
Timestamps of traces from the same machine line up without any extra work.
Both options take ``.json`` files only, so ``gunzip`` a ``.json.gz`` first.

.. code-block::

    viztracer --combine process1.json process2.json -o full_report.json

``--align_combine`` makes all the traces start at the same time instead,
to compare different runs of the same program.

.. code-block::

    viztracer --align_combine run1.json run2.json -o compare_report.json

To align the traces on a specific point of your program, mark it with ``set_sync_marker()``:

.. code-block:: python

    from viztracer import get_tracer

    get_tracer().set_sync_marker()

The output is ``result.json`` when ``-o`` is not given.

Compress Your Report
--------------------

``-o result.json.gz`` is the easy way to get a smaller trace that ``vizviewer`` and ``vizquery`` read directly.

For archiving, ``--compress`` makes a much smaller ``.xz`` file from a json trace.
Decompress it before you use it.

.. code-block::

    viztracer --compress result.json -o result.xz
    viztracer --decompress result.xz -o result.json
