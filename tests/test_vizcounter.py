# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

from viztracer import VizTracer
from viztracer.vizcounter import VizCounter

from .base_tmpl import BaseTmpl


class Hello(VizCounter):
    def __init__(self, tracer, name):
        super().__init__(tracer, name, trigger_on_change=False)


class TestCounterClass(BaseTmpl):
    def test_basic(self):
        with self.trace() as tracer:
            counter = VizCounter(tracer, "name")
            counter.a = 1
            counter.b = 2
        self.assertEventNumber(tracer.data, 2)

    def test_exception(self):
        with self.trace() as tracer:
            counter = VizCounter(tracer, "name")
            with self.assertRaises(Exception) as _:
                counter.a = ""
            with self.assertRaises(Exception) as _:
                counter.b = {}
            with self.assertRaises(Exception) as _:
                counter.c = []

    def test_inherit(self):
        tracer = VizTracer(verbose=0)
        tracer.start()
        a = Hello(tracer, "name")
        a.b = 1
        a.c = 2
        a.d = 3
        a.log()
        tracer.stop()
        tracer.parse()
        tracer.save()
        self.assertEventNumber(tracer.data, 2)

    def test_notracer(self):
        counter = VizCounter(None, "name")
        counter.a = 1
        counter.b = 2

        a = Hello(None, "name")
        a.b = 1
        a.c = 2
        a.d = 3
        a.log()
