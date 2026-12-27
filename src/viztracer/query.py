# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import os
import re
import subprocess
import sys

from . import __version__


def query_main() -> int:
    usage = """usage: vizquery <command> [args...]

Query VizTracer traces with Perfetto Trace Processor.

Commands:
  query, server, interactive, export   Forward to Perfetto unchanged.
  perfetto                            Run any Perfetto command.
  --version                           Show VizTracer and Perfetto versions.
  -h, --help                          Show this help."""
    args = sys.argv[1:]
    if not args or args[0] in ("-h", "--help"):
        print(usage)
        return 0

    wrapper = os.path.join(os.path.dirname(__file__), "web_dist", "trace_processor")
    if args[0] == "--version":
        with open(wrapper, encoding="utf-8") as f:
            match = re.search(
                r"tools/(?:release/)?roll-prebuilts v(\d+\.\d+)", f.read()
            )
        assert match is not None
        print(f"vizquery {__version__} (Perfetto trace processor v{match.group(1)})")
        return 0

    if args[0] == "perfetto":
        args = args[1:]
    elif args[0] not in ("query", "server", "interactive", "export"):
        print(f"vizquery: unknown command {args[0]!r}\n\n{usage}", file=sys.stderr)
        return 2

    cmd = [sys.executable, wrapper, *args]
    if sys.platform == "win32":
        sys.exit(subprocess.call(cmd))
    os.execv(sys.executable, cmd)


if __name__ == "__main__":
    sys.exit(query_main())
