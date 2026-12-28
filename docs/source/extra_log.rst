Extra Log
=========

VizTracer features with many extra log possibilities **without even changing your source code**. 
You can start VizTracer from command line and use command line arguments to control what
you need to log.

Most of the features analyzes the AST generated from the source code and add nodes into it, so
the overhead is minimal. However, some features like ``log_func_args`` will introduce a large overhead.

The options that change the source code (``--log_var``, ``--log_number``, ``--log_attr``, ``--log_func_entry``,
``--log_func_exec``, ``--log_exception`` and ``--magic_comment``) work with a script, ``-m`` and ``-c``, and in
traced child processes. They apply to every module compiled while tracing, including libraries the program imports.
VizTracer skips the bytecode cache while they are on, so all these modules are compiled from source and imports are slower.
These options, and ``--log_exit``, are only available on the command line.

Log Variable
------------

You can log any variable using regex matching to the variable name.
This is like adding ``print`` after assigning the variable without actually writing the code.
The log will appear in the report as an Instant Event, and the variables ``repr`` will be showed

.. code-block:: 

    viztracer --log_var <var_name> -- my_script.py

``--`` is added to resolve the ambiguity. Every time a variable matches regex ``<var_name>`` is assigned a value, it will be logged.
If you don't know what regex is, simply using the full name of the variable as ``<var_name>`` will allow you to log the variable

Log Number
----------

Similar to `Log Variable`_, you can log any variable as a number, which will be logged as Counter Event. 
The report will visualize the number through time as a separate signal like ``VizCounter`` did. 

.. code-block:: 

    viztracer --log_number <var_name> -- my_script.py

``--`` is added to resolve the ambiguity. Every time a variable matches regex ``<var_name>`` is assigned a value, it will be logged.
If you don't know what regex is, simply using the full name of the variable as ``<var_name>`` will allow you to log the variable

A non-numeric value is logged as an Instant Event with its ``repr`` instead.

Log Attribute
-------------

You can log writes to attributes based on the name of the attribute. This is useful when you want to track an attribute of
an object, but there are just too many entries to it. It could be ``self.attr_name``, ``obj.attr_name`` or even 
``obj_list[0].attr_name``. With ``log_attr`` you can log the attributes matching the regex as an Instant Event.

.. code-block:: 

    viztracer --log_attr <attr_name> -- my_script.py

``--`` is added to resolve the ambiguity. Every time an attribute matches regex ``<attr_name>`` is assigned a value, it will be logged.
If you don't know what regex is, simply using the full name of the attribute as ``<attr_name>`` will allow you to log the attribute

Log Function Entry
------------------

You can log when a function is called. This is helpful to label the timeline for some crucial function.
The log will be displayed as an Instant Event.

.. code-block:: 

    viztracer --log_func_entry <func_name> -- my_script.py

``--`` is added to resolve the ambiguity. Every time an function matches regex ``<func_name>`` is called, it will be logged.
If you don't know what regex is, simply using the full name of the function as ``<func_name>`` will allow you to log the function 

Log Function Execution
----------------------

You can log function execution details. VizTracer will record all the assignments in specified functions and display
them in the detailed information of the generated report. The log will be showed in function entry's ``args`` list.

.. code-block:: 

    viztracer --log_func_exec <func_name> -- my_script.py

``--`` is added to resolve the ambiguity. Every time an function matches regex ``<func_name>`` is called, its execution will be logged.
If you don't know what regex is, simply using the full name of the function as ``<func_name>`` will allow you to log the function 

Log Audit
---------

You can log audit events introduced since python 3.8. The audit events will be logged as instant events.

.. code-block::

    # -- is added to resolve ambiguity
    viztracer --log_audit import builtins.input -- my_script.py

    # regex is supported
    viztracer --log_audit os.* -- my_script.py

    # If no argument is given, log every audit
    viztracer --log_audit -- my_script.py

    # You sometimes need to quote the regex to avoid command line ambiguity
    # (Linux terminal would think that you are passing files starts with '.')
    viztracer --log_audit ".*" -- my_script.py

Log Exception
-------------

