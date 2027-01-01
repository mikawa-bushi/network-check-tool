"""The ``netdiag`` command group and helpers shared by every subcommand."""

from __future__ import annotations

import codecs
import logging
import os
import re
import sys
import unicodedata
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

from .. import __version__
from ..core import InputError
from ..i18n import Text, set_language, tr
from ._parser import (
    BadParameter,
    Choice,
    Context,
    File,
    ParamType,
    group,
    option,
    version_option,
)

logger = logging.getLogger("netdiag.cli")


def _lang_from(args: Sequence[str]) -> None:
    """Apply a ``--lang`` anywhere on the command line before it is read, so
    that ``--help`` and a usage error on it are already in that language."""
    for i, arg in enumerate(args):
        if arg.startswith("--lang="):
            lang = arg.partition("=")[2]
        elif arg == "--lang" and i + 1 < len(args):
            lang = args[i + 1]
        else:
            continue
        if lang:
            set_language(lang)
        return


_ANSI = re.compile(r"\033\[[;?0-9]*[a-zA-Z]")


def echo(message: object = "", err: bool = False, nl: bool = True) -> None:
    """Print *message* to stdout, or stderr with *err*, and flush.

    Colour codes are dropped when the stream is not a terminal. A stream that
    Python set up as ASCII (``LANG=C`` without UTF-8) gets UTF-8, so Japanese
    text is not lost. A message for a terminal that was closed is dropped: it
    must not end a measurement.
    """
    stream = sys.stderr if err else sys.stdout
    if stream is None:
        return
    try:
        _print(message, stream, nl)
    except BrokenPipeError:
        raise
    except OSError:
        if not err:
            raise
        mute_stderr()


def mute_stderr() -> None:
    """Send messages nowhere from now on: the terminal is closed."""
    sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _print(message: object, stream, nl: bool) -> None:
    text = str(message)
    if not ansi_ok(stream):
        text = _ANSI.sub("", text)
    if nl:
        text += "\n"
    binary = getattr(stream, "buffer", None) if _is_ascii(stream) else None
    if binary is not None:
        stream.flush()
        binary.write(text.encode("utf-8", "replace"))
        binary.flush()
        return
    stream.write(text)
    stream.flush()


def _is_ascii(stream) -> bool:
    try:
        return (
            codecs.lookup(getattr(stream, "encoding", None) or "ascii").name == "ascii"
        )
    except LookupError:
        return False


def _setup_logging(verbose: bool = False, log_file: Optional[str] = None) -> None:
    """Configure the ``netdiag`` logger for CLI use (library code never does this).

    Quiet by default: with neither ``verbose`` nor ``log_file`` set, no handler is
    attached and the package's NullHandler keeps things silent. Either one turns
    on the debug log: ``verbose`` to stderr, ``log_file`` to that file instead.
    """
    if not verbose and not log_file:
        return
    lg = logging.getLogger("netdiag")
    # Idempotent: if a real (non-Null) handler is already attached, don't stack
    # another one (avoids duplicate lines / leaked file handles on repeat calls).
    if any(not isinstance(h, logging.NullHandler) for h in lg.handlers):
        return
    handler: logging.Handler
    if log_file:
        try:
            handler = logging.FileHandler(log_file, encoding="utf-8")
        except OSError as e:
            raise InputError(
                tr(
                    f"ログファイルを開けません: {log_file}（{e.strerror or e}）",
                    f"cannot open the log file {log_file} ({e.strerror or e})",
                )
            ) from e
    else:
        handler = logging.StreamHandler()
    lg.setLevel(logging.DEBUG)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    lg.addHandler(handler)


DEFAULT_CONFIG = {
    "external_ip": "1.1.1.1",
    "dns_name": "example.com",
}


class HttpUrl(ParamType):
    """An http:// or https:// URL. A bare ``host[:port][/path]`` means http://."""

    name = "URL"

    def convert(self, value: str) -> str:
        url = value if "://" in value else "http://" + value
        try:
            parsed = urlparse(url)
            usable = (
                parsed.scheme.lower() in ("http", "https")
                and bool(parsed.hostname)
                and parsed.port != 0  # .port raises ValueError when out of range
            )
        except ValueError:
            usable = False
        if not usable:
            raise BadParameter(
                tr(
                    f"http:// か https:// で始まる URL を指定してください: {value}",
                    f"give an http:// or https:// URL: {value}",
                )
            )
        return url


def _build_config(external_ip, dns_name, tcp, http_url, count, internet=False) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    # Naming an external target or DNS name means "I expect internet access".
    cfg["internet"] = bool(internet or external_ip or dns_name)
    if external_ip:
        cfg["external_ip"] = external_ip
    if dns_name:
        cfg["dns_name"] = dns_name
    if tcp:
        cfg["tcp_targets"] = list(tcp)
    if http_url:
        cfg["http_url"] = http_url
        if urlparse(http_url).scheme.lower() == "https":
            cfg["tls_target"] = http_url
    if count:
        cfg["count"] = count
    return cfg


