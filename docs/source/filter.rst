Filter
======

Sometimes, you may have too many data entries and you want to filter some of them out to either improve the performance or make the report clearer.
VizTracer provides multiple filters for your needs.

Min Duration
------------

You can ask VizTracer to only record entries that last longer than a period of time

.. code-block::

    viztracer --min_duration 0.2ms my_script.py

OR

.. code-block:: python

    tracer = VizTracer(min_duration=200)

Notice that with command line interface, ``viztracer`` expects a string representing a period of time,
which should be in format of ``<val><unit>``. ex. ``0.2ms``, ``300ns``, ``5.5us``. You can also omit
the unit and it would be parsed as ``us``, ex. ``0.5`` is the same as ``0.5us``.

But as an argument to ``VizTracer``, it should be a number of ``us``.

The default value of ``min_duration`` is ``0``, meaning every function entry is recorded.

Max Stack depth
---------------

You can limit maximum stack depth to trace by

.. code-block::

    viztracer --max_stack_depth 10 my_script.py

OR

.. code-block:: python

    tracer = VizTracer(max_stack_depth=10)

Include and Exclude Files
-------------------------

You can include only certain files/folders to trace by

.. code-block::

    # -- is used to resolve ambiguity
    viztracer --include_files ./src -- my_script.py

OR

.. code-block:: python

    tracer = VizTracer(include_files=["./src"])

Similarly, you can exclude certain files/folders to trace by

.. code-block::

    # -- is used to resolve ambiguity
    viztracer --exclude_files ./not_interested.py -- my_script.py

OR

.. code-block:: python

    tracer = VizTracer(exclude_files=["./not_interested.py"])

The filters only skip the functions defined in the filtered out files, along with the C functions
they call. The Python functions they call are still traced if their files pass the filter, so
``include_files=["./src"]`` traces the functions in ``./src`` even when they are called from a
library. The skipped functions don't count for ``max_stack_depth``.

.. versionchanged:: 2.0
    The functions called by a filtered out function used to be skipped too.

On Python 3.12+, VizTracer disables most events of a skipped function where they happen, after
they happen once, so the skipped functions cost much less than the traced ones. Its calls of
Python functions and its exceptions are still checked every time. On Python 3.11, VizTracer
checks all the calls and returns of the skipped functions against the list every time.

Ignore C Function
-----------------

By default, VizTracer will trace both python and C functions. You can turn off tracing C functions by

.. code-block::

    viztracer --ignore_c_function my_script.py

OR

.. code-block:: python

    tracer = VizTracer(ignore_c_function=True)

Since most of the builtin functions(like ``append`` or ``len``) are C functions which are frequently called,
ignoring C functions often improves the overhead and file size significantly.


Ignore Non File
---------------

You can ask VizTracer not to trace any functions that are not in a valid file(mostly import stuff) using ``ignore_frozen``

.. code-block::

    viztracer --ignore_frozen my_script.py

OR

.. code-block:: python

    tracer = VizTracer(ignore_frozen=True)


Ignore Function
---------------

It's possible that you want to ignore some arbitrary functions and their descendants. You can do it using ``@ignore_function`` decorator

.. code-block:: python

    from viztracer import ignore_function
    # This only works when there's a globally registered tracer
    @ignore_function
    def some_function():
        # nothing inside will be traced

.. _log_sparse_label:

Log Sparse
----------

You can make VizTracer log only certain functions using ``--log_sparse``. This is helpful when you are only interested in the time spent on
specific functions for a big picture on larger projects.

First, you need to add decorator ``@log_sparse`` on the function you want to log

.. code-block:: python

    from viztracer import log_sparse

    # @log_sparse will only log this function
    @log_sparse
    def function_you_want_to_log():
        # function body

    # Use dynamic_tracer_check=True if you use tracer as a context manager (or with %%viztracer).
    @log_sparse(dynamic_tracer_check=True)
    def function_you_want_to_log():
        # function body

    with VizTracer(log_sparse=True):
        function_you_want_to_log()

Then just call viztracer with ``--log_sparse``

.. code-block::

    viztracer --log_sparse your_script.py

When you are using ``--log_sparse``, due to the nature of the recording, some advanced features may not work with it.

You can leave ``@log_sparse`` as it is when you are not running the script with VizTracer. It will be like a no-op

If you want to log a piece of code, rather than a full function, please check :ref:`duration_event_label`. Duration Event
is compatible with ``log_sparse``

To use ``@log_sparse`` in conjunction with a context manager, you must define decorating functions within the created
context, or set the `dynamic_tracer_check=True`` argument of decorator. The second option leads to runtime checks,
so it increases the overhead.

``@log_sparse(stack_depth=...)`` is deprecated, use ``@log_only(depth=...)`` below instead.

Log Only
--------

To trace the functions that a function calls too, but nothing else, use ``@log_only`` with ``--log_only``.
VizTracer traces the decorated function and its descendants, ``depth`` levels deep, and ignores other calls.
Each thread traces calls only inside its own ``@log_only`` functions. ``@log_sparse`` functions still log
their calls in this mode.
It only works on regular functions. Decorating a generator or an ``async`` function raises ``TypeError``,
even when the script doesn't run with VizTracer.

.. code-block:: python

    from viztracer import log_only

    # @log_only(depth=5) will trace this function and its descendants
    # with a limit stack depth of 5
    @log_only(depth=5)
    def function_you_want_to_trace():
        # function body

.. code-block::

    viztracer --log_only your_script.py

Unlike ``--log_sparse``, ``--log_only`` still runs the tracer on every call, so the code outside of the decorated
functions is slower than without VizTracer.
