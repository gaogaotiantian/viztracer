"""Exercise select, socket receive, thread join, sleep and subprocess wait."""

import select
import socket
import subprocess
import sys
import threading
import time


def main():
    reader, writer = socket.socketpair()

    def send():
        time.sleep(0.02)
        writer.send(b"x")

    thread = threading.Thread(target=send, name="sender")
    thread.start()
    select.select([reader], [], [], 1)
    assert reader.recv(1) == b"x"
    thread.join()
    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(.02)"]).wait()
    reader.close()
    writer.close()


if __name__ == "__main__":
    main()
