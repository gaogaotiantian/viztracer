# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

from .base_tmpl import BaseTmpl


class TestVizEvent(BaseTmpl):
    def test_basic(self):
        with self.trace() as tracer:
            with tracer.log_event("event"):
                a = []
                a.append(1)
        self.assertEventNumber(tracer.data, 2)
