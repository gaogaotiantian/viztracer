Extra Log
=========

VizTracer can log more than function calls **without any change in your source code**.

.. list-table::
    :header-rows: 1
    :widths: 32 48 20

    * - Option
      - Logs
      - Inline
    * - ``--log_var <regex>...``
      - assignments to the variables, as text
      - no
    * - ``--log_number <regex>...``
      - assignments to the variables, as a graph
      - no
    * - ``--log_attr <regex>...``
      - assignments to the attributes
      - no
    * - ``--log_func_entry <regex>...``
      - a mark when the functions are called
      - ``log_func_entry``
    * - ``--log_func_exec <regex>...``
      - every assignment in the functions
      - no
    * - ``--log_exception``
      - raised exceptions
      - no
    * - ``--log_exit``
      - functions that run at exit
      - no
    * - ``--log_audit [<regex>...]``
      - audit events
      - ``log_audit``
    * - ``--log_func_args``
      - arguments of every function
      - ``log_func_args``
    * - ``--log_func_retval``
      - return value of every function
      - ``log_func_retval``
    * - ``--log_print``
      - ``print()`` calls, instead of printing
      - ``log_print``
    * - ``--log_gc``
      - garbage collections
      - ``log_gc``

The options marked "no" only work with the ``viztracer`` command. Passing them to ``VizTracer()`` raises ``ValueError``.

Options That Take Regexes
-------------------------

* The regex has to match the whole name. ``--log_var total`` logs the variable ``total``,
  ``--log_var "total.*"`` also logs ``total_count``.
* They take a list, so put ``--`` before your script: ``viztracer --log_var a b -- my_script.py``.
* Quote a regex that your shell would expand, like ``".*"``.

``--log_var``, ``--log_number``, ``--log_attr``, ``--log_func_exec`` and
``--log_exception`` apply to all the Python code that is loaded while tracing, including the libraries
you import and the child processes that VizTracer traces. Imports are slower with these options,
because the bytecode cache is not used.

Log Variable
------------

Log the value every time a matching variable is assigned, as an instant event with the ``repr`` of the value.
It's a ``print`` after each assignment that you don't have to write.

.. code-block::

    viztracer --log_var <var_name> -- my_script.py

Log Number
----------

Like `Log Variable`_, but as a counter event, which the viewer draws as a graph over time.
A value that is not a number is logged like ``--log_var`` does.

.. code-block::

    viztracer --log_number <var_name> -- my_script.py

Log Attribute
-------------

Log the value every time a matching attribute is assigned, on any object: ``self.attr_name``, ``obj.attr_name``
or ``obj_list[0].attr_name``.

.. code-block::

    viztracer --log_attr <attr_name> -- my_script.py

Log Function Entry
------------------

Log an instant event when a matching function is called, to mark important calls on the timeline.
The marks are added when the trace is saved. Only the calls in the trace are marked, and a generator
or a coroutine is marked every time it resumes.

.. code-block::

    viztracer --log_func_entry <func_name> -- my_script.py

.. code-block:: python

    tracer = VizTracer(log_func_entry=["func_name"])

Log Function Execution
----------------------

Log every assignment in the matching functions. They are listed with their line numbers under ``exec_steps``
in the arguments of the function call, which you see when you click the function in the viewer.

.. code-block::

    viztracer --log_func_exec <func_name> -- my_script.py

Log Audit
---------

Log `audit events <https://docs.python.org/3/library/audit_events.html>`_ as instant events.

.. code-block::

    # Some events
    viztracer --log_audit import builtins.input -- my_script.py

    # A regex
    viztracer --log_audit "os\..*" -- my_script.py

    # Every event
    viztracer --log_audit -- my_script.py

.. code-block:: python

    tracer = VizTracer(log_audit=["import", "os\\..*"])
    # Every event
    tracer = VizTracer(log_audit=[])

Log Exception
-------------

Log the exceptions raised with a ``raise`` statement as instant events, whether they are caught or not.
A bare ``raise`` is logged without the exception. Exceptions raised without a ``raise`` statement,
like the ``ValueError`` of ``int("not-an-int")``, are not logged.

.. code-block::

    viztracer --log_exception my_script.py

Log Function Arguments
----------------------

Log the ``repr`` of the arguments of every Python function. They are stored under ``func_args`` in the arguments
of the function call, which you see when you click the function in the viewer.

.. code-block::

    viztracer --log_func_args my_script.py

.. code-block:: python

    tracer = VizTracer(log_func_args=True)

**This has a very large overhead**, depending on your arguments and their ``__repr__``.

To attach your own data to a function call instead, see :py:meth:`VizTracer.add_func_args`.

Log Function Return Value
-------------------------

Log the ``repr`` of the return value of every Python function, stored under ``return_value``.
Nothing is logged for a function that exits with an exception.

.. code-block::

    viztracer --log_func_retval my_script.py

.. code-block:: python

    tracer = VizTracer(log_func_retval=True)

Log Function Argument And Return Value With Custom Function
-----------------------------------------------------------

To log something else than ``repr``, give your own function that takes the object and returns a string:

.. code-block:: python

    def myrepr(obj):
        if isinstance(obj, MyClass):
            return f"MyClass({obj.value})"
        return repr(obj)

    tracer = VizTracer(log_func_args=True, log_func_repr=myrepr)

``log_func_with_objprint`` uses `objprint <https://github.com/gaogaotiantian/objprint>`_,
which prints the attributes of the objects. It can't be used with ``log_func_repr``.

.. code-block::

    viztracer --log_func_args --log_func_with_objprint my_script.py

.. code-block:: python

    tracer = VizTracer(log_func_args=True, log_func_with_objprint=True)

The function runs while the tracer is recording, so it must not call the tracer.

Log Print
---------

Log what ``print()`` prints as instant events, so you can do print debugging on a timeline.
The text goes to the trace instead of the output.

.. code-block::

    viztracer --log_print my_script.py

.. code-block:: python

    tracer = VizTracer(log_print=True)

Log Garbage Collector
---------------------

Log every run of the cyclic garbage collector as a ``garbage collection`` span, inside the call that triggered it.
The span has the ``generation`` that was collected and the number of objects ``collected`` and ``uncollectable``.
Objects freed by reference counting are not garbage collections and are not logged.

.. code-block::

    viztracer --log_gc my_script.py

.. code-block:: python

    tracer = VizTracer(log_gc=True)

Log Exit data
-------------

``viztracer`` stops tracing when your program finishes. With ``--log_exit``, it also traces
the functions that run at exit, like the ones registered with ``atexit``.

.. code-block::

    viztracer --log_exit my_script.py

Work with ``logging`` module
----------------------------

``VizLoggingHandler`` is a ``logging`` handler that logs the records as instant events.

.. code-block:: python

    import logging

    from viztracer import get_tracer
    from viztracer.vizlogging import VizLoggingHandler

    handler = VizLoggingHandler()
    handler.setTracer(get_tracer())
    logging.basicConfig(handlers=[handler])

If the tracer is ``None``, the handler does nothing.
