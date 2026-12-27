"""Known-answer workload for the skill tests.

The `blocker` task calls time.sleep inside a coroutine, which stalls the
whole event loop. The `polite-*` tasks await asyncio.sleep and do not block.
"""

import asyncio
import time


async def blocker():
    time.sleep(0.05)


async def polite(i):
    await asyncio.sleep(0.01)


async def main():
    tasks = [asyncio.create_task(blocker(), name="blocker")]
    tasks += [asyncio.create_task(polite(i), name=f"polite-{i}") for i in range(3)]
    await asyncio.gather(*tasks)


if __name__ == "__main__":
    asyncio.run(main())