def _split_csv(value: Optional[str]) -> Optional[List[str]]:
    """Parse a comma-separated CLI option into a stripped list, or None if unset."""
    return [s.strip() for s in value.split(",") if s.strip()] if value else None


def _report_bytes(text: str, fmt: str) -> bytes:
    """A report as it goes into a file or a pipe: always UTF-8.

    CSV gets a BOM so Excel reads Japanese, and keeps its own CRLF rows.
    """
    if fmt == "csv":
        return text.encode("utf-8-sig")
    return text.encode("utf-8")


def _print_report(text: str, fmt: str) -> None:
    """Text goes to the console as text. html/json/csv go out as the same bytes
    a file gets, whatever the locale's encoding."""
    if fmt == "text":
        echo(text)
        return
    data = _report_bytes(text, fmt)
    if not data.endswith(b"\n"):
        data += b"\n"
    sys.stdout.flush()
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()


def output_path(output: Optional[str], inputs: Iterable[str] = ()) -> Optional[str]:
    """Check ``-o`` before anything is measured. ``None`` and ``-`` mean stdout.

    Raises InputError for a folder that does not exist, and for a path that is
    one of *inputs*: a device list or scenario must never be overwritten by
    its report.
    """
    if output is None or output == "-":
        return None
    path = Path(output)
    if path.exists() and any(os.path.samefile(path, src) for src in inputs):
        raise InputError(
            tr(
                f"保存先 {output} は読み込むファイル（台帳・シナリオ）そのものです。"
                "上書きしないよう、レポートには別のファイル名を指定してください。",
                f"{output} is a file being read (a device list or scenario). "
                "Give the report another file name so it is not overwritten.",
            )
        )
    if not path.parent.is_dir():
        raise InputError(
            tr(
                f"保存先のフォルダーがありません: {path.parent}。"
                "先にフォルダーを作るか、別の場所を指定してください。",
                f"the folder to save into does not exist: {path.parent}. "
                "Create it first or choose another place.",
            )
        )
    return output


# The --log-file of the run in progress, for log_file_apart_from.
_log_file: Optional[str] = None


def log_file_apart_from(inputs: Iterable[str]) -> None:
    """Refuse a ``--log-file`` that is one of *inputs*, before anything is
    logged: a crashed check would append its traceback to the device list."""
    log_file = _log_file
    if not log_file or not Path(log_file).exists():
        return
    if any(os.path.samefile(log_file, src) for src in inputs):
        raise InputError(
            tr(
                f"ログファイル {log_file} は読み込むファイルそのものです。"
                "ログには別のファイル名を指定してください。",
                f"the log file {log_file} is a file being read. Give the log "
                "another file name.",
            )
        )


def write_output(text: str, output: Optional[str], fmt: str) -> None:
    """Print *text*, or save it to *output* (``-`` is stdout).

    A report that cannot be saved (the file is open in Excel, the disk is
    full) still reaches the user on stdout, and InputError says why (exit 4).
    """
    if output is None or output == "-":
        _print_report(text, fmt)
        return
    try:
        save_report(text, output, fmt)
    except OSError as e:
        _print_report(text, fmt)
        reason = e.strerror or str(e)
        raise InputError(
            tr(
                f"レポートを {output} に保存できませんでした（{reason}）。"
                "代わりに標準出力へ出しました。",
                f"could not save the report to {output} ({reason}). "
                "It went to standard output instead.",
            )
        ) from e


def save_report(text: str, output: str, fmt: str) -> None:
    """Save *text* to the file *output* as write_output would; raise OSError on failure."""
    Path(output).write_bytes(_report_bytes(text, fmt))
    echo(
        tr(f"レポートを保存しました: {output}", f"report written to {output}"),
        err=True,
    )


def format_from_path(output: Optional[str], fmt: Optional[str]) -> str:
    """``-o report.html`` implies ``--format html`` unless one was given."""
    if fmt:
        return fmt
    if output:
        suffix = Path(output).suffix.lower().lstrip(".")
        if suffix in ("html", "htm"):
            return "html"
        if suffix in ("json", "csv"):
            return suffix
    return "text"


def ansi_ok(stream) -> bool:
    """True when *stream* is a terminal that renders ANSI escape codes."""
    try:
        return stream.isatty() and os.environ.get("TERM") != "dumb"
    except (AttributeError, ValueError):
        return False


def color_wanted(no_color: bool, err: bool = False) -> bool:
    """Colour for stdout (or stderr with *err*) unless --no-color."""
    return not no_color and ansi_ok(sys.stderr if err else sys.stdout)


