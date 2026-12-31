"""Log two events that partially overlap on one thread.

Partially overlapping complete events cannot nest, so the importer reports
slice_spill_overlapping_complete_event.
"""

import contextlib
import time

from viztracer import get_tracer

tracer = get_tracer()
first = contextlib.ExitStack()
second = contextlib.ExitStack()
first.enter_context(tracer.log_event("overlap_a"))
time.sleep(0.001)
second.enter_context(tracer.log_event("overlap_b"))
time.sleep(0.001)
first.close()
time.sleep(0.001)
second.close()
