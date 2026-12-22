# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt


import builtins
import io
import json
import os
import tempfile
from contextlib import redirect_stdout

from viztracer import VizTracer
from viztracer.vizplugin import VizPluginBase, VizPluginError

from .cmdline_tmpl import CmdlineTmpl


class MyPlugin(VizPluginBase):
    def __init__(self, terminate_well=True):
        self.event_counter = 0
        self.handler_triggered = False
        self.received = None
        self.terminate_well = terminate_well

    def support_version(self):
        return "0.10.5"

    def message(self, m_type, payload):
        def f(data):
            self.handler_triggered = True
            self.received = (list(data["traceEvents"]), dict(data["metadata"]))
            data["traceEvents"].append(
                {
                    "ph": "X",
                    "name": "plugin-event",
                    "ts": 1,
                    "dur": 1,
                    "pid": 0,
                    "tid": 0,
                }
            )
            data["metadata"].update(
                {
                    "plugin_key": "plugin-value",
                    "functions": "plugin-function",
                    "output_file": "metadata-only",
                    "viztracer_version": "plugin-version",
                    "viztracer_base_time_ns": 123,
                }
            )

        self.event_counter += 1
        if m_type == "event" and payload["when"] == "pre-save":
            return {
                "action": "handle_data",
                "handler": f,
            }

        if m_type == "command":
            if payload["cmd_type"] == "terminate":
                return {"success": self.terminate_well}
        return {}


class MyPluginIncomplete(VizPluginBase):
    pass


class MyPluginFuture(VizPluginBase):
    def support_version(self):
        return "9999.999.99"


class TestVizPlugin(CmdlineTmpl):
    def test_basic(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            for mode in ("single", "server"):
                for parsed in (True, False):
                    with self.subTest(mode=mode, parsed=parsed):
                        path = os.path.join(tmpdir, "result.json")
                        pl = MyPlugin()
                        tracer = VizTracer(
                            plugins=[pl],
                            verbose=0,
                            output_file=path,
                            ignore_multiprocess=mode != "server",
                        )
                        tracer.start()
                        tracer.add_instant("core-event")
                        tracer.stop()
                        if parsed:
                            tracer.parse()
                        tracer.save()
                        with open(path, encoding="utf-8") as f:
                            report = json.load(f)
                        self.assertEqual(pl.event_counter, 4)
                        self.assertEqual(pl.received, ([], {}))
                        names = [event["name"] for event in report["traceEvents"]]
                        self.assertIn("core-event", names)
                        self.assertIn("plugin-event", names)
                        self.assertEqual(
                            report["metadata"]["plugin_key"], "plugin-value"
                        )
                        self.assertEqual(
                            report["metadata"]["functions"], "plugin-function"
                        )
                        self.assertEqual(
                            report["metadata"]["output_file"], "metadata-only"
                        )
                        self.assertEqual(
                            report["metadata"]["viztracer_version"], "plugin-version"
                        )
                        self.assertEqual(
                            report["metadata"]["viztracer_base_time_ns"], 123
                        )
                        tracer.terminate()

    def test_invalid(self):
        invalid_pl = []
        with self.assertRaises(TypeError):
            _ = VizTracer(plugins=[invalid_pl])
        with self.assertRaises(NotImplementedError):
            _ = VizTracer(plugins=[MyPluginIncomplete()])

    def test_terminate(self):
        pl = MyPlugin()
        with VizTracer(plugins=[pl], verbose=0):
            _ = []

        pl = MyPlugin(terminate_well=False)
        with self.assertRaises(VizPluginError):
            with VizTracer(plugins=[pl], verbose=0):
                _ = []

    def test_pre_start_error(self):
        class BrokenPlugin(MyPlugin):
            def message(self, m_type, payload):
                if m_type == "event" and payload["when"] == "pre-start":
                    raise RuntimeError("pre-start failed")
                return super().message(m_type, payload)

        system_print = builtins.print
        tracer = VizTracer(plugins=[BrokenPlugin()], log_print=True, verbose=0)
        # A failed start() is undone, so print is restored and a retry runs again
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                with tracer:
                    pass
            self.assertIs(builtins.print, system_print)

    def test_version(self):
        pl = MyPluginFuture()
        s = io.StringIO()
        with redirect_stdout(s):
            with VizTracer(plugins=[pl], verbose=0):
                _ = []
        output = s.getvalue()
        self.assertEqual(output.count("support version is higher"), 1)

    def test_cmdline(self):
        self.template(
            [
                "viztracer",
                "--plugin",
                "tests.modules.dummy_vizplugin",
                "--",
                "cmdline_test.py",
            ]
        )
        self.template(
            [
                "viztracer",
                "--plugin",
                "tests.modules.dummy_vizplugin_wrong",
                "--",
                "cmdline_test.py",
            ],
            success=False,
        )
        self.template(
            ["viztracer", "--plugin", "tests.modules", "--", "cmdline_test.py"],
            success=False,
        )
        self.template(
            ["viztracer", "--plugin", "invalid", "--", "cmdline_test.py"], success=False
        )
