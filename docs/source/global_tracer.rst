Global Tracer Object
====================

Features like :doc:`custom events <custom_event_intro>` need the tracer object. ``get_tracer()`` returns it from anywhere in your program.

.. code-block:: python

    from viztracer import get_tracer

    tracer = get_tracer()

It returns:

* the tracer of the ``viztracer`` command, when the program runs with it
* the last ``VizTracer`` you created, when you use it inline
* ``None`` otherwise, including after a ``with VizTracer()`` block ends

So code that logs custom events can run with and without VizTracer:

.. code-block:: python

    if tracer := get_tracer():
        tracer.log_instant("something happened")

To create a tracer that ``get_tracer()`` doesn't return, use ``VizTracer(register_global=False)``.

Only one tracer can trace at a time in a process. When your program runs with the ``viztracer`` command,
use ``get_tracer()`` instead of creating another ``VizTracer``.
