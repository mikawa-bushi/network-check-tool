"""The MCP server: JSON-RPC messages on stdin and stdout, one per line.

Each tool call runs as a netdiag process of its own, so a call checks its input,
measures, reports and stops the way the command does in a terminal.

Three threads share the work, and each has one thing to wait for. The main
thread reads requests, so a ping or a cancellation is answered during a run. The
worker runs the calls, one at a time, so that netdiag's limit of 200 pings a
second holds however many calls an agent makes at once. The writer is the only
one to touch stdout, so messages never mix and a client that stops reading
blocks nothing else.

Two generations of the protocol are served. Since 2026-07-28 every request
carries the protocol version in ``_meta`` and there is no handshake. Before, a
client starts with ``initialize``.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, List, Optional, Union

from .. import __version__
from ..core import ExitCode, InputError, all_probes
from ..i18n import get_language
from .tools import command_line, tools

MODERN = ("2026-07-28",)
LEGACY = ("2025-11-25", "2025-06-18")  # the first is offered to other clients

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
UNSUPPORTED_PROTOCOL_VERSION = -32022

_META = "io.modelcontextprotocol/"
_SERVER = {"name": "netdiag", "title": "netdiag", "version": __version__}
_INSTRUCTIONS = (
    "netdiag measures the network from the PC this server runs on, and says what is "
    "broken, why, and what to check next. Start with check_network. Calls that "
    "measure run one at a time, in the order they arrive. A problem found on the "
    "network is a normal result. Only a call that could not run is an error."
)
_ABOUT = {"capabilities": {"tools": {}}, "instructions": _INSTRUCTIONS}
_CACHEABLE = {"ttlMs": 3_600_000, "cacheScope": "private"}

GRACE = 5.0  # seconds a run gets to end after Ctrl-C
TICK = 4.0  # seconds between signs of life of a call
_LOOK = 1.0  # seconds between looks at the clock during a run

Message = Dict[str, Any]
Id = Union[str, int]


def serve() -> None:
    """Serve until the client closes stdin or stdout, or a signal arrives.

    Takes over the signal handling of the process, which is expected to end
    afterwards. Raises KeyboardInterrupt after Ctrl-C.
    """
    if sys.stdin is None or sys.stdout is None:
        return
    stdin, stdout = sys.stdin.fileno(), sys.stdout.fileno()
    with contextlib.redirect_stdout(sys.stderr):
        _Server(stdin, stdout).run()


class RpcError(Exception):
    """A request the server answers with a JSON-RPC error."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.error = {"code": code, "message": message}
        if data is not None:
            self.error["data"] = data


def _is_id(value: Any) -> bool:
    return isinstance(value, (str, int)) and not isinstance(value, bool)


def _reject_constant(name: str) -> None:
    raise ValueError(f"{name} is not JSON")


