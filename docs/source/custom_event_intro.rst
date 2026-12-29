Custom Events
=============

Besides function calls, you can add your own events to the trace from your code:

* `Instant Event`_: something happened at this moment
* `Variable Event`_: the value of a variable at this moment
* `Duration Event`_: how long a piece of code took
* `Counter and Object`_: values that change over time

You need the tracer to log them. ``get_tracer()`` returns it, or ``None`` if there isn't one,
see :doc:`global_tracer`.

.. code-block:: python

    from viztracer import get_tracer

    tracer = get_tracer()

To log without changing your code at all, see :doc:`extra_log`.

Instant Event
-------------

An instant event is a mark on the timeline, with a name and optional ``args`` that are shown
when you click it.

.. code-block:: python

    tracer.log_instant("cache miss")
    tracer.log_instant("request", args={"url": url, "size": 3}, scope="p")

``args`` has to be something that ``json`` can serialize.

``scope`` is how far the mark reaches in the viewer: ``"t"`` for the thread (default),
``"p"`` for the process or ``"g"`` for global.

Variable Event
--------------

Log the value of a variable under a name.

.. code-block:: python

    tracer.log_var("queue size", len(queue))
    tracer.log_var("config", config)

An ``int`` or ``float`` is logged as a counter, which the viewer draws as a graph over time.
Anything else is logged as an instant event with the value printed by ``objprint``.

Magic Comment
-------------

With ``--magic_comment``, VizTracer logs from special comments. When you run without VizTracer,
they are just comments, with no overhead and no dependency on ``viztracer``.

.. code-block::

    viztracer --magic_comment your_program.py

A comment on its own line calls ``log_instant`` or ``log_var``:

.. code-block:: python

    # !viztracer: log_instant("start logging")
    a = 3
    # !viztracer: log_var("a", a)

A ``# !viztracer: log`` comment after a statement logs the assigned value if the statement is
an assignment, and an instant event with the statement as the name otherwise:

.. code-block:: python

    a = 3  # !viztracer: log
    f()  # !viztracer: log

Both forms take a condition:

.. code-block:: python

    a = 3  # !viztracer: log if a == 3
    # !viztracer: log_var("a", a) if a == 3

Magic comments only work with the ``viztracer`` command.

.. _duration_event_label:

Duration Event
--------------

A duration event looks like a function call in the trace, but covers any piece of code.

.. code-block:: python

    with tracer.log_event("load data"):
        # some code running here

It's the way to log a piece of code with :ref:`log_sparse <log_sparse_label>`.

Counter and Object
------------------

``VizCounter`` and ``VizObject`` log their attributes every time you assign to one.
``VizCounter`` is for numbers and draws a graph. ``VizObject`` is for any json data and
shows a snapshot of the object over time.

.. code-block:: python

    from viztracer.vizcounter import VizCounter
    from viztracer.vizobject import VizObject

    counter = VizCounter(tracer, "memory")
    counter.rss = 1024
    counter.rss = 2048

    state = VizObject(tracer, "state")
    state.pending = ["a", "b"]

See :doc:`custom_event` for the details.

Keep the Code Working Without VizTracer
---------------------------------------

``get_tracer()`` returns ``None`` when you run without VizTracer, so guard the calls to its methods:

.. code-block:: python

    if tracer := get_tracer():
        tracer.log_instant("cache miss")

``VizCounter``, ``VizObject`` and ``VizLoggingHandler`` take ``None`` as the tracer and do nothing then,
and so do magic comments and ``@log_sparse``.