You can log exceptions raised by ``raise`` statements in your Python code. Each one, whether caught
or not, will be displayed as an Instant Event in the report. A bare ``raise`` is logged as
``Exception = None``, without the exception value. Exceptions raised without a ``raise`` statement,
for example inside ``int("not-an-int")``, are not logged, and neither is an exception raised while
evaluating the expression after ``raise``.

VizTracer does this by rewriting ``raise`` statements when it compiles the source code, so it only
covers the script file and the modules it imports from source. Code run with ``-c`` or ``-m``, and
modules loaded from existing cached bytecode (``.pyc``), are not covered.

.. code-block:: 

    viztracer --log_exception my_script.py

Log Function Arguments 
----------------------

You can log every function's arguments as ``string``, aka their ``__repr__``. The arguments will be stored in each python function entry 
under ``args["func_args"]``. You can overwrite the object's ``__repr__`` function to log the object as you need.
An argument that was deleted from the function, like with ``del x``, is logged as ``<NULL>``.

You can enable this feature in command line or using inline. 

.. code-block:: 
    
    viztracer --log_func_args my_script.py

.. code-block:: python
    
    tracer = VizTracer(log_func_args=True)

**This feature will introduce a very large overhead(depends on your argument list), so be aware of it**

You can log additional arbitrary (key, value) pairs for your function entry using ``add_func_args()``. Refer to :doc:`viztracer` for it's usage

Log Function Return Value
-------------------------

VizTracer can log every function's return value as ``string``, aka it's ``__repr__``. The return value will be stored in each python function entry 
under ``args["return_value"]``. You can overwrite the object's ``__repr__`` function to log the object as you need.
A function that exits with an exception has no return value logged.

You can enable this feature in command line or using inline. 

.. code-block:: 
    
    viztracer --log_func_retval my_script.py

.. code-block:: python
    
    tracer = VizTracer(log_func_retval=True)

Log Function Argument And Return Value With Custom Function
-----------------------------------------------------------

You can log every function's arguments and return value with a custom function. You can feed your own function to ``VizTracer``

.. code-block:: python

    def myrepr(obj):
        if isinstance(obj, MyClass):
            return f"MyClass({obj.value})"
        return repr(obj)

    tracer = VizTracer(log_func_args=True, log_func_repr=myrepr)

From the CLI, you can use the ``--log_func_with_objprint`` option to log with objprint

.. code-block::

    viztracer --log_func_args --log_func_with_objprint my_script.py

Log Print
---------

You can intercept ``print()`` function and record the data it prints to the report as an Instant Event. This is like doing print debug on timeline.

You can do this simply by:

.. code-block:: 

    viztracer --log_print my_script.py

OR

.. code-block:: python

    tracer = VizTracer(log_print=True)

Log Garbage Collector
---------------------

You can log the optional garbage collector module in Python. Notice that in CPython, most garbage collection is done using 
reference count. The garbage collector module is only responsible for the cycle reference. So this feature is mainly used
to detect cycle reference collection status, and the time consumed by running the optional garbage collector.

Each collection is logged as a span on its own "garbage collection" track in the process, so it does not mix with the
call stack of the thread that triggered it. The span has the ``generation`` that was collected, and the number of
objects ``collected`` and ``uncollectable``. A collection is only logged if the tracer is collecting for all of it.

You can do this simply by:

.. code-block:: 

    viztracer --log_gc my_script.py

OR

.. code-block:: python

    tracer = VizTracer(log_gc=True)

Log Exit data
-------------

Normally VizTracer only logs the executed code in "execution phase", or "within exec() function". You can, however, log functions
in ``atexit`` or other on-exit hooks.

.. code-block::

    viztracer --log_exit my_script.py

Work with ``logging`` module
----------------------------

VizTracer can work with python builtin ``logging`` module by adding a handler to it. The report will show logging
data as Instant Events.

.. code-block:: python

    from viztracer import VizTracer
    from viztracer.vizlogging import VizLoggingHandler

    tracer = VizTracer()
    handler = VizLoggingHandler()
    handler.setTracer(tracer)
    # A handler is added to logging so logging will dump data to VizTracer
    logging.basicConfig(handlers = [handler])
