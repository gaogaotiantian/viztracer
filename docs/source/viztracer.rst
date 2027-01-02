VizTracer
=========

.. code-block:: python

    from viztracer import VizTracer, get_tracer

.. py:function:: get_tracer()

    Return the global tracer, or ``None`` if there isn't one. See :doc:`global_tracer`.

.. py:class:: VizTracer(tracer_entries=1000000, *, verbose=1, max_stack_depth=-1, include_files=None, exclude_files=None, ignore_c_function=False, ignore_frozen=False, log_func_retval=False, log_func_args=False, log_func_repr=None, log_func_with_objprint=False, log_print=False, log_gc=False, log_sparse=False, log_only=False, log_async=False, log_torch=False, log_audit=None, ignore_multiprocess=True, pid_suffix=False, file_info=True, register_global=True, report_endpoint=None, min_duration=0, stream_interval=0, process_name=None, output_file="result.json", plugins=None)

    Only ``tracer_entries`` can be passed by position, the others are keyword-only.

    It can be used as a context manager, which starts tracing on entry, and stops and saves on exit:

    .. code-block:: python

        with VizTracer(output_file="result.json", max_stack_depth=10):
            # the code to trace

    Only one tracer can trace at a time in a process.

    **Arguments**

    Unless noted, the ``viztracer`` option of the same name does the same, like ``--max_stack_depth 10``.

    .. list-table::
        :header-rows: 1
        :widths: 26 18 56

        * - Argument
          - Default
          - Description
        * - ``tracer_entries``
          - ``1000000``
          - ``int``. Size of the circular buffer in events, not in bytes. When it's full, the oldest events are overwritten.
            A larger buffer takes more RAM, disk space and time to load.
        * - ``output_file``
          - ``"result.json"``
          - ``str``. Where :py:meth:`save` writes the trace. It has to end with ``.json`` or ``.gz``. On the command line: ``-o``.
        * - ``verbose``
          - ``1``
          - ``int``. ``0`` to only print when it waits for child processes to finish or when trace data is lost. On the command line: ``--quiet``.
        * - ``max_stack_depth``
          - ``-1``
          - ``int``. Only record the calls up to this depth. ``-1`` for no limit.
        * - ``min_duration``
          - ``0``
          - ``float``. Only record the calls that take at least this long, in ``us``. The command line also takes units, like ``0.2ms``.
        * - ``include_files``
          - ``None``
          - ``list[str]``. Only record the functions in these files or directories. See :doc:`filter`.
        * - ``exclude_files``
          - ``None``
          - ``list[str]``. Don't record the functions in these files or directories. Can't be used with ``include_files``.
        * - ``ignore_c_function``
          - ``False``
          - ``bool``. Don't record C functions.
        * - ``ignore_frozen``
          - ``False``
          - ``bool``. Don't record the functions of frozen modules, like the import machinery.
        * - ``log_sparse``
          - ``False``
          - ``bool``. Only record the functions decorated with :py:func:`log_sparse`.
        * - ``log_only``
          - ``False``
          - ``bool``. Only record the functions decorated with :py:func:`log_only` and what they call. Can't be used with ``log_sparse``.
        * - ``log_func_args``
          - ``False``
          - ``bool``. Log the arguments of every Python function. Slow.
        * - ``log_func_retval``
          - ``False``
          - ``bool``. Log the return value of every Python function.
        * - ``log_func_repr``
          - ``None``
          - ``Callable[[Any], str]``. Used instead of ``repr`` for ``log_func_args`` and ``log_func_retval``. Not on the command line.
        * - ``log_func_with_objprint``
          - ``False``
          - ``bool``. Use ``objprint`` instead of ``repr`` for them. Can't be used with ``log_func_repr``.
        * - ``log_print``
          - ``False``
          - ``bool``. Log ``print()`` calls instead of printing.
        * - ``log_gc``
          - ``False``
          - ``bool``. Log garbage collections.
        * - ``log_async``
          - ``False``
          - ``bool``. Show every ``asyncio`` or ``trio`` task as its own thread.
        * - ``log_torch``
          - ``False``
          - ``bool``. Log PyTorch native calls and GPU events. Needs ``torch``.
        * - ``log_audit``
          - ``None``
          - ``Sequence[str]``. Regexes of the audit events to log. ``[]`` logs all of them.
        * - ``ignore_multiprocess``
          - ``True``
          - ``bool``. ``False`` to trace the child processes too, see :doc:`concurrency`. **The command line traces them by default**,
            and ``--ignore_multiprocess`` turns it off.
        * - ``pid_suffix``
          - ``False``
          - ``bool``. Add the pid to the file name, like ``result_1234.json``.
        * - ``report_endpoint``
          - ``None``
          - ``str``. The ``host:port`` of a report server to send the trace to instead of writing a file, see :ref:`report_server`.
            Default: the environment variable ``VIZTRACER_REPORT_SERVER_ENDPOINT``.
        * - ``stream_interval``
          - ``0``
          - ``float``. Above ``0``, the process can send its trace to the report server while it runs, see :py:meth:`flush`.
            ``0`` to only send it when it's saved. For now, only :py:meth:`flush` sends it, not the interval.
        * - ``process_name``
          - ``None``
          - ``str``. The name of the process in the trace. Not on the command line.
        * - ``file_info``
          - ``True``
          - ``bool``. Save the source code of the traced functions in the trace, to show it in the viewer. Not on the command line.
        * - ``register_global``
          - ``True``
          - ``bool``. Make this tracer the one :py:func:`get_tracer` returns. Not on the command line.
        * - ``plugins``
          - ``None``
          - ``Sequence[VizPluginBase | str]``. The plugins to use, see :doc:`plugins`.

    The arguments are also attributes of the same name. Except ``tracer_entries``, you can change them
    while the tracer is stopped. Changing what to record while tracing raises ``RuntimeError``.

    ``--log_var``, ``--log_number``, ``--log_attr``, ``--log_func_entry``, ``--log_func_exec``, ``--log_exception``
    and ``--log_exit`` only exist on the command line.

    **Control**

    .. py:method:: start()

        Start tracing. Does nothing if it already started.

    .. py:method:: stop(stop_option=None)

        Stop tracing. The collected events are kept, and :py:meth:`start` continues to add to them.

        The functions that have not returned yet are recorded without an end. Pass ``stop_option="flush_as_finish"``
        to record them as if they returned now.

    .. py:method:: save(output_file=None, file_info=None)

        Stop tracing if needed and write the trace to ``output_file``, or to the ``output_file`` of the tracer.
        The buffer is empty after saving. If nothing was recorded since the last save, it prints a warning and
        doesn't write the file.

        :param str output_file: a path ending with ``.json`` or ``.gz``. Missing directories are created
        :param bool file_info: override the ``file_info`` of the tracer

        With ``ignore_multiprocess=False``, it waits for the child processes to finish, and tracing
        continues after saving if it was on.

    .. py:method:: clear()

        Drop the collected events. The tracer has to be stopped.

    .. py:method:: fork_save(output_file=None)

        Stop tracing and save the trace in a forked process, so the current process doesn't wait for it.
        Return the ``multiprocessing.Process`` that saves. The buffer of the current process is not emptied,
        call :py:meth:`clear` before you trace again.

        It raises ``RuntimeError`` unless ``multiprocessing`` uses the ``fork`` start method.

    .. py:method:: run(command, output_file=None)

        Trace the string ``command``, executed in the namespace of ``__main__``, and save the trace. It's saved even if the command raises.

    .. py:method:: terminate()

        Stop the plugins and undo :py:meth:`register_exit`. Call it after :py:meth:`save` when you use plugins
        or ``ignore_multiprocess=False`` without ``with``. The ``with`` statement calls it for you.

    .. py:method:: register_exit()

        Save the trace when the process exits. The ``viztracer`` command and the child processes it traces
        call it for you.

        If it's called on the main thread and ``SIGTERM`` has the default action, the trace is also saved on ``SIGTERM``.
        The process is then terminated by the signal like it is without VizTracer, so ``atexit`` callbacks
        don't run. A ``SIGTERM`` handler of your own is never replaced.

    .. py:method:: install()

        Let ``viztracer --attach_installed`` start and stop this tracer from outside the process, with ``SIGUSR1`` and ``SIGUSR2``.
        Linux only. See :doc:`remote_attach`.

    .. py:method:: flush()

        Send the events recorded so far to the report server without stopping the tracer. They are in the report
        even if the process is killed or exits with ``os._exit()`` later. Calls that are still running are only
        recorded when they return. Returns ``True`` when they are sent or there is nothing to send.

        It never waits for another :py:meth:`flush`, :py:meth:`sync` or :py:meth:`save`. If one is running, in any
        thread, it returns ``False`` and the events stay in the buffer for the next one. So a signal handler can call
        it. It also returns ``False`` if the tracer is stopped or not connected to the report server.

        Needs a ``stream_interval`` above ``0`` and a report server, so either ``ignore_multiprocess=False`` or a
        ``report_endpoint``. Raises ``RuntimeError`` if ``stream_interval`` is ``0``.

        If a signal handler raises an exception or calls :py:meth:`save` during a ``flush()``, the events of that
        ``flush()`` are lost, and the report warns about it. The ``SIGTERM`` handler of VizTracer waits for the
        ``flush()`` instead. The data of plugins and ``log_torch`` is only sent by :py:meth:`save`.

        The other threads keep running and are still traced. The trace shows how long it took as ``viztracer flush``.
        If the report server doesn't take the data for 30 seconds, the process continues without tracing.

        :py:meth:`fork_save` doesn't have the events that were sent.

        On Windows, the events can still be lost if the process dies before the report server reads them, see
        :py:meth:`sync`.

    .. py:method:: sync(timeout=30)

        Wait until the report server has read everything that :py:meth:`flush` sent before this call, for at most
        ``timeout`` seconds. Returns ``True`` if it has. Returns ``False`` if:

        * It took too long, or another thread was using the connection all that time. Tracing continues.
        * The tracer is not connected to the report server, or the connection broke. If it broke, the process continues
          without tracing.
        * A signal handler called :py:meth:`save` while this waited, or this is called in a signal handler that
          interrupted :py:meth:`flush`, :py:meth:`sync` or :py:meth:`save`.

        Call it after :py:meth:`flush` when the process is about to be killed or to call ``os._exit()``:

        .. code-block:: python

            tracer.flush()
            tracer.sync()
            os._exit(0)

        If other threads also call :py:meth:`flush`, check that it returned ``True`` first. The report still lists the
        process as one that didn't save its trace, as the report server can't know that nothing is missing.

        It doesn't send new events. The report server handles one process at a time, so this can take a while when
        many processes send their trace. Raises ``RuntimeError`` if ``stream_interval`` is ``0``.

        While it waits, :py:meth:`flush` returns ``False`` and :py:meth:`save` in other threads waits for it. After a
        timeout, :py:meth:`save` waits up to 30 seconds for the late reply. Don't call it in a handler of a signal
        that comes often, as the handlers would interrupt each other while they wait.

    .. py:method:: enable_thread_tracing()

        Trace the current thread. Only needed on Python 3.11 for a thread that is not started by ``threading``
        or that started before the tracer. See :doc:`concurrency`.

    .. py:method:: set_afterfork(callback, *args, **kwargs)

        Call ``callback(tracer, *args, **kwargs)`` in every child process forked by ``multiprocessing``,
        to give the child processes different settings.

        .. code-block:: python

            def afterfork_callback(tracer):
                tracer.max_stack_depth = 10

            get_tracer().set_afterfork(afterfork_callback)

    .. py:attribute:: init_kwargs
        :type: dict

        Read-only. The arguments to create the same tracer in another process.
        See :ref:`generic multi process support <generic_multi_process>`.

    **Log events**

    These do nothing when the tracer is not tracing. See :doc:`custom_event_intro`.

    .. py:method:: log_instant(name, args=None, scope="t", cond=True)

        Log an instant event.

        :param str name: name of the event
        :param args: any json serializable data, shown with the event
        :param str scope: ``"t"`` for thread, ``"p"`` for process or ``"g"`` for global
        :param bool cond: only log if it's true

    .. py:method:: log_var(name, var, cond=True)

        Log the value of a variable: a counter event for an ``int`` or ``float``, an instant event
        with the value printed by ``objprint`` for anything else.

        :param str name: name of the event
        :param var: the value
        :param bool cond: only log if it's true

    .. py:method:: log_event(event_name)

        Return a context manager that logs the code inside as a duration event, which looks like a function call.

        .. code-block:: python

            with get_tracer().log_event("event name"):
                # some code here

    .. py:method:: add_func_args(key, value)

        Attach data to the function call that is running, shown when you click the function in the viewer.

        :param str key: the name to show
        :param value: any json serializable data

        .. code-block:: python

            def handle(request):
                get_tracer().add_func_args("url", request.url)

    .. py:method:: add_instant(name, args=None, scope="g")

        Log an instant event. :py:meth:`log_instant` is the same with a different default ``scope``.

    .. py:method:: add_counter(name, args)

        Log a counter event.

        :param str name: name of the counter
        :param dict args: the series of the counter and their numbers, like ``{"rss": 1024, "vms": 4096}``

    .. py:method:: add_variable(name, var, event="instant")

        Log ``name = repr(var)`` as an instant event, or with ``event="counter"``, log a number as a counter event.

    .. py:method:: add_raw(raw)

        Log an event in the `Trace Event Format <https://docs.google.com/document/d/1CvAClvFfyA5R-PhYUmn5OOQtYMH4h6I0nSsKchNAySU>`_.

        :param dict raw: the event, without ``pid`` and ``tid``. ``ts`` is in ``us``, from :py:meth:`getts`

    **Time**

    .. py:method:: getts()

        Return the current timestamp of the tracer in ``us``, as a ``float``. All the events use this clock.

    .. py:method:: get_base_time()

        Return the Unix time, in ``ns``, at timestamp 0 of the tracer. ``get_base_time() + getts() * 1000`` is the wall clock time in ``ns``.

    .. py:method:: set_sync_marker()

        Mark this moment as the point where ``viztracer --align_combine`` aligns the traces.

.. _tracer_threads:

Threads
-------

A tracer can be used from any thread. A few things to know:

* Methods that control the tracer, like :py:meth:`~VizTracer.start`, :py:meth:`~VizTracer.stop`, :py:meth:`~VizTracer.save`
  and :py:meth:`~VizTracer.clear`, raise ``RuntimeError`` if another thread is in one of them.
* The code that the tracer runs to log values, like a ``__repr__`` with ``log_func_args`` or your ``log_func_repr``,
  must not use the tracer or wait for other threads. There, the control methods raise ``RuntimeError`` and
  the methods that log events do nothing. The same goes for a ``__del__`` that runs because the tracer releases an
  object that you logged.
* Don't change an object that you gave to a method that logs events, like ``args``, before the trace is saved.
* With ``log_only``, a thread only records the calls in the ``@log_only`` functions that it called itself.
