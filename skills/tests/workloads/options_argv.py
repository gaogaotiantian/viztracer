"""Known answer: the program receives its own -o option and value."""

import sys

assert sys.argv[1:] == ["-o", "program.json"]
