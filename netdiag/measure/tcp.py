"""TCP port reachability with an honest three-way verdict.

``open`` (a listener accepted), ``closed`` (the host answered with a reset —
it is alive but nothing listens on that port) and ``filtered`` (no answer at
all — a firewall dropped it or the host is gone) mean very different things to
whoever has to fix it, so they are kept apart. Each check opens and immediately
closes the connection a few times; that is gentle enough for PLC/robot
controllers, which often allow only a handful of concurrent TCP sessions.
"""

from __future__ import annotations

import errno
import os
import select
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from ..core.util import getaddrinfo_within
from .stats import summarize

DEFAULT_ATTEMPTS = 2
DEFAULT_TIMEOUT = 1.5
LOOKUP_TIMEOUT = 2.0  # seconds a host name lookup may take (LLMNR fallback is slow)

_AddrInfo = Tuple[Any, ...]  # one socket.getaddrinfo() entry

_UNREACHABLE = {errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EHOSTDOWN}

StopFn = Callable[[], bool]  # True once the answer is not wanted any more


def _never() -> bool:
    return False


@dataclass
class PortCheck:
    host: str
    port: int
    attempts: int = 0
    state: str = "error"  # open | closed | filtered | unreachable | error
    times_ms: List[float] = field(default_factory=list)  # successful connects
    reasons: Dict[str, int] = field(default_factory=dict)

    @property
    def is_open(self) -> bool:
        return self.state == "open"

    @property
    def answered(self) -> bool:
        """The host accepted or refused the connection, so it is there."""
        return self.state in ("open", "closed")

    @property
    def flaky(self) -> bool:
        """Open, but at least one attempt failed (intermittent)."""
        return self.is_open and len(self.times_ms) < self.attempts

    def to_dict(self) -> dict:
        s = summarize(self.times_ms)
        return {
            "host": self.host,
            "port": self.port,
            "state": self.state,
            "attempts": self.attempts,
            "succeeded": len(self.times_ms),
            "connect_ms": s.to_dict() if s else None,
            "reasons": dict(self.reasons),
        }


def _classify(exc: BaseException) -> str:
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "timeout"
    if isinstance(exc, ConnectionRefusedError):
        return "refused"
    if isinstance(exc, socket.gaierror):
        return "name resolution failed"
    if isinstance(exc, OSError):
        if exc.errno in _UNREACHABLE:
            return "unreachable"
        return exc.strerror or str(exc)
    return str(exc)


def _resolve(host: str, port: int, timeout: float) -> List[_AddrInfo]:
    """Addresses to connect to, looked up once and outside the timed connect.

    A name lookup runs in a worker bounded by ``max(timeout, LOOKUP_TIMEOUT)``,
    so a dead resolver cannot stall the check for its own full timeout.
    """
    if not 1 <= port <= 65535:
        raise ValueError(f"port {port} out of range (1-65535)")
    try:
        return socket.getaddrinfo(
            host, port, type=socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST
        )
    except socket.gaierror:
        pass  # a name, not an address literal
    infos = getaddrinfo_within(
        max(timeout, LOOKUP_TIMEOUT), host, port, type=socket.SOCK_STREAM
    )
    if infos is None:
        raise socket.gaierror(f"cannot resolve {host}")
    return infos


def _wait_connected(
    s: socket.socket, sockaddr: Any, timeout: float, stop: StopFn
) -> None:
    """``s.connect(sockaddr)`` that also gives up once ``stop()`` is true."""
    s.setblocking(False)
    err = s.connect_ex(sockaddr)
    if err == errno.EINPROGRESS:
        done = select.poll()
        done.register(s, select.POLLOUT)
        deadline = time.monotonic() + timeout
        while not done.poll(100):  # milliseconds
            if time.monotonic() >= deadline or stop():
                raise TimeoutError
        err = s.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
    if err:
        raise OSError(err, os.strerror(err))


def _connect(
    infos: List[_AddrInfo], timeout: float, stop: StopFn = _never
) -> Tuple[bool, float, str]:
    elapsed, reason = 0.0, "no address"
    for family, kind, proto, _name, sockaddr in infos:
        start = time.perf_counter()
        try:
            with socket.socket(family, kind, proto) as s:
                _wait_connected(s, sockaddr, timeout, stop)
            return True, (time.perf_counter() - start) * 1000.0, "connected"
        except OSError as e:
            elapsed, reason = (time.perf_counter() - start) * 1000.0, _classify(e)
    return False, elapsed, reason


def tcp_connect_once(
    host: str, port: int, timeout: float = DEFAULT_TIMEOUT
) -> Tuple[bool, float, str]:
    """One connect attempt: ``(connected, elapsed_ms, reason)``.

    ``elapsed_ms`` times the connect alone, not the name lookup before it.
    """
    try:
        infos = _resolve(host, port, timeout)
    except (OSError, ValueError) as e:
        return False, 0.0, _classify(e)
    return _connect(infos, timeout)


def tcp_check(
    host: str,
    port: int,
    attempts: int = DEFAULT_ATTEMPTS,
    timeout: float = DEFAULT_TIMEOUT,
    pause: float = 0.1,
    stop: StopFn = _never,
) -> PortCheck:
    res = PortCheck(host=host, port=port)
    try:
        infos = _resolve(host, port, timeout)
    except (OSError, ValueError) as e:
        res.attempts = 1
        res.reasons[_classify(e)] = 1
        res.state = _verdict(res)
        return res
    failures = 0
    for i in range(max(1, attempts)):
        ok, ms, reason = _connect(infos, timeout, stop)
        res.attempts += 1
        if ok:
            res.times_ms.append(ms)
        else:
            failures += 1
            res.reasons[reason] = res.reasons.get(reason, 0) + 1
            # A refusal or a missing name is definitive; a timeout earns one
            # retry (a single dropped SYN must not read as "filtered"), and a
            # port that keeps failing is not hammered further.
            if reason != "timeout" or failures >= 2:
                if not res.times_ms:
                    break
        if stop():
            break
        if i + 1 < attempts and pause > 0:
            time.sleep(pause)
    res.state = _verdict(res)
    return res


def _verdict(res: PortCheck) -> str:
    if res.times_ms:
        return "open"
    if res.reasons.get("refused"):
        return "closed"
    if res.reasons.get("unreachable"):
        return "unreachable"
    if res.reasons and set(res.reasons) == {"timeout"}:
        return "filtered"
    return "error"


def tcp_check_many(
    items: Iterable[Tuple[str, int]],
    attempts: int = DEFAULT_ATTEMPTS,
    timeout: float = DEFAULT_TIMEOUT,
    max_workers: int = 8,
    stop: StopFn = _never,
) -> Dict[Tuple[str, int], PortCheck]:
    """Check several (host, port) pairs concurrently (bounded).

    It ends early once ``stop()`` is true; what it returns then is incomplete.
    """
    pairs = list(dict.fromkeys(items))
    if not pairs:
        return {}
    with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(pairs)))) as pool:
        results = pool.map(
            lambda hp: tcp_check(*hp, attempts=attempts, timeout=timeout, stop=stop),
            pairs,
        )
        return dict(zip(pairs, results))
