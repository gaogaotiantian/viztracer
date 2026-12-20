# Licensed under the Apache License: http://www.apache.org/licenses/LICENSE-2.0
# For details: https://github.com/gaogaotiantian/viztracer/blob/master/NOTICE.txt

import logging

from viztracer.vizlogging import VizLoggingHandler

from .base_tmpl import BaseTmpl


class TestLogging(BaseTmpl):
    def test_handler(self):
        tracer = self.trace()
        handler = VizLoggingHandler()
        handler.setTracer(tracer)
        logging.getLogger().addHandler(handler)
        with tracer:
            logging.warning("lol")
        self.assertGreater(tracer.total_entries, 10)
        self.assertTrue(
            any([entry["ph"] == "i" for entry in tracer.data["traceEvents"]])
        )
        logging.getLogger().removeHandler(handler)

    def test_notracer(self):
        handler = VizLoggingHandler()
        logging.getLogger().addHandler(handler)
        with self.trace():
            logging.warning("lol")
        logging.getLogger().removeHandler(handler)
