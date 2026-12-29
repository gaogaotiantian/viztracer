Decorator
=========

.. code-block:: python

    from viztracer import ignore_function, log_only, log_sparse, trace_and_save

All of them work with and without parentheses: ``@log_sparse`` and ``@log_sparse(dynamic_tracer_check=True)``.
They are for normal functions, not for ``async`` functions or generators.

.. py:decorator:: ignore_function(tracer=None)

    Don't record the function and anything it calls.

    :param VizTracer tracer: the tracer to use. Default: the :doc:`global tracer <global_tracer>`

    Calling the function raises ``NameError`` if there is no tracer.

    .. code-block:: python

        @ignore_function
        def function_you_want_to_ignore():
            # function body

.. py:decorator:: trace_and_save(output_dir="./", **viztracer_kwargs)

    Trace every call of the function with a new tracer, and save each call to its own file,
    ``result_<function name>_<timestamp>.json`` in ``output_dir``.

    :param str output_dir: where to put the traces. It's created if it doesn't exist, its parent has to exist
    :param viztracer_kwargs: arguments for :py:class:`VizTracer`

    It suits a long-running program, where one trace of everything doesn't fit in the buffer.
    When ``multiprocessing`` uses the ``fork`` start method, the trace is saved by a forked process, so the function returns without waiting for it.

    Don't use it while another tracer is tracing, like under the ``viztracer`` command.

    .. code-block:: python

        @trace_and_save(output_dir="./mylogs", ignore_c_function=True)
        def function_you_want_to_trace():
            # function body

.. py:decorator:: log_sparse(dynamic_tracer_check=False)

    With ``--log_sparse`` or ``VizTracer(log_sparse=True)``, only the decorated functions are recorded,
    one event per call. Without it, the decorator does nothing. See :ref:`log_sparse_label`.

    :param bool dynamic_tracer_check: look for the tracer on every call instead of when the function is defined.
        Needed when the tracer is created after the function is defined, like with ``with VizTracer(log_sparse=True)``
        or ``%%viztracer``. It adds a little overhead to every call

    .. code-block:: python

        @log_sparse
        def function_you_want_to_log():
            # function body

        @log_sparse(dynamic_tracer_check=True)
        def another_function():
            # function body

        with VizTracer(log_sparse=True):
            another_function()

    The ``stack_depth`` argument is deprecated. Use :py:func:`log_only` to record what the function calls.

.. py:decorator:: log_only(depth=None, dynamic_tracer_check=False)

    With ``--log_only`` or ``VizTracer(log_only=True)``, only the decorated functions and what they call are recorded.
    Without it, the decorator does nothing, except that in ``log_sparse`` mode it works like :py:func:`log_sparse`.

    :param int depth: how many levels of calls to record. The function itself is level 1. ``None`` for all of them
    :param bool dynamic_tracer_check: same as in :py:func:`log_sparse`

    * It only works on regular functions. Decorating a generator or an ``async`` function raises ``TypeError``,
      even when you don't run with VizTracer.
    * Only the thread that calls the function is recorded.
    * When a ``@log_only`` function calls another one, ``depth`` counts from the outer one.
    * ``max_stack_depth`` still applies.

    .. code-block:: python

        @log_only
        def function_you_want_to_trace():
            # function body

        @log_only(depth=5, dynamic_tracer_check=True)
        def another_function():
            # function body

        with VizTracer(log_only=True):
            another_function()
