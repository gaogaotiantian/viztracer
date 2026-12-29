Remote Attach
=============

You can trace a process that is already running, without restarting it. The process runs at full speed
until you attach.

**Remote attach only works on Linux.** On Python 3.11, the threads other than the main thread that started before you attach are not traced.

There are two ways:

.. list-table::
    :header-rows: 1
    :widths: 20 40 40

    * -
      - ``--attach``
      - ``--attach_installed``
    * - Prepare the program
      - nothing
      - call ``tracer.install()`` in it
    * - Requires
      - ``gdb``, and ``viztracer`` importable in the process
      - the program doesn't use ``SIGUSR1`` and ``SIGUSR2``
    * - Tracer options
      - from the ``viztracer --attach`` command line
      - from the ``VizTracer`` in the program

Attach
------

.. code-block::

    # Trace until you press Ctrl+C
    viztracer --attach <pid> -o result.json

    # Trace for 10 seconds
    viztracer --attach <pid> -t 10 -o result.json

``viztracer`` has to be installed in the environment of the process you attach to.
The ``viztracer`` you attach with can be from another environment.

The options on the command line configure the tracer, like ``--max_stack_depth``.
The options that have to be set before the program starts can't be used, like ``--log_var``.

The attached process saves the trace, so ``-o`` is resolved from where you run ``viztracer --attach``
and the time and memory to save it are spent by that process.

If the process already has a :doc:`global tracer <global_tracer>`, it's used with its own options.
If that tracer is already tracing, attaching does nothing.

Attach to an Installed Tracer
-----------------------------

Create a tracer in your program and install it. This doesn't start tracing.

.. code-block:: python

    from viztracer import VizTracer

    tracer = VizTracer(output_file="result.json")
    tracer.install()

Then start and stop it from outside:

.. code-block::

    viztracer --attach_installed <pid>
    viztracer --attach_installed <pid> -t 10

The trace is saved to the ``output_file`` of the tracer in the program.

Uninstall
---------

If attaching was interrupted and left the tracer running in the process, remove it with:

.. code-block::

    viztracer --uninstall <pid>