def _parse(line: bytes) -> Any:
    try:
        return json.loads(line.decode("utf-8"), parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise RpcError(PARSE_ERROR, "The line is not JSON in UTF-8.") from None


def _tool_result(text: str, is_error: bool) -> Message:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _complete(result: Message) -> Message:
    return {
        "resultType": "complete",
        "_meta": {_META + "serverInfo": _SERVER},
        **result,
    }


# ------------------------------------------------------------------ the writer


class _Writer:
    """Sends messages in the order they are given. Giving one never blocks."""

    def __init__(self, fd: int, on_closed: Callable[[], None]) -> None:
        self._fd = fd
        self._on_closed = on_closed
        self._lines: queue.SimpleQueue[Optional[bytes]] = queue.SimpleQueue()
        self._thread = threading.Thread(target=self._write, daemon=True)
        self._thread.start()

    def send(self, message: Message) -> None:
        text = json.dumps({"jsonrpc": "2.0", **message})
        self._lines.put(text.encode("ascii") + b"\n")

    def finish(self) -> None:
        """Wait for the last messages, but not for a client that stopped reading."""
        self._lines.put(None)
        self._thread.join(1.0)

    def reader_is_gone(self) -> bool:
        poll = select.poll()
        poll.register(self._fd, select.POLLOUT)
        return any(
            event & (select.POLLERR | select.POLLHUP) for _, event in poll.poll(0)
        )

    def _write(self) -> None:
        while (line := self._lines.get()) is not None:
            rest = memoryview(line)
            try:
                while rest:
                    rest = rest[os.write(self._fd, rest) :]
            except OSError:
                self._on_closed()
                return


# ------------------------------------------------------------------ the worker


@dataclass(eq=False)
class _Call:
    """A tool call from its request to its response.

    It waits until it has a *process*. *cancelled* is final: from then on the
    client hears nothing more about it, and it is not started if it waited.
    """

    id: Id
    argv: List[str]
    token: Optional[Id]
    asked: float = field(default_factory=time.monotonic)
    told: float = 0.0  # the last progress sent, in seconds since *asked*
    process: Optional[subprocess.Popen] = None
    cancelled: bool = False
    kill_at: float = float("inf")


class _Worker:
    """Runs the calls one after another."""

    def __init__(self, writer: _Writer, on_closed: Callable[[], None]) -> None:
        self._writer = writer
        self._on_closed = on_closed
        # Guards everything below, and the order of a cancellation and a message.
        self._changed = threading.Condition()
        self._waiting: Deque[_Call] = deque()
        self._current: Optional[_Call] = None
        self._closing = False
        self._thread = threading.Thread(target=self._work, daemon=True)
        self._thread.start()

    def add(self, call: _Call) -> None:
        with self._changed:
            self._waiting.append(call)
            self._changed.notify()

    def cancel(self, id: Id) -> None:
        with self._changed:
            for call in self._calls():
                if call.id == id:
                    self._stop(call)

    def close(self) -> None:
        """Cancel every call. The worker ends with the one that runs."""
        with self._changed:
            self._closing = True
            for call in self._calls():
                self._stop(call)
            self._changed.notify()

    def kill(self) -> None:
        """Give the run that is ending no more time."""
        with self._changed:
            if self._current is not None:
                self._signal(self._current, signal.SIGKILL)

    def ended(self, timeout: float) -> bool:
        self._thread.join(timeout)
        return not self._thread.is_alive()

    def _calls(self) -> List[_Call]:
        running = [] if self._current is None else [self._current]
        return running + list(self._waiting)

    def _stop(self, call: _Call) -> None:
        if call.cancelled:
            return
        call.cancelled = True
        call.kill_at = time.monotonic() + GRACE
        self._signal(call, signal.SIGINT)

    @staticmethod
    def _signal(call: _Call, signum: int) -> None:
        """Signal the whole process group, as Ctrl-C in a terminal does."""
        if call.process is None:
            return
        try:
            os.killpg(call.process.pid, signum)
        except (ProcessLookupError, PermissionError):  # macOS: only zombies left
            pass

    def _work(self) -> None:
        while True:
            with self._changed:
                self._changed.wait_for(lambda: self._waiting or self._closing)
                if self._closing:
                    return
                call = self._current = self._waiting.popleft()
            try:
                result = self._run(call)
            except Exception as e:  # one call must not end the others
                result = _tool_result(f"netdiag could not be started: {e}", True)
            with self._changed:
                self._current = None
                if not call.cancelled:
                    self._writer.send({"id": call.id, "result": _complete(result)})

    def _run(self, call: _Call) -> Message:
        with tempfile.TemporaryFile() as report:
            with self._changed:
                if call.cancelled:
                    return {}
                call.process = subprocess.Popen(
                    # -P keeps the agent's working directory off sys.path.
                    [sys.executable, "-P", "-m", "netdiag", *call.argv],
                    stdin=subprocess.DEVNULL,
                    stdout=report,
                    stderr=subprocess.PIPE,
                    env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                    start_new_session=True,
                )
            with call.process:
                errors = self._follow(call, call.process)
            if call.cancelled:
                self._signal(call, signal.SIGKILL)  # what ignored the Ctrl-C
            report.seek(0)
            text = report.read().decode("utf-8", "replace")
        code = call.process.returncode
        if ExitCode.OK <= code <= ExitCode.INCOMPLETE and text.strip():
            return _tool_result(text, False)
        return _tool_result(
            errors.strip() or f"netdiag ended with exit code {code} and no message.",
            True,
        )

    def _follow(self, call: _Call, process: subprocess.Popen) -> str:
        """Pass on what *process* says on stderr until it ends. Returns all of it."""
        assert process.stderr is not None
        pipe: Optional[int] = process.stderr.fileno()
        said, line = [], b""
        while True:
            if pipe is None:
                try:
                    process.wait(_LOOK)
                    break
                except subprocess.TimeoutExpired:
                    pass
            elif select.select([pipe], [], [], _LOOK)[0]:
                data = os.read(pipe, 65536)
                *lines, line = (line + data).split(b"\n")
                if not data:
                    pipe, lines = None, [line]
                for raw in lines:
                    text = raw.decode("utf-8", "replace")
                    said.append(text)
                    if text.strip():
                        self._progress(call, text)
            elif process.poll() is not None:
                break  # a process it left behind still holds the pipe
            self._look_around(call)
        return "\n".join(said)

    def _look_around(self, running: _Call) -> None:
        now = time.monotonic()
        if running.cancelled:
            # Ctrl-C again: Python drops one that comes at a bad moment of its start.
            over = now >= running.kill_at
            self._signal(running, signal.SIGKILL if over else signal.SIGINT)
        with self._changed:
            calls = self._calls()
        for call in calls:
            if now - call.asked - call.told >= TICK:
                self._progress(call)
        if self._writer.reader_is_gone():
            self._on_closed()

    def _progress(self, call: _Call, message: Optional[str] = None) -> None:
        with self._changed:
            if call.token is None or call.cancelled:
                return
            # The protocol wants every value above the one before.
            elapsed = time.monotonic() - call.asked
            call.told = round(max(elapsed, call.told + 0.001), 3)
            params: Message = {"progressToken": call.token, "progress": call.told}
            if message is not None:
                params["message"] = message
            self._writer.send({"method": "notifications/progress", "params": params})


# ------------------------------------------------------------- the main thread


class _Server:
    def __init__(self, stdin: int, stdout: int) -> None:
        self._stdin = stdin
        of_this_pc = [n for n, c in all_probes().items() if c.scope == "host"]
        self._tools = tools(of_this_pc)
        self._language = get_language()
        self._signals: List[int] = []
        # Written to by the signal machinery and the threads: time to end.
        self._end, self._end_writer = os.pipe()
        os.set_blocking(self._end_writer, False)
        self._writer = _Writer(stdout, self._ask_to_end)
        self._worker = _Worker(self._writer, self._ask_to_end)

    def _ask_to_end(self) -> None:
        with contextlib.suppress(BlockingIOError):  # asked often enough
            os.write(self._end_writer, b"\0")

    def run(self) -> None:
        signal.set_wakeup_fd(self._end_writer, warn_on_full_buffer=False)
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            # Under nohup a closed terminal is not a reason to end.
            if signum != signal.SIGHUP or signal.getsignal(signum) != signal.SIG_IGN:
                signal.signal(signum, lambda got, frame: self._signals.append(got))
        try:
            self._read()
        finally:
            self._wind_down()
        if signal.SIGINT in self._signals:
            raise KeyboardInterrupt

    def _wind_down(self) -> None:
        heard = len(self._signals)
        self._worker.close()
        while not self._worker.ended(0.1):
            # A client that signals now is about to kill this process, and then
            # nobody would stop the run.
            if len(self._signals) > heard:
                self._worker.kill()
        self._writer.finish()

    def _read(self) -> None:
        line = b""
        while True:
            ready, _, _ = select.select([self._stdin, self._end], [], [])
            if self._end in ready:
                return
            try:
                data = os.read(self._stdin, 65536)
            except OSError:  # the terminal is gone
                return
            *lines, line = (line + data).split(b"\n")
            if not data:
                lines = [line]
            for one in lines:
                if one.strip():
                    self._receive(one)
            if not data:
                return

    def _receive(self, line: bytes) -> None:
        id: Optional[Id] = None
        try:
            message = _parse(line)
            if not isinstance(message, dict):
                raise RpcError(INVALID_REQUEST, "A message is one JSON object.")
            method = message.get("method")
            if "id" not in message and isinstance(method, str):
                self._notified(method, message.get("params"))
                return
            if method is None and ("result" in message or "error" in message):
                return  # an answer, but this server asks nothing
            if not _is_id(message.get("id")):
                raise RpcError(INVALID_REQUEST, "'id' must be a string or an integer.")
            id = message["id"]
            if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
                raise RpcError(INVALID_REQUEST, "This is not a JSON-RPC 2.0 request.")
            result = self._answer(id, method, message.get("params", {}))
        except RpcError as e:
            self._writer.send({"id": id, "error": e.error})
            return
        if result is not None:
            self._writer.send({"id": id, "result": result})

    def _notified(self, method: str, params: Any) -> None:
        if method == "notifications/cancelled" and isinstance(params, dict):
            if _is_id(params.get("requestId")):
                self._worker.cancel(params["requestId"])

    def _answer(self, id: Id, method: str, params: Any) -> Optional[Message]:
        """The result of a request, or None if the worker will send it."""
        if not isinstance(params, dict):
            raise RpcError(INVALID_PARAMS, "'params' must be an object.")
        meta = params.get("_meta")
        if not isinstance(meta, dict):
            meta = {}
        modern = _META + "protocolVersion" in meta
        if modern:
            _check_envelope(meta)
        if method == "server/discover":
            if not modern:
                raise RpcError(
                    INVALID_PARAMS, f"'_meta' must hold '{_META}protocolVersion'."
                )
            return _complete(
                {"supportedVersions": list(MODERN), **_ABOUT, **_CACHEABLE}
            )
        if method == "initialize":
            asked = params.get("protocolVersion")
            return _complete(
                {
                    "protocolVersion": asked if asked in LEGACY else LEGACY[0],
                    "serverInfo": _SERVER,
                    **_ABOUT,
                }
            )
        if method == "ping":
            # Older clients accept nothing but an empty result.
            return _complete({}) if modern else {}
        if method == "tools/list":
            listed = [tool.listing() for tool in self._tools.values()]
            return _complete({"tools": listed, **_CACHEABLE})
        if method == "tools/call":
            return self._call(id, params, meta.get("progressToken"))
        raise RpcError(METHOD_NOT_FOUND, f"There is no method {method!r}.")

    def _call(self, id: Id, params: Message, token: Any) -> Optional[Message]:
        name, arguments = params.get("name"), params.get("arguments", {})
        tool = self._tools.get(name) if isinstance(name, str) else None
        if tool is None:
            raise RpcError(
                INVALID_PARAMS,
                f"'name' must be one of these tools: {', '.join(self._tools)}.",
            )
        if not isinstance(arguments, dict):
            raise RpcError(INVALID_PARAMS, "'arguments' must be an object.")
        try:
            argv = command_line(tool, arguments)
        except InputError as e:
            return _complete(_tool_result(str(e), True))
        self._worker.add(
            _Call(
                id,
                ["--lang", self._language, *argv],
                token if _is_id(token) else None,
            )
        )
        return None


def _check_envelope(meta: Message) -> None:
    version = meta[_META + "protocolVersion"]
    if not isinstance(version, str):
        raise RpcError(INVALID_PARAMS, f"'{_META}protocolVersion' must be a string.")
    if not isinstance(meta.get(_META + "clientCapabilities"), dict):
        raise RpcError(
            INVALID_PARAMS, f"'_meta' must hold '{_META}clientCapabilities'."
        )
    if version not in MODERN:
        raise RpcError(
            UNSUPPORTED_PROTOCOL_VERSION,
            "Unsupported protocol version.",
            {"supported": list(MODERN), "requested": version},
        )
