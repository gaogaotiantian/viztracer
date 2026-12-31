# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import collections
import json
import os
import socket
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

from viztracer import VizTracer
from viztracer.patch import get_startup_config

from .cmdline_tmpl import CmdlineTmpl
from .util import cmd_with_coverage

# The patches don't recognize the commands of os.system()
PRELUDE = """
import os, shlex, subprocess, sys
def system(*args):
    args = [sys.executable, *args]
    if sys.platform == "win32":
        # cmd.exe removes the first and the last quote
        return os.system(f'"{subprocess.list2cmdline(args)}"')
    return os.system(shlex.join(args))
"""

CHILD = """
def child_func():
    child_var = 1
    return child_var
child_func()
"""


class TestStartup(CmdlineTmpl):
    """
    A child process can be traced by the patches, which run it with viztracer,
    or by the startup hook in viztracer.pth. It must never be traced by both.
    """

    def trace(self, script, args=(), **kwargs):
        # Returns the report and runs the checks for all the scripts
        result = []

        def check_func(data):
            result.append(data)

        with tempfile.TemporaryDirectory() as tmpdir:
            child = os.path.join(tmpdir, "child.py")
            with open(child, "w") as f:
                f.write(CHILD)
            output_path = os.path.join(tmpdir, "result.json")
            script = f"{PRELUDE}child = {child!r}\n" + textwrap.dedent(script)
            self.template(
                ["viztracer", *args, "-o", output_path, "cmdline_test.py"],
                expected_output_file=output_path,
                script=script,
                check_func=check_func,
                **kwargs,
            )
        return result[0]

    def count(self, data, name):
        # {pid: count} of the events
        return collections.Counter(
            event["pid"]
            for event in data["traceEvents"]
            if event["ph"] != "M" and name in event["name"].split(" ")
        )

    def reports(self, data):
        # {pid: number of reports}, each report has a process_name
        return collections.Counter(
            event["pid"]
            for event in data["traceEvents"]
            if event["name"] == "process_name"
        )

    def assertTracedOnce(self, data, children=1, name="child_func"):
        self.assertEqual(list(self.count(data, name).values()), [1] * children)
        self.assertEqual(list(self.reports(data).values()), [1] * (children + 1))

    def test_recognized(self):
        # The patches add viztracer to the command, the hook must skip it
        for args in ("[child]", "['-c', open(child).read()]", "['-Bm', 'child']"):
            with self.subTest(args=args):
                data = self.trace(f"""
                    import os, subprocess, sys
                    subprocess.run([sys.executable, *{args}], check=True,
                                   cwd=os.path.dirname(child))
                """)
                self.assertTracedOnce(data)

    def test_unrecognized(self):
        cases = {
            "system": "system(child)",
            "spawn": "os.spawnv(os.P_WAIT, sys.executable, [sys.executable, child])",
        }
        if sys.platform != "win32":
            cases["env"] = "subprocess.run(['env', sys.executable, child])"
            cases["shell"] = (
                "subprocess.run(['sh', '-c', shlex.join([sys.executable, child]) + '; true'])"
            )
            # The C library doesn't know about Python
            cases["native"] = (
                "ctypes.CDLL(None).system(shlex.join([sys.executable, child]).encode())"
            )
            cases["posix_spawn"] = (
                "os.waitpid(os.posix_spawn(sys.executable, [sys.executable, child],"
                " os.environ), 0)"
            )
            cases["module"] = "os.chdir(os.path.dirname(child));system('-Bmchild')"
        for name, code in cases.items():
            with self.subTest(name=name):
                data = self.trace(f"import ctypes, os, subprocess, sys\n{code}\n")
                self.assertEqual(list(self.count(data, "child_func").values()), [1])
                if name != "spawn":  # It forks a traced process on POSIX
                    self.assertTracedOnce(data)

    @unittest.skipIf(sys.platform == "win32", "Does not support Windows")
    def test_exec(self):
        # The forked process and the new program both report, with the same pid
        data = self.trace("""
            import os, sys
            if (pid := os.fork()) == 0:
                os.execv(sys.executable, [sys.executable, child])
            os.waitpid(pid, 0)
        """)
        self.assertEqual(list(self.count(data, "child_func").values()), [1])
        self.assertEqual(sorted(self.reports(data).values()), [1, 2])

        # The report is written before the main process becomes a new program,
        # which runs without tracing
        for env in ("", ", os.environ"):
            with self.subTest(env=env):
                func = "execve" if env else "execv"
                data = self.trace(
                    f"""
                    import os, sys
                    os.{func}(sys.executable, [sys.executable, child]{env})
                    """,
                    expected_stderr=r"\A\Z",
                )
                self.assertEqual(self.count(data, "child_func"), {})

    def test_instrument_once(self):
        # Source instrumentation of a module, by a patched and a hooked process.
        # It doesn't work for the main script of a hooked process, which Python
        # compiles without builtins.compile().
        for code in (
            "subprocess.run([sys.executable, '-c', 'import child'])",
            "system('-c', 'import child')",
        ):
            with self.subTest(code=code):
                data = self.trace(
                    f"""
                    import os, subprocess, sys
                    os.chdir(os.path.dirname(child))
                    {code}
                    """,
                    args=["--log_var", "child_var"],
                )
                self.assertTracedOnce(data)
                self.assertEqual(list(self.count(data, "child_var").values()), [1])

    def test_multiprocessing(self):
        methods = ["spawn"]
        if sys.platform != "win32":
            methods += ["fork", "forkserver"]
        for method in methods:
            with self.subTest(method=method):
                data = self.trace(f"""
                    import multiprocessing
                    def child_func():
                        pass
                    if __name__ == "__main__":
                        ctx = multiprocessing.get_context({method!r})
                        ps = [ctx.Process(target=child_func) for _ in range(2)]
                        for p in ps:
                            p.start()
                        for p in ps:
                            p.join()
                """)
                # The resource tracker and the fork server have no reports
                self.assertTracedOnce(data, children=2)

    @unittest.skipIf(sys.platform == "win32", "Does not support Windows")
    def test_multiprocessing_in_hooked_child(self):
        # All the processes below a process that the hook traces
        for method in ("spawn", "fork", "forkserver"):
            with self.subTest(method=method):
                data = self.trace(f"""
                    import multiprocessing, os, sys
                    def grandchild_func():
                        pass
                    if __name__ == "__main__":
                        if len(sys.argv) == 1:
                            system(__file__, "child")
                        else:
                            ctx = multiprocessing.get_context({method!r})
                            p = ctx.Process(target=grandchild_func)
                            p.start()
                            p.join()
                """)
                self.assertEqual(
                    list(self.count(data, "grandchild_func").values()), [1]
                )
                self.assertEqual(list(self.reports(data).values()), [1, 1, 1])

    def test_options(self):
        # Both have the same options, also the ones that aren't in init_kwargs
        code = "from viztracer import get_tracer; print(get_tracer().get_args())"
        data = self.trace(
            f"""
            import subprocess, sys
            args = [sys.executable, "-c", {code!r}]
            patched = subprocess.check_output(args)
            subprocess_init = subprocess.Popen.__init__
            subprocess.Popen.__init__ = subprocess.Popen.__originit__
            hooked = subprocess.check_output(args)
            subprocess.Popen.__init__ = subprocess_init
            assert patched == hooked, (patched, hooked)
            assert b"--log_var" in hooked, hooked
            """,
            args=["--log_func_with_objprint", "--trace_self", "--log_exception"]
            + ["--min_duration", "1us", "--log_var", "a.*", "b"],
        )
        self.assertEqual(list(self.reports(data).values()), [1, 1, 1])

    def test_helper_names_in_code(self):
        # It's not the resource tracker or the fork server of multiprocessing
        data = self.trace("""
            os.chdir(os.path.dirname(child))
            system("-c", "import child; 'resource_tracker forkserver'")
        """)
        self.assertEqual(list(self.count(data, "child_func").values()), [1])

    def test_addsitedir(self):
        # Process viztracer.pth again while a tracer is running
        data = self.trace("""
            import os, site, sys
            import _viztracer_startup
            from viztracer import get_tracer
            tracer = get_tracer()
            site.addsitedir(os.path.dirname(_viztracer_startup.__file__))
            assert get_tracer() is tracer
            assert "VIZTRACER_CHILD_KWARGS" in os.environ
        """)
        self.assertEqual(list(self.reports(data).values()), [1])

        # The first call can also be in a traced process. -S skips the startup.
        code = (
            "import os, site; from viztracer import get_tracer; t = get_tracer();"
            "site.addsitedir(os.environ['PYTHONPATH']); assert get_tracer() is t"
        )
        data = self.trace(f"""
            import os, subprocess, sys
            import _viztracer_startup
            path = os.path.dirname(_viztracer_startup.__file__)
            subprocess.run([sys.executable, "-S", "-c", {code!r}], check=True,
                           env={{**os.environ, "PYTHONPATH": path}})
        """)
        self.assertEqual(list(self.reports(data).values()), [1, 1])

    @unittest.skipIf(sys.platform == "win32", "Does not support Windows")
    def test_exec_directory(self):
        # Saving the trace before exec doesn't change the directory
        data = self.trace("""
            import os, sys
            if (pid := os.fork()) == 0:
                os.chdir(os.path.dirname(child))
                os.execv(sys.executable, [sys.executable, "child.py"])
            assert os.waitpid(pid, 0)[1] == 0
        """)
        self.assertEqual(list(self.count(data, "child_func").values()), [1])

    def run_failing_tracer(self, *prefix, **kwargs):
        # The hook connects, then it can't create the tracer. The program still
        # runs, without tracing. Returns its stderr.
        with socket.create_server(("127.0.0.1", 0)) as server:
            kwargs["report_endpoint"] = f"127.0.0.1:{server.getsockname()[1]}"
            env = {**os.environ, "VIZTRACER_CHILD_KWARGS": json.dumps(kwargs)}
            code = "from viztracer import get_tracer; print(get_tracer())"
            proc = subprocess.Popen(
                [*prefix, sys.executable, "-c", code],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            server.settimeout(60)
            conn, _ = server.accept()
            with conn:
                conn.sendall(b"\n")
                stdout, stderr = proc.communicate(timeout=60)
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(stdout.strip(), "None")
        return stderr

    def test_missing_plugin(self):
        stderr = self.run_failing_tracer(plugins=["no_such_plugin"])
        self.assertIn("no_such_plugin", stderr)

    @unittest.skipIf(sys.platform == "win32", "Can't delete the working directory")
    def test_deleted_cwd(self):
        tmpdir = tempfile.mkdtemp()
        command = 'cd "$0"; rmdir "$0"; exec "$@"'
        stderr = self.run_failing_tracer("sh", "-c", command, tmpdir)
        self.assertNotIn("Traceback", stderr)

    def test_silent_server(self):
        # Something else listens on the port and never answers
        with socket.create_server(("127.0.0.1", 0)) as server:
            kwargs = {"report_endpoint": f"127.0.0.1:{server.getsockname()[1]}"}
            env = {**os.environ, "VIZTRACER_CHILD_KWARGS": json.dumps(kwargs)}
            output = subprocess.check_output(
                [sys.executable, "-c", "print('done')"], env=env, text=True, timeout=60
            )
        self.assertEqual(output.strip(), "done")

    def test_no_report_server(self):
        # The process is the same as without the variable
        kwargs = {"report_endpoint": "127.0.0.1:1", "log_exception": True}
        code = (
            "import builtins, os, sys; from viztracer import get_tracer;"
            "assert get_tracer() is None; assert not sys.dont_write_bytecode;"
            "assert type(compile).__name__ == 'builtin_function_or_method';"
            "assert 'VIZTRACER_CHILD_KWARGS' not in os.environ"
        )
        env = {**os.environ, "VIZTRACER_CHILD_KWARGS": json.dumps(kwargs)}
        env.pop("PYTHONDONTWRITEBYTECODE", None)
        result = subprocess.run(
            [sys.executable, "-c", code], env=env, capture_output=True, text=True
        )
        self.assertEqual((result.returncode, result.stderr), (0, ""))

    def test_config(self):
        def config(report_endpoint="127.0.0.1:1", plugins=None, **kwargs):
            tracer = VizTracer(
                report_endpoint=report_endpoint, register_global=False, **kwargs
            )
            tracer.plugins = plugins  # Without importing them
            return get_startup_config(tracer)

        self.assertIsNone(config(report_endpoint=None))
        self.assertEqual(json.loads(config(plugins=("a", "b")))["plugins"], ["a", "b"])
        self.assertNotIn("plugins", json.loads(config(plugins=[object()])))
        # Not possible in json
        self.assertIsNone(config(log_audit=[object()]))

        self.assertEqual(
            json.loads(config(log_audit=collections.UserList(["open"])))["log_audit"],
            ["open"],
        )
        # The variable would be too long to start any program
        self.assertIsNone(config(include_files=[f"{i}.py" for i in range(5000)]))

    def test_viztracer_in_child(self):
        # The child has its own report, it must not be in ours
        data = self.trace("""
            import os, sys
            os.chdir(os.path.dirname(child))
            system("-m", "viztracer", "--quiet", "-o", "child.json", "child.py")
            assert os.path.exists("child.json")
        """)
        self.assertEqual(self.count(data, "child_func"), {})
        self.assertEqual(list(self.reports(data).values()), [1])

    def run_waiting_child(self, tmpdir, template, *cmd):
        # The child doesn't exit before the main process. PREPARE in the
        # template starts it.
        child = os.path.join(tmpdir, "child.py")
        with open(child, "w") as f:
            f.write(
                "import sys\nprint('ready', flush=True)\nsys.stdin.read()\n" + CHILD
            )
        shell = ["cmd", "/c"] if sys.platform == "win32" else ["env"]
        prepare = (
            f"p = subprocess.Popen({[*shell, sys.executable, child]!r},"
            " stdin=subprocess.PIPE, stdout=subprocess.PIPE); p.stdout.readline()"
        )
        main = os.path.join(tmpdir, "main.py")
        with open(main, "w") as f:
            f.write("import subprocess\n" + template.replace("PREPARE", prepare))
        result = subprocess.run(
            cmd_with_coverage([*cmd, main]),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        return result

    def test_child_waits_for_main(self):
        # The main process exits first, or both would wait forever
        with tempfile.TemporaryDirectory() as tmpdir:
            output_file = os.path.join(tmpdir, "result.json")
            result = self.run_waiting_child(
                tmpdir, "PREPARE\n", "viztracer", "--quiet", "-o", output_file
            )
            self.assertIn("still running", result.stdout)

            # The report server still saves everything. Its temporary directory
            # is the last thing it removes.
            deadline = time.monotonic() + 60
            while not os.path.exists(output_file) or any(
                name.startswith(".viztracer_") for name in os.listdir(tmpdir)
            ):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.1)
            with open(output_file) as f:
                data = json.load(f)
            self.assertTracedOnce(data)

    def test_child_waits_for_save(self):
        # The program goes on after save(), the report can't wait for its exit
        with tempfile.TemporaryDirectory() as tmpdir:
            output_file = os.path.join(tmpdir, "result.json")
            template = textwrap.dedent(f"""
                import json
                from viztracer import VizTracer
                with VizTracer(
                    output_file={output_file!r}, ignore_multiprocess=False, verbose=0
                ):
                    PREPARE
                with open({output_file!r}) as f:
                    json.load(f)
            """)
            result = self.run_waiting_child(tmpdir, template, sys.executable)
            self.assertIn("Stopped waiting for 1", result.stderr)

    @unittest.skipIf(sys.platform == "win32", "Closing the pipe is different")
    def test_child_waits_and_pipe_closed(self):
        # The report server can't tell the main process to exit first
        with tempfile.TemporaryDirectory() as tmpdir:
            template = textwrap.dedent("""
                import os
                from viztracer import get_tracer
                PREPARE
                os.close(get_tracer().report_server_process.stdout.fileno())
            """)
            output_file = os.path.join(tmpdir, "result.json")
            self.run_waiting_child(
                tmpdir, template, "viztracer", "--quiet", "-o", output_file
            )
            with open(output_file) as f:
                self.assertEqual(len(self.reports(json.load(f))), 1)

    def test_tracer_in_child(self):
        # The child creates a tracer with its own report. Ours has the events
        # before that.
        for ignore_multiprocess in (True, False):
            own = textwrap.dedent(f"""
                from viztracer import VizTracer
                def before(): pass
                def during(): pass
                if __name__ == "__main__":
                    before()
                    with VizTracer(output_file="own.json", verbose=0,
                                   ignore_multiprocess={ignore_multiprocess}):
                        during()
            """)
            with self.subTest(ignore_multiprocess=ignore_multiprocess):
                data = self.trace(f"""
                    import json, os
                    os.chdir(os.path.dirname(child))
                    with open("own.py", "w") as f:
                        f.write({own!r})
                    assert system("own.py") == 0
                    with open("own.json") as f:
                        events = json.load(f)["traceEvents"]
                    names = [event["name"].split(" ")[0] for event in events]
                    assert names.count("during") == 1 and "before" not in names, names
                """)
                self.assertTracedOnce(data, name="before")
                self.assertEqual(self.count(data, "during"), {})

    def test_tracer_in_patched_child(self):
        # Only the tracer of the hook is replaced
        self.trace("""
            import subprocess, sys
            code = "from viztracer import VizTracer; VizTracer(verbose=0).start()"
            result = subprocess.run([sys.executable, "-c", code], stderr=subprocess.PIPE)
            assert b"Another VizTracer is already tracing" in result.stderr, result
        """)

    def test_tracer_in_instrumented_child(self):
        # The instrumented code still works after the child's own tracers are gone
        self.trace(
            """
            import os
            os.chdir(os.path.dirname(child))
            with open("own.py", "w") as f:
                f.write("import child; from viztracer import VizTracer\\n")
                for _ in range(2):
                    f.write("with VizTracer(output_file='own.json', verbose=0): pass\\n")
                    f.write("child.child_func()\\n")
            assert system("own.py") == 0
            """,
            args=["--log_var", "child_var"],
        )

    @unittest.skipIf(sys.version_info < (3, 14), "Needs InterpreterPoolExecutor")
    def test_subinterpreter(self):
        # Python also runs the hook when a subinterpreter starts
        with tempfile.TemporaryDirectory() as tmpdir:
            sub = os.path.join(tmpdir, "sub.py")
            with open(sub, "w") as f:
                f.write(
                    CHILD + "from concurrent.futures import InterpreterPoolExecutor\n"
                    "with InterpreterPoolExecutor(1) as e:\n"
                    "    assert e.submit(abs, -1).result() == 1\n"
                )
            data = self.trace(f"""
                import os, sys
                assert system({sub!r}) == 0
            """)
        self.assertTracedOnce(data)

    def test_inactive(self):
        # Only while tracing child processes
        data = self.trace(
            """
            import os, sys
            assert "VIZTRACER_CHILD_KWARGS" not in os.environ
            system(child)
            """,
            args=["--ignore_multiprocess"],
        )
        self.assertEqual(self.count(data, "child_func"), {})
        data = self.trace("""
            import os, sys
            from viztracer import get_tracer
            assert "VIZTRACER_CHILD_KWARGS" in os.environ
            get_tracer().stop()
            assert "VIZTRACER_CHILD_KWARGS" not in os.environ
            system(child)
        """)
        self.assertEqual(self.count(data, "child_func"), {})

        # The file with the key of the report server is not read with -I
        data = self.trace("""
            import os, sys
            system("-I", child)
        """)
        self.assertEqual(self.count(data, "child_func"), {})

        # The hook doesn't slow down other Python processes
        code = "import sys; print('viztracer' in sys.modules)"
        output = subprocess.check_output([sys.executable, "-c", code], text=True)
        self.assertEqual(output.strip(), "False")
