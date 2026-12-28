"""Known answers: work runs once on the main thread and once on a worker."""

import threading


def work():
    return sum(range(10))


worker = threading.Thread(target=work, name="worker")
worker.start()
worker.join()
work()
