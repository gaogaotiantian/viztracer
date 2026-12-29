Plugins
=======

A plugin is a third party package that adds data to the trace. For example,
`vizplugins <https://github.com/gaogaotiantian/vizplugins>`_ adds CPU and memory usage.

Install the plugin, then pass it with ``--plugins``. It takes a list, so ``--`` is needed before the script.

.. code-block::

    pip install vizplugins
    viztracer --plugins vizplugins.cpu_usage -- my_script.py

The name is the module of the plugin, which you find in the documentation of the plugin.
To pass arguments to the plugin, quote them together with the name:

.. code-block::

    viztracer --plugins "vizplugins.cpu_usage -f 100" -- my_script.py

A plugin can also take everything in its arguments. This records both CPU and memory usage:

.. code-block::

    viztracer --plugins "vizplugins --cpu_usage --memory_usage" -- my_script.py

Inline, pass the same strings, or the plugin objects:

.. code-block:: python

    with VizTracer(plugins=["vizplugins.cpu_usage -f 100"]):
        # the code to trace

If you don't use ``with``, call ``tracer.terminate()`` after you save the trace, to stop the plugins.

.. code-block:: python

    tracer = VizTracer(plugins=["vizplugins.cpu_usage"])
    tracer.start()
    # the code to trace
    tracer.stop()
    tracer.save()
    tracer.terminate()

To write your own plugin, see :doc:`viz_plugin`.
