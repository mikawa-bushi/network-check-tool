"""Subprocess and platform helpers shared by probes.

The guiding rule for the whole project: *never crash on a missing tool or a
denied permission*. A probe that cannot run degrades to a result with a human
reason, so a diagnosis on a locked-down host is still useful instead of a stack
trace: ``Status.UNKNOWN`` when the check was wanted but could not be measured,
``Status.SKIP`` when it does not apply here.
"""

from __future__ import annotations

import locale
import os
import platform
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional


@dataclass
class CommandResult:
    ok: bool
    code: int
    stdout: str
    stderr: str
    found: bool  # was the executable present at all?
    timed_out: bool = False

    @property
    def text(self) -> str:
        return self.stdout if self.stdout else self.stderr


def have(cmd: str) -> bool:
    """Is *cmd* available on PATH?"""
    return shutil.which(cmd) is not None


def decode_output(data: Optional[bytes]) -> str:
    """Decode command output without ever raising.

    Tries UTF-8 first, then the locale's encoding and Shift_JIS (an SSID or
    a device name typed on a Japanese PC), and finally replaces undecodable
    bytes.
    """
    if not data:
        return ""
    if isinstance(data, str):  # pragma: no cover - defensive
        return data
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    for enc in _fallback_encodings():
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def _fallback_encodings() -> List[str]:
    encs: List[str] = []
    preferred = locale.getpreferredencoding(False)
    if preferred:
        encs.append(preferred)
    encs.append("cp932")  # common on Japanese shop-floor PCs
    return encs


def _command_env() -> Dict[str, str]:
    """Environment for child processes.

    Force the C locale so tools print stable English output that the parsers
    understand.
    """
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    return env


@dataclass
class RawResult:
    """Undecoded outcome of one command; ``returncode`` is None if it never finished."""

    returncode: Optional[int]
    stdout: bytes = b""
    stderr: bytes = b""
    seconds: float = 0.0
    found: bool = True
    timed_out: bool = False


def run_bytes(args: List[str], timeout: float = 10.0) -> RawResult:
    """Run *args* without a shell or decoding, capturing output; never raises."""
    start = time.perf_counter()
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            timeout=timeout,
            check=False,
            env=_command_env(),
        )
        return RawResult(
            proc.returncode, proc.stdout, proc.stderr, time.perf_counter() - start
        )
    except FileNotFoundError as e:
        return RawResult(None, b"", str(e).encode(), found=False)
    except subprocess.TimeoutExpired as e:
        return RawResult(
            None, e.stdout or b"", e.stderr or b"", timeout, timed_out=True
        )
    except OSError as e:  # permission, etc.
        return RawResult(None, b"", str(e).encode(), time.perf_counter() - start)


def run(args: List[str], timeout: float = 10.0) -> CommandResult:
    """Run *args* without a shell, capturing decoded output and never raising."""
    if not args or shutil.which(args[0]) is None:
        return CommandResult(
            ok=False,
            code=127,
            stdout="",
            stderr=f"{args[0] if args else '?'}: not found",
            found=False,
        )
    r = run_bytes(args, timeout)
    if r.timed_out:
        return CommandResult(
            ok=False,
            code=124,
            stdout=decode_output(r.stdout),
            stderr="timed out",
            found=True,
            timed_out=True,
        )
    if r.returncode is None:
        return CommandResult(
            ok=False, code=126, stdout="", stderr=decode_output(r.stderr), found=True
        )
    return CommandResult(
        ok=r.returncode == 0,
        code=r.returncode,
        stdout=decode_output(r.stdout),
        stderr=decode_output(r.stderr),
        found=True,
    )


def is_linux() -> bool:
    return platform.system() == "Linux"


def is_macos() -> bool:
    return platform.system() == "Darwin"


def os_name() -> str:
    """``linux`` / ``macos`` / ``other``."""
    if is_linux():
        return "linux"
    if is_macos():
        return "macos"
    return "other"


def is_root() -> bool:
    return os.geteuid() == 0


def getaddrinfo_within(
    timeout: float, *args: Any, **kwargs: Any
) -> Optional[List[Any]]:
    """``socket.getaddrinfo(*args, **kwargs)``, or ``None`` if it fails or overruns.

    Bounds the lookup with a worker thread and ``join(timeout)`` instead of
    ``socket.setdefaulttimeout``, which mutates a process-global that would race
    other probes under ``--jobs``. A lookup that overruns the budget is
    abandoned, and its daemon thread exits on its own.
    """
    found: List[List[Any]] = []

    def lookup() -> None:
        try:
            found.append(socket.getaddrinfo(*args, **kwargs))
        except (OSError, UnicodeError):
            pass

    worker = threading.Thread(target=lookup, daemon=True)
    worker.start()
    worker.join(timeout)
    return found[0] if found else None
