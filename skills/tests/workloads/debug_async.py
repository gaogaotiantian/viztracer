"""A blocking synchronous sleep delays a second coroutine on one event loop."""

import asyncio
import time

from viztracer import get_tracer


async def blocker():
    get_tracer().log_instant("block start")
    time.sleep(0.04)
    get_tracer().log_instant("block end")


async def observer():
    get_tracer().log_instant("observer start")
    await asyncio.sleep(0.001)
    get_tracer().log_instant("observer resumed")


async def main():
    task = asyncio.create_task(observer(), name="observer")
    await asyncio.sleep(0)
    await asyncio.create_task(blocker(), name="blocker")
    await task


if __name__ == "__main__":
    asyncio.run(main())
