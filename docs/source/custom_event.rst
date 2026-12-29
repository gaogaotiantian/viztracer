Custom Event
============

.. code-block:: python

    from viztracer.vizcounter import VizCounter
    from viztracer.vizobject import VizObject
    from viztracer.vizlogging import VizLoggingHandler

``VizCounter`` and ``VizObject`` are objects that log their own attributes. By default, every assignment
to a public attribute, one that doesn't start with ``_``, logs all of them.

.. py:class:: VizCounter(tracer, name, trigger_on_change=True, include_attributes=[], exclude_attributes=[])

    Logs its attributes as a counter event, which the viewer draws as a graph over time.
    Use it for CPU usage, memory usage, queue sizes or any other numbers.

    :param VizTracer tracer: the tracer to log to. With ``None``, nothing is logged, so the code also runs without VizTracer
    :param str name: the name shown in the viewer
    :param bool trigger_on_change: log on every assignment to a public attribute
    :param list[str] include_attributes: if not empty, only these attributes are logged and trigger a log
    :param list[str] exclude_attributes: these attributes are not logged and don't trigger a log

    The arguments after ``name`` are keyword-only.

    The attributes have to be ``int`` or ``float``. Logging anything else raises an exception.

    .. code-block:: python

        counter = VizCounter(get_tracer(), "memory")
        counter.rss = 1024
        counter.vms = 4096

    .. py:method:: log()

        Log the current attributes. Use it with ``trigger_on_change=False`` to choose when to log,
        for example after you updated many attributes.

        .. code-block:: python

            counter = VizCounter(get_tracer(), "memory", trigger_on_change=False)
            counter.rss = 1024
            counter.vms = 4096
            counter.log()

    .. py:method:: config(key, value)

        Change ``"trigger_on_change"``, ``"include_attributes"`` or ``"exclude_attributes"``.

    .. py:decoratormethod:: triggerlog(when="after")

        Decorate a method of your subclass to log when the method is called.

        :param str when: ``"after"`` the method returns, ``"before"`` it runs or ``"both"``

.. py:class:: VizObject(tracer, name, trigger_on_change=True, include_attributes=[], exclude_attributes=[])

    Same as :py:class:`VizCounter`, but logs a snapshot of its attributes as an object event.
    The attributes that are ``int``, ``float``, ``str``, ``list`` or ``dict`` are logged, and the others are skipped.

    A ``list`` or ``dict`` is not copied. If you change it in place later, all its snapshots show the final content,
    so assign a new one instead.

    .. code-block:: python

        state = VizObject(get_tracer(), "state")
        state.status = "running"
        state.pending = ["a", "b"]

Inheritance
-----------

Your own class can inherit from ``VizCounter`` or ``VizObject`` to log itself. Call ``__init__`` of the base class.
If the class has many attributes that change a lot, turn off ``trigger_on_change`` and log on the methods you choose.

.. code-block:: python

    class Queue(VizObject):
        def __init__(self, tracer):
            super().__init__(tracer, "queue", trigger_on_change=False)
            self._items = []
            self.size = 0

        @VizObject.triggerlog
        def push(self, item):
            self._items.append(item)
            self.size = len(self._items)

        @VizObject.triggerlog(when="both")
        def pop(self):
            item = self._items.pop()
            self.size = len(self._items)
            return item

Logging Handler
---------------

.. py:class:: VizLoggingHandler()

    A ``logging.Handler`` that logs the records as instant events.

    .. py:method:: setTracer(tracer)

        Set the tracer to log to. Without one, or with ``None``, the handler does nothing.

    .. code-block:: python

        handler = VizLoggingHandler()
        handler.setTracer(get_tracer())
        logging.basicConfig(handlers=[handler])
