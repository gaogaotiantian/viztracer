VizTracer
=========

.. py:class:: VizTracer(self,\
                 tracer_entries=1000000,\
                 *,\
                 verbose=1,\
                 max_stack_depth=-1,\
                 include_files=None,\
                 exclude_files=None,\
                 ignore_c_function=False,\
                 ignore_frozen=False,\
                 log_func_retval=False,\
                 log_func_args=False,\
                 log_func_repr=None,\
                 log_func_with_objprint=False,\
                 log_print=False,\
                 log_gc=False,\
                 log_sparse=False,\
                 log_only=False,\
                 log_async=False,\
                 log_torch=False,\
                 log_audit=None,\
                 ignore_multiprocess=True,\
                 pid_suffix=False,\
                 file_info=True,\
                 register_global=True,\
                 report_endpoint=None,\
                 trace_self=False,\
                 min_duration=0,\
                 minimize_memory=False,\
                 dump_raw=False,\
                 process_name=None,\
                 output_file="result.json",\
                 plugins=None)

    Only ``tracer_entries`` can be passed by position. All other arguments are keyword-only,
    for example ``VizTracer(1000, verbose=0, max_stack_depth=3)``.

    .. py:attribute:: tracer_entries
        :type: int
        :value: 1000000

        Size of circular buffer. The user can only specify this value when instantiate ``VizTracer`` object or if they use command line

        Please be aware that a larger number of entries also means more disk space, RAM usage and loading time. Be familiar with your computer's limit.

        ``tracer_entries`` means how many entries ``VizTracer`` can store. It's not a byte number.

        .. code-block::

            viztracer --tracer_entries 500000

    .. py:attribute:: verbose
        :type: int
        :value: 1

        Verbose level of VizTracer. Can be set to ``0`` so it won't print anything while tracing 

        Setting it to ``0`` is equivalent to 

        .. code-block::

            viztracer --quiet

    .. py:attribute:: max_stack_depth
        :type: int
        :value: -1

        Specify the maximum stack depth VizTracer will trace. ``-1`` means infinite.

        Equivalent to 

        .. code-block::

            viztracer --max_stack_depth <val>
    
    .. py:attribute:: include_files
        :type: Optional[list[str]]
        :value: None

        Specify the files or folders that VizTracer will trace. If it's not empty, VizTracer will function in whitelist mode, any files/folders not included will be ignored.
        
        Each path is converted to an absolute path and matched against the file name of the code. A folder only matches the files under it, so ``pkg`` does not match ``pkgextra/a.py``. A path is treated as a folder if it ends with a path separator or is an existing folder when the tracer is created.

        Can't be set with ``exclude_files``

        Equivalent to 

        .. code-block::

            viztracer --include_files file1[ file2 [file3 ...]]

        **NOTICE**

        In command line, ``--include_files`` takes multiple arguments, which will be ambiguous about the command that actually needs to run, so you need to explicitly specify command using ``--``

        .. code-block::

            viztracer --include_files file1 file2 -- my_scrpit.py

    .. py:attribute:: exclude_files
        :type: Optional[list[str]]
        :value: None

        Specify the files or folders that VizTracer will not trace. If it's not empty, VizTracer will function in blacklist mode, any files/folders not included will be ignored.

        Each path is converted to an absolute path and matched against the file name of the code. A folder only matches the files under it, so ``pkg`` does not match ``pkgextra/a.py``. A path is treated as a folder if it ends with a path separator or is an existing folder when the tracer is created.

        Can't be set with ``include_files``

        Equivalent to 

        .. code-block::

            viztracer --exclude_files file1[ file2 [file3 ...]]
        
        **NOTICE**

        In command line, ``--exclude_files`` takes multiple arguments, which will be ambiguous about the command that actually needs to run, so you need to explicitly specify command using ``--``

        .. code-block::

            viztracer --exclude_files file1 file2 -- my_scrpit.py

    .. py:attribute:: ignore_c_function
        :type: bool
        :value: False

        Whether trace c function

        Setting it to ``True`` is equivalent to 

        .. code-block::

            viztracer --ignore_c_function

    .. py:attribute:: ignore_frozen
        :type: bool
        :value: False

        Whether trace functions from frozen functions(mostly import stuff)

        Setting it to ``True`` is equivalent to 

        .. code-block::

            viztracer --ignore_frozen

    .. py:attribute:: log_func_retval 
        :type: bool
        :value: False

        Whether log the return value of the function as string in report entry

        Setting it to ``True`` is equivalent to 

        .. code-block::

            viztracer --log_func_retval
    
    .. py:attribute:: log_func_args 
        :type: bool
        :value: False

        Whether log the arguments of the function as string in report entry

        Setting it to ``True`` is equivalent to 

        .. code-block::

            viztracer --log_func_args

    .. py:attribute:: log_func_repr
        :type: Optional[Callable[..., str]]
        :value: None

        A custom repr function to log the function arguments and return value. The function should take
        a single argument and return a string.

    .. py:attribute:: log_func_with_objprint
        :type: bool
        :value: False

        Whether log the arguments and return value of the function with ``objprint``.
        This attribute can't be ``True`` if ``log_func_repr`` is given.

        Setting it to ``True`` is equivalent to 

        .. code-block::

            viztracer --log_func_with_objprint
    
    .. py:attribute:: log_print 
        :type: bool
        :value: False

        Whether replace the ``print`` function to log in VizTracer report

        Setting it to ``True`` is equivalent to 

        .. code-block::

            viztracer --log_print

    .. py:attribute:: log_gc 
        :type: bool
        :value: False

        Whether log garbage collector

        Setting it to ``True`` is equivalent to 

        .. code-block::

            viztracer --log_gc

    .. py:attribute:: log_sparse
        :type: bool
        :value: False

        Whether initialize the tracer in ``log_sparse`` mode. In this mode, the tracer
        will start as a context.

        This option should be used when you are using inline tracing with ``@log_sparse``

    .. py:attribute:: log_only
        :type: bool
        :value: False

        Whether to only trace the calls in ``@log_only`` functions. It can't be set with
        ``log_sparse``.

        Setting it to ``True`` is equivalent to

        .. code-block::

            viztracer --log_only

    .. py:attribute:: log_async
        :type: bool
        :value: False

        Whether log async tasks as separate "thread" in vizviewer

        Setting it to ``True`` is equivalent to 

        .. code-block::

            viztracer --log_async

    .. py:attribute:: log_torch
        :type: bool
        :value: False

        Whether log native torch events

        Setting it to ``True`` is equivalent to 

        .. code-block::

            viztracer --log_torch

    .. py:attribute:: log_audit
        :type: Optional[Sequence[str]]
        :value: None

        The audit events to log.

        Equivalent to

        .. code-block::

            viztracer --log_audit event1[ event2 [event3 ...]]

    .. py:attribute:: pid_suffix
        :type: bool
        :value: False

        Whether append pid to the output file name.

        Equivalent to

        .. code-block::

            viztracer --pid_suffix

    .. py:attribute:: file_info
        :type: bool
        :value: False

        Whether to save source information in the report under
        ``metadata.viztracer_file_info``.
    
    .. py:attribute:: register_global
        :type: bool
        :value: True
        
        whether register the tracer globally, so every file can use ``get_tracer()`` to get this tracer. When command line
        entry is used, the tracer will be automatically registered. When ``VizTracer()`` is manually instantiated, it will
        be registered as well by default. 
        
        Some functions may require a globally registered tracer to work.

        This attribute will only be effective when the object is initialized:

        .. code-block:: python

            tracer = VizTracer(register_global=False)

    .. py:attribute:: trace_self
        :type: bool
        :value: False
        
        whether trace the function calls of the tracer itself.

    .. py:attribute:: min_duration
        :type: float
        :value: 0

        Minimum duration of a function to be logged. The value is in unit of ``us``.

    .. py:attribute:: minimize_memory
        :type: bool
        :value: False

        Whether make effort to minimize the RAM usage when dumping the data.

    .. py:attribute:: dump_raw
        :type: bool
        :value: False

        Whether use the raw dump for json report. This is usually faster because it
        dumps directly in C.

    .. py:attribute:: process_name
        :type: Optional[str]
        :value: None

        The process name to display in the report.

    .. py:attribute:: output_file
        :type: string
        :value: "result.json"

        Default file path to write report

        Equivalent to 

        .. code-block::

            viztracer -o <filepath>

    .. py:attribute:: plugins
        :type: Optional[Sequence[Union[VizPluginBase, str]]]
        :value: None

        List of plugins to use.
    
    .. py:method:: run(command, output_file=None)

        run ``command`` in the namespace of ``__main__`` and save report to ``output_file``.
        The report is saved even if ``command`` raises.
    
    .. py:method:: save(output_file=None, file_info=None, verbose=None)

        parse data and save report to ``output_file``. If ``output_file`` is ``None``, save to default path.
        It stops tracing first. When VizTracer sends the report to a report server, for multiple processes,
        it starts tracing again after saving.
    
    .. py:method:: start()

        start tracing

    .. py:method:: stop(stop_option=None)

        stop tracing. The only valid value for ``stop_option`` is ``"flush_as_finish"``. When
        defined, VizTracer will log all the unfinished functions.

    .. py:method:: register_exit()

        save the report when the process exits. On the main thread, if ``SIGTERM`` has the default
        action, it also sets a ``SIGTERM`` handler that saves the report right away and then
        terminates the process by ``SIGTERM`` like an untraced one, so ``finally`` blocks,
        context managers and ``atexit`` callbacks don't run. The process that collects the
        reports of its child processes, like the main process of ``viztracer``, raises
        ``SystemExit`` instead, so ``finally`` blocks and context managers can stop the child
        processes it waits for.
        ``SIG_IGN`` or a ``SIGTERM`` handler you set before is kept, and a handler you set after
        replaces it. If ``SIGURG`` has the default action, it sets a ``SIGURG`` handler that does
        nothing. ``multiprocessing.Pool.terminate()`` sends ``SIGURG`` every second to a worker that
        hasn't exited yet, to wake it up to handle ``SIGTERM``. A ``SIGURG`` handler you set in a
        pool worker runs then, and with ``SIG_IGN`` the worker can't be woken up.
        ``viztracer`` and the processes it traces call it for you.
        See :ref:`generic multi process support <generic_multi_process>`.

    .. py:method:: terminate()

        terminate the plugins, and undo :py:meth:`register_exit`: restore the previous ``SIGTERM``
        and ``SIGURG`` handlers and don't save the report at exit. Call it after :py:meth:`save`.
        ``with VizTracer()`` calls it for you, even if :py:meth:`save` raises.

    .. py:method:: clear()

        clear all the collected data. The tracer needs to be stopped

    .. py:method:: parse()

        parse the data collected, return number of total entries

    .. py:method:: enable_thread_tracing()

        Not needed on Python3.12+.

        enable tracing in the current thread, useful when you use multi-thread without builtin threading module

    .. py:method:: add_variable(name, var, event="instant")

        :param str name: name of this variable
        :param object var: variable to be added
        :param str event: one of ``instant`` or ``counter``

        Add variable to the report. ``event`` determines the logging type.

    .. py:method:: add_instant(name, args, scope="g")
        
        :param str name: name of this instant event
        :param object args: the arguments of this instant event
        :param str scope: one of ``"g"``, ``"p"`` or ``"t"`` for global, process or thread level event

        Add instant event to the report.

    .. py:method:: add_counter(name, args)
        
        :param str name: name of this counter event
        :param object args: the arguments of this counter event

        Add counter event to the report.

    .. py:method:: add_raw(raw)
        
        :param object raw: the raw chrome trace event to add to the report

        Add a raw event to the report.

    .. py:method:: add_func_args(name, key, value)
        
        :param str key: key to display in the report
        :param object value: a jsonifiable object

        This method allows you to attach args to the current function, which will show in the report when you click on the function 

    .. py:method:: log_event(event_name)

        :param str event_name: name of this event that will appear in the result
        :return: VizEvent object that should only be used with ``with`` statement
        :rtype: VizEvent

        .. code-block:: python

            with get_tracer().log_event("event name"):
                # some code here

    .. py:method:: set_afterfork(callback, *args, **kwargs)

        :param callable callback: the callback function after fork, should take a ``VizTracer`` object as the first argument
        :param list args: positional arguments to ``callback``
        :param dict kwargs: keyword arguments to ``callback``

        This method will register a callback function after the process is forked. If you want different behavior on child
        processes with ``multiprocessing``, you can utilize this method

        Notice that the ``callback`` argument should be a ``callable`` that takes a ``VizTracer`` object as the first argument

        .. code-block:: python

            from viztracer import get_tracer

            def afterfork_callback(tracer):
                tracer.max_stack_depth = 10
            
            get_tracer().set_afterfork(afterfork_callback)

    .. py:method:: getts()

        :return: current timestamp in us
        :rtype: int

        Get current timestamp in us

    .. py:method:: get_base_time()

        :return: the base time of the tracer in ns
        :rtype: int

        Get the base time of the tracer. It's measured on every call, because on platforms
        where the timestamp clock is not adjusted by NTP, like macOS, it drifts by a few
        microseconds per second.


