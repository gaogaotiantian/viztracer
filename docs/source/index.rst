VizTracer
=========

VizTracer is a low-overhead tracer for Python. It records every function entry and exit,
plus the extra events you ask for, and shows them on a timeline, so you can see what
your program did and where the time went.

It comes with four commands:

* ``viztracer`` traces a program and writes a trace file.
* ``vizviewer`` shows a trace file in the browser.
* ``vizquery`` queries a trace file with SQL.
* ``vizcloud`` uploads a trace file to `viztracer.dev <https://viztracer.dev>`_ and shares it with a link.

.. code-block::

    pip install viztracer
    viztracer my_script.py
    vizviewer result.json

New here? Read :doc:`basic_usage`, then pick a recipe from :doc:`workflows`.
Looking for an option or a method? See :doc:`cli` and :doc:`viztracer`.

.. toctree::
   :maxdepth: 1
   :caption: Getting Started

   installation
   basic_usage
   workflows
   vizquery
   vizcloud
   global_tracer
   limitations
   migration

.. toctree::
   :maxdepth: 1
   :caption: Advanced Features

   filter
   custom_event_intro
   extra_log
   concurrency
   remote_attach
   plugins

.. toctree::
   :maxdepth: 1
   :caption: API Reference

   cli
   viztracer
   decorator
   custom_event
   viz_plugin

.. toctree::
   :maxdepth: 1
   :caption: About

   sponsor
   contact
   license
