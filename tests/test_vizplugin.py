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
        self.terminate_well = terminate_well

    def support_version(self):
        return "0.10.5"

    def message(self, m_type, payload):
        def f(data):
            assert data == {"traceEvents": [], "metadata": {}}
            data["traceEvents"].append(
                {
                    "ph": "i",
                    "name": "plugin-event",
                    "ts": 1,
                    "pid": 0,
                    "tid": 0,
                    "s": "g",
                }
            )
            data["metadata"]["plugin_key"] = "plugin-value"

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
            for ignore_multiprocess in (True, False):
                with self.subTest(ignore_multiprocess=ignore_multiprocess):
                    path = os.path.join(tmpdir, "result.json")
                    with VizTracer(
                        plugins=[MyPlugin()],
                        verbose=0,
                        output_file=path,
                        ignore_multiprocess=ignore_multiprocess,
                    ):
                        pass
                    with open(path, encoding="utf-8") as f:
                        report = json.load(f)
                    self.assertEqual(report["metadata"]["plugin_key"], "plugin-value")
                    self.assertIn(
                        "plugin-event", [e["name"] for e in report["traceEvents"]]
                    )

    def test_handle_data_only_on_save(self):
        calls = []

        class EagerPlugin(MyPlugin):
            def message(self, m_type, payload):
                if m_type == "event":
                    return {"action": "handle_data", "handler": calls.append}
                return super().message(m_type, payload)

        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "result.json")
            with VizTracer(plugins=[EagerPlugin()], verbose=0, output_file=path):
                pass
        self.assertEqual(calls, [{"traceEvents": [], "metadata": {}}])

    def test_invalid(self):
        invalid_pl = []
        with self.assertRaises(TypeError):
            _ = VizTracer(plugins=[invalid_pl])
        with self.assertRaises(NotImplementedError):
            _ = VizTracer(plugins=[MyPluginIncomplete()])

    def test_terminate(self):
        pl = MyPlugin()
        with self.trace(plugins=[pl]):
            _ = []

        pl = MyPlugin(terminate_well=False)
        with self.assertRaises(VizPluginError):
            with self.trace(plugins=[pl]):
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
            with self.trace(plugins=[pl]):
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