Threads and tracer state
------------------------

VizTracer can be used from many threads, with these rules:

* Code run by the tracer, like the ``__repr__`` of an argument or ``log_func_repr``, must not call
  tracer APIs or block on other threads. Methods that control the tracer raise ``RuntimeError``
  from this code. ``pause()``, ``resume()``, ``get_func_args()`` and the methods that add events,
  like :py:meth:`add_instant`, do nothing. So a signal handler that controls the tracer, like the
  ones ``install()`` sets, does nothing if the signal arrives while this code runs, and
  ``log_gc`` misses the collections that run in it.
* :py:meth:`clear`, ``load()``, ``dump()`` and ``reset_stack()`` need a stopped tracer.
  :py:meth:`parse` and :py:meth:`save` stop it first. ``get_func_args()`` returns ``None`` while
  stopped.
* The settings, like ``max_stack_depth``, can't be changed while tracing.
* Only one tracer can trace at a time in a process. Use ``viztracer.get_tracer()`` to log to it.
* Methods that control the tracer, like :py:meth:`start`, :py:meth:`stop`, :py:meth:`save`,
  :py:meth:`parse`, :py:meth:`clear`, ``load()`` and ``dump()``, raise ``RuntimeError`` when they
  overlap with one in another thread, for any tracer.
* With ``log_only``, a thread only traces the calls in its own ``@log_only`` functions.
* Don't change the objects passed to the methods that add events until the report is written.
* Forking from native code, or from code run by the tracer, is unsupported while tracing.
