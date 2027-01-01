"""The process of one tool call: a netdiag command that ends with the server.

The server holds the other end of stdin. It closes that end to cancel the call,
and the system closes it when the server ends, even by SIGKILL. The command then
gets Ctrl-C, and is killed with all it started if that does not end it.

Only for a process that leads its own group, as the server starts it.
"""

from __future__ import annotations

import os
import signal
import sys
import threading
import time

GRACE = 5.0  # seconds the command gets to end after Ctrl-C
_AGAIN = 1.0  # seconds between two Ctrl-C


def main() -> None:
    signal.signal(signal.SIGINT, signal.default_int_handler)  # it may be ignored
    server = os.dup(0)
    with open(os.devnull, "rb") as nothing:
        os.dup2(nothing.fileno(), 0)
    cancelled = threading.Event()
    threading.Thread(target=_watch, args=(server, cancelled), daemon=True).start()
    try:
        from .. import cli

        cli.main(sys.argv[1:], "netdiag")
    finally:
        if cancelled.is_set():  # leave no child behind that ignores Ctrl-C
            os.killpg(0, signal.SIGKILL)


def _watch(server: int, cancelled: threading.Event) -> None:
    while os.read(server, 1):
        pass
    cancelled.set()
    kill_at = time.monotonic() + GRACE
    while time.monotonic() < kill_at:
        # More than once: Python can lose one in the middle of an import.
        os.killpg(0, signal.SIGINT)
        time.sleep(min(_AGAIN, GRACE))
    os.killpg(0, signal.SIGKILL)


if __name__ == "__main__":
    main()
