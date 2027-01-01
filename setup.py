import platform
import shutil
import sys
import tempfile
from pathlib import Path

import setuptools
from setuptools.command.editable_wheel import editable_wheel

# Determine which attach binary to take into package
package_data = {
    "viztracer": [
        "py.typed",
        "snaptrace.pyi",
        "html/LICENSE",
        "web_dist/*",
        "web_dist/*/*",
        "web_dist/*/*/*",
        "attach_process/__init__.py",
        "attach_process/add_code_to_python_process.py",
        "attach_process/LICENSE",
    ],
}

if sys.platform == "win32":
    package_data["viztracer"].extend(
        [
            "attach_process/attach_x86.dll",
            "attach_process/attach_x86_64.dll",
            "attach_process/inject_dll.exe",
            "attach_process/inject_dll_amd64.exe",
            "attach_process/run_code_on_dllmain_amd64.dll",
            "attach_process/run_code_on_dllmain_x86.dll",
        ]
    )
elif sys.platform in ("linux", "linux2"):
    if platform.machine() == "i686":
        package_data["viztracer"].extend(
            [
                "attach_process/attach_linux_x86.so",
            ]
        )
    elif platform.machine() == "x86_64":
        package_data["viztracer"].extend(
            [
                "attach_process/attach_linux_amd64.so",
            ]
        )


# Python reads these when it starts. They have to be in site-packages, not in the
# package.
STARTUP_FILES = ["viztracer.pth", "viztracer.start"]
package_data["viztracer"].extend(f"../{name}" for name in STARTUP_FILES)


class EditableWheel(editable_wheel):
    def run(self):
        # An editable wheel only has the path of src, add the startup files.
        # Build the wheel again to list them in RECORD, or uv doesn't uninstall
        # them and Python prints an error whenever it starts.
        from wheel.wheelfile import WheelFile  # setuptools vendors it

        super().run()
        for path in Path(self.dist_dir).glob("viztracer-*editable*.whl"):
            with tempfile.TemporaryDirectory() as tmpdir:
                with WheelFile(path) as wheel:
                    if STARTUP_FILES[0] in wheel.namelist():
                        continue  # From an earlier build
                    wheel.extractall(tmpdir)
                for name in STARTUP_FILES:
                    shutil.copy(f"src/{name}", tmpdir)
                with WheelFile(path, "w") as wheel:
                    wheel.write_files(tmpdir)


setuptools.setup(
    cmdclass={"editable_wheel": EditableWheel},
    py_modules=["_viztracer_startup"],
    packages=setuptools.find_namespace_packages("src"),
    package_dir={"": "src"},
    package_data=package_data,
    ext_modules=[
        setuptools.Extension(
            "viztracer.snaptrace",
            sources=[
                "src/viztracer/modules/dump.c",
                "src/viztracer/modules/eventnode.c",
                "src/viztracer/modules/quicktime.c",
                "src/viztracer/modules/snaptrace.c",
                "src/viztracer/modules/snaptrace_member.c",
            ],
            extra_compile_args={"win32": []}.get(sys.platform, ["-Werror", "-std=c99"]),
            extra_link_args={"win32": []}.get(sys.platform, ["-lpthread"]),
        ),
    ],
)