def write_check_report(
    rep,
    fmt: str,
    output: Optional[str],
    *,
    show_all: bool,
    reasoning: bool,
    no_color: bool,
    header: str = "",
) -> None:
    """Render a CheckReport in *fmt* and write it; *header* leads the text form."""
    from .. import report as report_mod

    if fmt == "json":
        text = report_mod.render_check_json(rep)
    elif fmt == "html":
        text = report_mod.render_check_html(rep)
    elif fmt == "csv":
        text = report_mod.render_check_csv(rep)
    else:
        text = header + report_mod.render_check_text(
            rep,
            color=False if output else color_wanted(no_color),
            verbose=reasoning,
            show_all=show_all,
            unicode=True if output else None,
        )
    write_output(text, output, fmt)


# Typographic characters netdiag prints, with stand-ins for encodings that
# lack them (LANG=ja_JP.eucJP has no "—", "≤" or "✔", LANG=C has no
# non-ASCII at all). The first candidate the encoding can
# represent wins; anything else becomes "?". Never raise on output.
_SUBSTITUTES = {
    "—": ("―", "-"),
    "–": ("-",),
    "·": ("・", "."),
    "≤": ("≦", "<="),
    "≥": ("≧", ">="),
    "⇄": ("<->",),
    "→": ("->",),
    "✔": ("○", "OK"),
    "✘": ("×", "NG"),
    "⚠": ("!",),
    "━": ("─", "="),
    "■": ("#",),
    "…": ("...",),
    "〜": ("～", "~"),
    "・": (".",),
    "（": ("(",),
    "）": (")",),
    "\ufeff": ("",),
}


def _substitute(exc: UnicodeError):
    if not isinstance(exc, UnicodeEncodeError):
        raise exc
    out = []
    for ch in exc.object[exc.start : exc.end]:
        for cand in _SUBSTITUTES.get(ch, ()):
            try:
                cand.encode(exc.encoding)
            except (UnicodeEncodeError, LookupError):
                continue
            out.append(cand)
            break
        else:
            out.append("?")
    return "".join(out), exc.end


def harden_streams() -> None:
    """Make stdout/stderr substitute instead of crash on unencodable text."""
    import codecs

    try:
        codecs.lookup_error("netdiag")
    except LookupError:
        codecs.register_error("netdiag", _substitute)
    for stream in (sys.stdout, sys.stderr):
        enc = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
        reconfigure = getattr(stream, "reconfigure", None)
        if enc and enc not in ("utf8", "utf8sig") and reconfigure is not None:
            try:
                reconfigure(errors="netdiag")
            except (ValueError, OSError):
                pass


def _next_steps() -> str:
    from ..report.common import pad, width

    steps = [
        (
            tr(
                "同じネットワークの機器を探して台帳の下書きを作る",
                "find the devices on this network and draft a device list",
            ),
            tr("netdiag scan --save 台帳.csv", "netdiag scan --save devices.csv"),
        ),
        (
            tr(
                "台帳に名前を書き足したら、全機器をまとめて診断",
                "after naming them in the list, check every device",
            ),
            tr("netdiag check -f 台帳.csv", "netdiag check -f devices.csv"),
        ),
        (
            tr(
                "ときどき切れる原因を探す（台帳の機器を1時間測定）",
                "catch intermittent drops (measure the listed devices for 1 h)",
            ),
            tr(
                "netdiag soak -f 台帳.csv --duration 1h",
                "netdiag soak -f devices.csv --duration 1h",
            ),
        ),
        (tr("使えるコマンドの一覧", "list every command"), "netdiag --help"),
    ]
    cols = max(width(what) for what, _ in steps)
    lines = ["", tr("次にできること:", "What next:")]
    lines += [f"  {pad(what, cols)}  {cmd}" for what, cmd in steps]
    return "\n".join(lines)


def _log_is_on_stderr() -> bool:
    handlers = logging.getLogger("netdiag").handlers
    return any(type(h) is logging.StreamHandler for h in handlers)


def _in_foreground() -> bool:
    """False once the shell runs netdiag in the background: its prompt is there."""
    try:
        return os.tcgetpgrp(sys.stderr.fileno()) == os.getpgrp()
    except (OSError, ValueError):  # not the terminal netdiag was started from
        return True


def _fit(line: str, cols: int) -> str:
    """*line* as one row of at most *cols* cells, not counting its colour codes.

    A character some terminals draw one cell wide and others two ("…", "→")
    counts as two, so the line never wraps. A line break is a space.
    """
    room, out = cols, []
    for i, part in enumerate(re.split(f"({_ANSI.pattern})", line)):
        if i % 2:  # a colour code
            out.append(part)
            continue
        for ch in part:
            if unicodedata.category(ch) == "Cc":
                ch = " "
            room -= 2 if unicodedata.east_asian_width(ch) in "WFA" else 1
            if room < 0:
                return "".join(out) + "\033[0m"
            out.append(ch)
    return "".join(out)


