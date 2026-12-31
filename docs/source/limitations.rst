Limitations
===========

* **Other profilers and debuggers.** VizTracer uses ``sys.monitoring`` on Python 3.12+ and ``sys.setprofile()`` on Python 3.11.
  Tools that use the same mechanism, like ``cProfile``, can conflict with it.

* **One tracer at a time.** Only one ``VizTracer`` can trace at a time in a process.

* **os._exit().** A process that exits with ``os._exit()`` can't save its trace. Use ``sys.exit()`` instead,
  or call :py:meth:`VizTracer.flush` right before it.
  See `this issue <https://github.com/gaogaotiantian/viztracer/issues/340>`_ for details.

* **Code that inspects __main__.** The ``viztracer`` command runs your script in its own ``__main__`` module.
  Code that depends on how the main module is set up may behave differently. If it does, use VizTracer inline.

* **The trace is kept in memory.** The trace is written when tracing ends, and only the most recent
  ``tracer_entries`` events are kept. For a long-running program, use :doc:`filters <filter>` or ``@trace_and_save``.

* **WSL1.** The clock of WSL1 is `slow and coarse <https://github.com/microsoft/WSL/issues/77>`_, which adds overhead. Use WSL2.

* **Platform specific features.** :doc:`remote_attach` only works on Linux. ``multiprocessing.Pool`` is not traced on Windows.
