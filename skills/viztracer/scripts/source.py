"""Usage: python3 source.py TRACE [FILE [FIRST[-LAST]]]"""

import csv
import shutil
import subprocess
import sys
from pathlib import Path

trace, *args = sys.argv[1:] or sys.exit(__doc__)
tool = Path(sys.executable).with_name("vizquery")
tool = tool if tool.exists() else shutil.which("vizquery") or "vizquery"
sql = """SELECT hex(f.key), hex(json_extract(f.value, '$[0]')), json_extract(f.value, '$[1]')
FROM metadata, json_each(str_value, '$.files') f
WHERE name = 'json_metadata.viztracer_file_info'"""
cmd = [tool, "query", "--format", "csv", "--no-agent", "-f", "-", trace]
out = subprocess.run(cmd, input=sql, capture_output=True, text=True)
if out.returncode:
    sys.exit("vizquery failed: " + " ".join(out.stderr.split()))
rows = list(csv.reader(out.stdout.splitlines()))[1:]
rows = sorted((bytes.fromhex(p).decode(), s, n) for p, s, n in rows)
if not args:
    for path, _, n in rows:
        print(n, path)
    sys.exit()
match = [r for r in rows if ("/" + r[0]).endswith("/" + args[0])]
match = [r for r in match if r[0] == args[0]] or match
if len(match) != 1:
    print("Candidates:", *(r[0] for r in match or rows), file=sys.stderr)
    sys.exit(2)
lines = bytes.fromhex(match[0][1]).splitlines(True)
if not args[1:]:
    sys.stdout.buffer.write(b"".join(lines))
    sys.exit()
first, dash, last = args[1].partition("-")
try:
    first, last = int(first), int(last or (len(lines) if dash else first))
except ValueError:
    sys.exit(__doc__)
for n in range(first, min(last, len(lines)) + 1):
    sys.stdout.buffer.write(f"{n}\t".encode() + lines[n - 1])
