import platform
import sys

import setuptools
from setuptools.command.build_py import build_py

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


class BuildPy(build_py):
    # Install the startup files next to the package, Python only reads them in
    # site-packages
    startup_files = ["viztracer.pth", "viztracer.start"]

    def run(self):
        super().run()
        if not self.editable_mode:
            for name in self.startup_files:
                self.copy_file(f"src/{name}", f"{self.build_lib}/{name}")

    def get_outputs(self, include_bytecode=1):
        outputs = super().get_outputs(include_bytecode)
        if not self.editable_mode:
            outputs.extend(f"{self.build_lib}/{name}" for name in self.startup_files)
        return outputs


setuptools.setup(
    cmdclass={"build_py": BuildPy},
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
