VizPlugin
=========

This page is for writing your own plugin. To use one, see :doc:`plugins`.

A plugin is a class that inherits ``VizPluginBase``. VizTracer sends it messages while tracing,
and the plugin can add its own events to the trace.

.. code-block:: python

    from viztracer.vizplugin import VizPluginBase

    class MyPlugin(VizPluginBase):
        def support_version(self):
            return "2.0.0"

        def message(self, m_type, payload):
            if m_type == "event":
                if payload["when"] == "pre-start":
                    ...  # start collecting your data
                elif payload["when"] == "post-stop":
                    ...  # stop collecting
                elif payload["when"] == "pre-save":
                    return {"action": "handle_data", "handler": self.add_data}
            elif m_type == "command":
                if payload["cmd_type"] == "terminate":
                    # release all the resources here
                    return {"success": True}
            return {}

        def add_data(self, data):
            # my_events is the list of events you collected
            data["traceEvents"].extend(self.my_events)

.. py:class:: VizPluginBase()

    .. py:method:: support_version()

        Return the latest version of VizTracer that the plugin is written for, like ``"2.0.0"``.
        You have to override it. VizTracer warns if this version is newer than itself.

    .. py:method:: message(m_type, payload)

        Handle a message from VizTracer.

        :param str m_type: ``"event"`` or ``"command"``
        :param dict payload: the content of the message
        :rtype: dict

        The base class answers the ``terminate`` command and ignores everything else.

Messages
--------

**Event**: ``m_type`` is ``"event"`` and ``payload`` is ``{"when": <when>}``.

.. list-table::
    :header-rows: 1
    :widths: 20 80

    * - ``when``
      - Sent
    * - ``initialize``
      - when the tracer is created
    * - ``pre-start``
      - before tracing starts
    * - ``post-stop``
      - after tracing stops
    * - ``pre-save``
      - when the trace is saved

Return ``{}`` to do nothing, or an action.

**Command**: ``m_type`` is ``"command"`` and ``payload`` is ``{"cmd_type": "terminate"}``.
Release your resources and return ``{"success": True}``. Anything else raises ``VizPluginError``.

``terminate`` is sent before ``viztracer`` exits and at the end of ``with VizTracer()``. Other inline users have
to call ``tracer.terminate()``.

Actions
-------

The only action is ``handle_data``, to add data to the trace when it's saved. Return it for ``pre-save``,
it's ignored for the other events:

.. code-block:: python

    return {"action": "handle_data", "handler": my_handler}

VizTracer calls ``my_handler(data)`` with ``{"traceEvents": [], "metadata": {}}``.
Append your events to ``data["traceEvents"]``, in the
`Trace Event Format <https://docs.google.com/document/d/1CvAClvFfyA5R-PhYUmn5OOQtYMH4h6I0nSsKchNAySU>`_,
and set keys in ``data["metadata"]``.

* Use ``tracer.getts()`` for the timestamps, so they line up with the other events.
* Every event needs its own ``pid`` and ``tid``.
* The handler can't read or change the events that VizTracer recorded.
* When several processes set the same metadata key, the last one that finishes wins.

Make Your Plugin Accessible
---------------------------

For ``--plugins`` and ``VizTracer(plugins=["..."])`` to find your plugin, define ``get_vizplugin(arg)``
in the module that users name, and return the plugin object from it.

* For ``--plugins my_package``, define it in ``my_package/__init__.py``.
* For ``--plugins my_package.cpu``, define it in ``my_package/cpu.py``.

``arg`` is the whole string that the user gave, like ``"my_package.cpu -f 100"``. Parsing it is up to you.

.. code-block:: python

    def get_vizplugin(arg):
        options = arg.split()[1:]
        return MyPlugin()
