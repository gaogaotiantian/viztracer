Filter
======

Filters record less. Use them to make the trace easier to read, to fit more of your program
in the buffer, or to reduce the overhead.

.. list-table::
    :header-rows: 1
    :widths: 30 70

    * - Filter
      - Records
    * - `Min Duration`_
      - only the calls that take long enough
    * - `Max Stack Depth`_
      - only the top levels of the call stack
    * - `Include and Exclude Files`_
      - only the functions in, or not in, some files
    * - `Ignore C Function`_
      - only Python functions
    * - `Ignore Non File`_
      - everything but the functions of frozen modules
    * - `Ignore Function`_
      - everything but the functions you mark
    * - `Log Sparse`_
      - only the functions you mark, one event per call
    * - `Log Only`_
      - only the functions you mark and what they call

Min Duration
------------

Only record the calls that take at least this long.

.. code-block::

    viztracer --min_duration 0.2ms my_script.py

.. code-block:: python

    tracer = VizTracer(min_duration=200)

On the command line, the value is a number with an optional unit: ``s``, ``ms``, ``us`` or ``ns``,
like ``0.2ms`` or ``300ns``. Without a unit it's in ``us``.

As an argument to ``VizTracer``, it's a number in ``us``.

Max Stack Depth
---------------

Only record the calls up to this depth.

.. code-block::

    viztracer --max_stack_depth 10 my_script.py

.. code-block:: python

    tracer = VizTracer(max_stack_depth=10)

Include and Exclude Files
-------------------------

Only record the functions in some files or directories:

.. code-block::

    viztracer --include_files ./src ./lib/util.py -- my_script.py

.. code-block:: python

    tracer = VizTracer(include_files=["./src", "./lib/util.py"])

Or everything but the functions in them:

.. code-block::

    viztracer --exclude_files ./not_interested.py -- my_script.py

.. code-block:: python

    tracer = VizTracer(exclude_files=["./not_interested.py"])

* The two can't be used together.
* Both take a list on the command line, so ``--`` is needed before the script.
* A directory covers all the files under it. A path is a directory if it exists as one
  or ends with a path separator.
* Only the functions in the filtered out files are skipped. What they call is still recorded
  if its own file passes, so ``--include_files ./src`` records the functions in ``./src``
  even when a library calls them.
* A C function has no file, it goes with the function that calls it.
* The skipped functions don't count for ``--max_stack_depth``.

.. versionchanged:: 2.0
    The functions called by a skipped function used to be skipped too.

Ignore C Function
-----------------

Don't record C functions. Most builtin functions, like ``len`` and ``list.append``, are C functions
and they are called a lot, so this often makes the trace much smaller and the overhead much lower.

.. code-block::

    viztracer --ignore_c_function my_script.py

.. code-block:: python

    tracer = VizTracer(ignore_c_function=True)

Ignore Non File
---------------

Don't record the functions of frozen modules, which is mostly the import machinery (``<frozen importlib._bootstrap>``).

.. code-block::

    viztracer --ignore_frozen my_script.py

.. code-block:: python

    tracer = VizTracer(ignore_frozen=True)

Ignore Function
---------------

Don't record a function and anything it calls.

.. code-block:: python

    from viztracer import ignore_function

    @ignore_function
    def some_function():
        # nothing in here is recorded

The decorated function needs a tracer when it's called: the :doc:`global tracer <global_tracer>`,
or the one given with ``@ignore_function(tracer=tracer)``. Without one, the call raises ``NameError``.

.. _log_sparse_label:

Log Sparse
----------

Record only the functions decorated with ``@log_sparse``, one event per call. The functions they call
are not recorded. The overhead is close to zero, which suits a large project where you only
care about a few functions.

.. code-block:: python

    from viztracer import log_sparse

    @log_sparse
    def function_you_want_to_log():
        # function body

.. code-block::

    viztracer --log_sparse your_script.py

Without ``--log_sparse``, the decorator does nothing, so you can leave it in your code.

:ref:`Duration events <duration_event_label>` and the other :doc:`custom events <custom_event_intro>`
are recorded in this mode too, to log a piece of code instead of a function.

**Inline**

The decorator looks for the tracer when the function is defined. With an inline ``VizTracer(log_sparse=True)``
that is created later, like in a ``with`` statement or with ``%%viztracer``, use ``dynamic_tracer_check=True``
to look for it on every call instead:

.. code-block:: python

    @log_sparse(dynamic_tracer_check=True)
    def function_you_want_to_log():
        # function body

    with VizTracer(log_sparse=True):
        function_you_want_to_log()

Log Only
--------

Record only the functions decorated with ``@log_only`` and what they call. Everything else is ignored.

.. code-block:: python

    from viztracer import log_only

    @log_only
    def function_you_want_to_trace():
        # function body

    # Only 5 levels deep, the function itself is level 1
    @log_only(depth=5)
    def another_function():
        # function body

.. code-block::

    viztracer --log_only your_script.py

.. code-block:: python

    tracer = VizTracer(log_only=True)

* It only works on regular functions. Decorating a generator or an ``async`` function raises ``TypeError``,
  even when you don't run with VizTracer.
* Only the thread that calls the function is recorded.
* ``@log_sparse`` functions are still recorded as one event per call in this mode.
* ``log_only`` and ``log_sparse`` can't be used together.
* Like ``@log_sparse``, use ``dynamic_tracer_check=True`` with an inline tracer that is created after
  the function is defined.
* Unlike ``--log_sparse``, the code outside of the decorated functions still runs slower than without VizTracer.
