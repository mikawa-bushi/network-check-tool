"""``netdiag`` command-line interface.

Conclusion-first diagnosis with a low barrier: ``netdiag check`` runs the whole
layered sweep for this PC (and any devices given) and prints the cause and next
steps. Commands live in ``cmd_*`` modules; the command group and shared helpers
in ``_app``; the command-line reader in ``_parser``.
"""

import os
import sys
import traceback
from typing import List, NoReturn, Optional

from ..core import ExitCode, InputError
from ..i18n import is_ja, tr
from . import (  # noqa: F401  (imported to register the subcommands)
    cmd_check,
    cmd_collect,
    cmd_learn,
    cmd_mcp,
    cmd_peer,
    cmd_scan,
    cmd_scenario,
    cmd_snapshot,
    cmd_soak,
)
from ._app import _setup_logging, cli, echo, harden_streams
from ._parser import Help, UsageError, detect_prog_name, run
from .cmd_check import check
from .cmd_scenario import scenario


def main(args: Optional[List[str]] = None, prog_name: Optional[str] = None) -> NoReturn:
    """Run the CLI and exit with an :class:`~netdiag.core.ExitCode`.

    Commands exit with their verdict themselves. Everything that ends a run
    without one is mapped here: bad input to 4, an unexpected exception to 5,
    Ctrl-C to 130.
    """
    harden_streams()  # before anything is printed, --help included
    if os.environ.get("_NETDIAG_COMPLETE"):
        # Shell completion came with click and went with it. A completion
        # hook left in a shell startup file gets nothing back, instead of a
        # check run whose report the shell would eval.
        sys.exit(ExitCode.OK)
    try:
        if sys.platform == "win32":
            raise InputError(
                tr(
                    "netdiag 0.6.0 以降は Windows では動きません。Windows では 0.5.0 "
                    'を使ってください: pip install "network-check-tool==0.5.0"',
                    "netdiag 0.6.0 and later do not run on Windows. On Windows, use "
                    '0.5.0: pip install "network-check-tool==0.5.0"',
                )
            )
        argv = sys.argv[1:] if args is None else list(args)
        try:
            prog = detect_prog_name() if prog_name is None else prog_name
            code = run(cli, argv, prog)
        except Help as h:  # --help or --version
            echo(h.text)
            code = ExitCode.OK
    except (KeyboardInterrupt, EOFError):
        echo(err=True)
        echo(tr("中断しました。", "Interrupted."), err=True)
        sys.exit(ExitCode.INTERRUPTED)
    except UsageError as e:
        _usage_error(e)
        sys.exit(ExitCode.USAGE)
    except InputError as e:
        echo(tr("エラー: ", "Error: ") + str(e), err=True)
        sys.exit(ExitCode.USAGE)
    except BrokenPipeError:
        # The reader went away (``netdiag check | head``). Exit quietly with 1,
        # and keep the final flush at interpreter exit from complaining.
        sys.stdout = _QuietFlush(sys.stdout)
        sys.stderr = _QuietFlush(sys.stderr)
        sys.exit(1)
    except Exception:
        echo(
            tr(
                "netdiag の内部エラーで処理を完了できませんでした。"
                "下の詳細を添えて報告してください。",
                "netdiag stopped because of an internal error. "
                "Please report it with the details below.",
            ),
            err=True,
        )
        traceback.print_exc()
        sys.exit(ExitCode.INTERNAL)
    sys.exit(code if isinstance(code, int) else ExitCode.OK)


class _QuietFlush:
    """A stream whose flush ignores a closed pipe."""

    def __init__(self, wrapped) -> None:
        self.wrapped = wrapped

    def flush(self) -> None:
        try:
            self.wrapped.flush()
        except BrokenPipeError:
            pass

    def __getattr__(self, name: str):
        return getattr(self.wrapped, name)


def _usage_error(e: UsageError) -> None:
    """The usage error, after a Japanese headline in Japanese mode."""
    if is_ja():
        command = e.context.path if e.context is not None else "netdiag"
        echo(
            f"指定に誤りがあります（詳細は下）。使い方は「{command} --help」で確認できます。",
            err=True,
        )
    echo(e.render(), err=True)


__all__ = [
    "cli",
    "main",
    "check",
    "scenario",
    "_setup_logging",
]