class Progress:
    """Status lines at the bottom of the terminal, redrawn in place (on stderr).

    Off when stderr is not a terminal that renders ANSI, when ``-v`` writes its
    log there, and while netdiag runs in the background (``&``).
    """

    def __init__(self, wanted: bool = True) -> None:
        self._possible = wanted and ansi_ok(sys.stderr) and not _log_is_on_stderr()
        self._shown: List[str] = []

    @property
    def enabled(self) -> bool:
        return self._possible and _in_foreground()

    def __call__(self, message: str) -> None:
        self.show([f"… {message}"])

    @property
    def rows(self) -> int:
        """The most lines :meth:`show` can put on the screen."""
        return self._size()[1]

    def show(self, lines: Sequence[str]) -> None:
        """Replace the status lines with *lines*, cut to fit the screen."""
        if not self.enabled:
            self._shown = []  # the shell has moved the cursor since
            return
        cols, rows = self._size()
        fitted = [_fit(line, cols) for line in lines[:rows]]
        if fitted != self._shown:
            body = "\n".join(f"{line}\033[K" for line in fitted)
            echo(f"{self._home()}{body}\033[J", nl=False, err=True)
            self._shown = fitted

    def log(self, line: str) -> None:
        """Print a line that stays, above the status lines."""
        shown = self._shown
        self.done()
        echo(line, err=True)
        self.show(shown)

    def done(self) -> None:
        """Take the status lines away."""
        if self._shown and self.enabled:
            echo(f"{self._home()}\033[J", nl=False, err=True)
        self._shown = []

    def _home(self) -> str:
        """To the start of the first status line; the cursor is on the last."""
        up = len(self._shown) - 1
        return f"\r\033[{up}A" if up > 0 else "\r"

    @staticmethod
    def _size() -> Tuple[int, int]:
        """Cells per line and lines that never scroll the screen.

        Two cells stay free for the ``^C`` that the terminal prints.
        """
        try:
            cols, rows = os.get_terminal_size(sys.stderr.fileno())
        except (OSError, ValueError):
            cols, rows = 0, 0
        return (cols or 80) - 2, max(1, (rows or 24) - 1)


def check_view(progress: Progress, no_color: bool) -> Optional[Callable]:
    """The ``watch`` of a check: problems on screen as soon as they are found."""
    if not progress.enabled:
        return None
    from ..report.common import Style
    from ..report.live import check_lines

    st = Style(color=color_wanted(no_color, err=True))
    return lambda known: progress.show(check_lines(known, st, progress.rows))


def _check_then_next_steps(ctx: Context) -> None:
    """``netdiag`` alone checks this PC, then suggests what to try next."""
    try:
        ctx.command.commands["check"].main([], ctx.child("check"))
    except SystemExit:
        echo(_next_steps(), err=True)
        raise


@group(name="netdiag", no_command=_check_then_next_steps, before_read=_lang_from)
@version_option(version=__version__, prog_name="netdiag")
@option(
    "--lang",
    type=Choice(["ja", "en"]),
    default=None,
    help=Text(
        "表示言語（既定: 環境変数 NETDIAG_LANG / ロケール、なければ日本語）",
        "Display language (default: NETDIAG_LANG / locale, else Japanese).",
    ),
)
@option(
    "--verbose",
    "-v",
    is_flag=True,
    help=Text(
        "デバッグログ（内部エラーになったチェックのトレースバックなど）を標準エラーへ出力",
        "Write the debug log (such as the traceback of a check that crashed) to stderr.",
    ),
)
@option(
    "--log-file",
    type=File(),
    help=Text(
        "デバッグログを標準エラーではなくこのファイルへ出力",
        "Write the debug log to this file instead of stderr.",
    ),
)
def cli(lang: Optional[str], verbose: bool, log_file: Optional[str]) -> None:
    """netdiag — 設備ネットワークの診断 / network & device diagnosis.

    \b
    netdiag                        このPCのネットワークを診断（netdiag check と同じ）
    netdiag check 192.168.3.39:502 機器（PLC等）への到達性とポートを診断
    netdiag check -f devices.csv   台帳の全機器をまとめて診断
    netdiag scan                   同じネットワーク上の機器を一覧
    """
    global _log_file
    from .. import probes, runner  # noqa: F401  (register the built-in probes)
    from ..plugins import load_plugins

    set_language(lang)
    _log_file = log_file
    _setup_logging(verbose=verbose, log_file=log_file)
    load_plugins()
