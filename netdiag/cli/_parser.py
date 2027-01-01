"""netdiag's command line, read with the standard library alone.

netdiag 0.6.0 read its command line with click. This module reads it the same
way, so the options, help pages, usage errors and exit codes did not change
when that dependency went away:

* Options may come before, between or after the arguments. ``--`` ends them.
* A value can be attached (``--count=5``, ``-c5``), and short flags combine
  (``-vh``). A long option is never abbreviated.
* ``-h``/``--help`` is answered before any value is checked, so it works on a
  line with other mistakes, unless an option is unknown or lacks its value.
* A mistake raises :class:`UsageError`; ``--help`` and ``--version`` raise
  :class:`Help`. ``netdiag.cli.main`` prints them and picks the exit code.

Commands are declared with decorators::

    @cli.command(help=Text("...", "..."))
    @argument("host")
    @option("--count", "-c", type=IntRange(min=1), default=10)
    def ping(host, count): ...
"""

from __future__ import annotations

import difflib
import inspect
import math
import os
import shutil
import stat
import sys
import textwrap
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

# ------------------------------------------------------------------- errors


class UsageError(Exception):
    """A mistake on the command line.

    *context* names the command being read. Its usage line and a hint are
    printed above the message. Errors raised while a command line is read, or
    by the command it runs, get it filled in.
    """

    shows_usage = True

    def __init__(self, message: str, context: Optional[Context] = None) -> None:
        super().__init__(message)
        self.message = message
        self.context = context

    def format_message(self) -> str:
        return self.message

    def render(self) -> str:
        """The text for stderr, without the final newline."""
        error = f"Error: {self.format_message()}"
        if self.context is None:
            return error
        ctx = self.context
        return f"{ctx.usage()}\nTry '{ctx.path} --help' for help.\n\n{error}"


class BadOptionUsage(UsageError):
    """An option without its value, or a flag with one. Printed without the
    usage line, as click did."""

    shows_usage = False


class BadParameter(UsageError):
    """A value that does not fit its option or argument.

    *hint* names it (``'--duration'``). Left out, it is the parameter whose
    value was being read.
    """

    def __init__(self, message: str, hint: Optional[str] = None) -> None:
        super().__init__(message)
        self.hint = hint

    def format_message(self) -> str:
        if self.hint is None:
            return f"Invalid value: {self.message}"
        return f"Invalid value for {self.hint}: {self.message}"


def _did_you_mean(name: str, possibilities: Sequence[str]) -> str:
    close = sorted(difflib.get_close_matches(name, possibilities))
    if not close:
        return ""
    names = ", ".join(repr(c) for c in close)
    if len(close) == 1:
        return f" Did you mean {names}?"
    return f" (Did you mean one of: {names}?)"


class NoSuchOption(UsageError):
    def __init__(self, name: str, possibilities: Sequence[str] = ()) -> None:
        super().__init__(
            f"No such option {name!r}.{_did_you_mean(name, possibilities)}"
        )


class NoSuchCommand(UsageError):
    def __init__(self, name: str, possibilities: Sequence[str], ctx: Context) -> None:
        super().__init__(
            f"No such command {name!r}.{_did_you_mean(name, possibilities)}", ctx
        )


class NoArgsIsHelp(UsageError):
    """A group named without a command. Its help goes to stderr instead of an
    error message."""

    def __init__(self, context: Context) -> None:
        super().__init__(context.help(), context)

    def render(self) -> str:
        return self.message


class Help(Exception):
    """``--help`` or ``--version``: *text* goes to stdout, and the run ends."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text


def _attach(error: UsageError, ctx: Context) -> None:
    if error.context is None and error.shows_usage:
        error.context = ctx


# -------------------------------------------------------------------- types


class ParamType:
    """How a value on the command line becomes a Python value. A failed
    conversion raises :class:`BadParameter`."""

    name = "text"

    def metavar(self) -> str:
        return self.name.upper()

    def convert(self, value: Any) -> Any:
        return value

    def describe_range(self) -> Optional[str]:
        return None


STRING = ParamType()


class _Number(ParamType):
    def __init__(self, cast: Callable[[Any], Any], name: str) -> None:
        self.cast = cast
        self.name = name

    def convert(self, value: Any) -> Any:
        try:
            return self.cast(value)
        except ValueError:
            raise BadParameter(f"{value!r} is not a valid {self.name}.") from None


def _finite(value: Any) -> float:
    """``float``, without the ``nan`` and ``inf`` that Python reads as numbers."""
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{value!r} is not finite")
    return number


INT = _Number(int, "integer")
FLOAT = _Number(_finite, "float")


class _Range(_Number):
    def __init__(
        self,
        cast: Callable[[Any], Any],
        name: str,
        min: Optional[float] = None,
        max: Optional[float] = None,
        min_open: bool = False,
    ) -> None:
        super().__init__(cast, name)
        self.min, self.max, self.min_open = min, max, min_open

    def convert(self, value: Any) -> Any:
        rv = super().convert(value)
        too_low = self.min is not None and (
            rv <= self.min if self.min_open else rv < self.min
        )
        too_high = self.max is not None and rv > self.max
        if too_low or too_high:
            raise BadParameter(f"{rv} is not in the range {self.describe_range()}.")
        return rv

    def describe_range(self) -> str:
        if self.max is None:
            return f"x{'>' if self.min_open else '>='}{self.min}"
        if self.min is None:
            return f"x<={self.max}"
        return f"{self.min}{'<' if self.min_open else '<='}x<={self.max}"


class IntRange(_Range):
    def __init__(self, min: Optional[int] = None, max: Optional[int] = None) -> None:
        super().__init__(int, "integer range", min, max)


class FloatRange(_Range):
    def __init__(
        self,
        min: Optional[float] = None,
        max: Optional[float] = None,
        min_open: bool = False,
    ) -> None:
        super().__init__(_finite, "float range", min, max, min_open)


class Choice(ParamType):
    def __init__(self, choices: Sequence[str]) -> None:
        self.choices = list(choices)

    def metavar(self) -> str:
        return "[" + "|".join(self.choices) + "]"

    def convert(self, value: Any) -> Any:
        if value in self.choices:
            return value
        listed = ", ".join(repr(c) for c in self.choices)
        raise BadParameter(f"{value!r} is not one of {listed}.")


class File(ParamType):
    """A file name. A folder is refused; with *exists* the file must be there
    and readable. With *allow_dash*, ``-`` (standard output) passes as is."""

    name = "file"

    def __init__(self, exists: bool = False, allow_dash: bool = False) -> None:
        self.exists = exists
        self.allow_dash = allow_dash

    def convert(self, value: str) -> str:
        if self.allow_dash and value == "-":
            return value
        shown = value.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
        try:
            st = os.stat(value)
        except OSError:
            if not self.exists:
                return value
            raise BadParameter(f"File {shown!r} does not exist.") from None
        if stat.S_ISDIR(st.st_mode):
            raise BadParameter(f"File {shown!r} is a directory.")
        if not os.access(value, os.R_OK):
            raise BadParameter(f"File {shown!r} is not readable.")
        return value


_BUILTIN_TYPES = {int: INT, float: FLOAT, str: STRING}


def _param_type(type_: Any, default: Any) -> ParamType:
    if isinstance(type_, ParamType):
        return type_
    if type_ is None:
        type_ = str if default is None else type(default)
    return _BUILTIN_TYPES[type_]


# --------------------------------------------------------------- parameters


class Option:
    """An option with a value, a flag, or a ``--x/--no-x`` flag pair.

    Declared like ``Option(("-f", "--file", "device_files"), ...)``: the
    strings that start with ``-`` are the option, an identifier names the
    callback's argument. Without one, the longest option names it.
    """

    def __init__(
        self,
        decls: Sequence[str],
        *,
        type: Any = None,
        default: Any = None,
        multiple: bool = False,
        is_flag: bool = False,
        help: Any = None,
        metavar: Optional[str] = None,
        show_default: bool = False,
        callback: Optional[Callable[[Any], Any]] = None,
        action: Optional[Callable[[Context], None]] = None,
    ) -> None:
        self.opts: List[str] = []
        self.secondary: List[str] = []
        name = None
        for decl in decls:
            if not decl.startswith("-"):
                name = decl
                continue
            first, slash, second = decl.partition("/")
            self.opts.append(first)
            if slash:
                self.secondary.append(second)
        if name is None:
            longest = max(self.opts, key=_dashes)
            name = longest.lstrip("-").replace("-", "_").lower()
        self.name = name
        self.is_flag = is_flag or bool(self.secondary)
        self.type = STRING if self.is_flag else _param_type(type, default)
        self.default = bool(default) if self.is_flag else default
        self.multiple = multiple
        self.help = help
        self.metavar = metavar
        self.show_default = show_default
        self.callback = callback
        self.action = action

    def flag_value(self, opt: str) -> bool:
        return opt not in self.secondary

    def error_hint(self) -> str:
        return " / ".join(f"'{o}'" for o in self.opts)

    def process(self, given: Optional[List[Any]]) -> Any:
        if given is None:
            value = self._default()
        elif self.is_flag:
            value = given[-1]
        elif self.multiple:
            value = tuple(self.type.convert(v) for v in given)
        else:
            value = self.type.convert(given[-1])
        return self.callback(value) if self.callback else value

    def _default(self) -> Any:
        if self.is_flag:
            return self.default
        if self.multiple:
            return tuple(self.type.convert(v) for v in self.default or ())
        return None if self.default is None else self.type.convert(self.default)

    def help_record(self) -> Tuple[str, str]:
        def joined(opts: List[str]) -> str:
            text = ", ".join(sorted(opts, key=_dashes))
            return (
                text
                if self.is_flag
                else f"{text} {self.metavar or self.type.metavar()}"
            )

        term = " / ".join(joined(o) for o in (self.opts, self.secondary) if o)
        text = inspect.cleandoc(str(self.help)) if self.help else ""
        extra = []
        if self.show_default and self.default is not None:
            extra.append(f"default: {self.default}")
        if self.type.describe_range():
            extra.append(self.type.describe_range())
        if extra:
            tail = "; ".join(extra)
            text = f"{text}  [{tail}]" if text else f"[{tail}]"
        return term, text


def _dashes(opt: str) -> int:
    return len(opt) - len(opt.lstrip("-"))


_MISSING = object()


class Argument:
    """A positional argument: one value, or every remaining one (``nargs=-1``)."""

    def __init__(
        self,
        name: str,
        *,
        type: Any = None,
        required: Optional[bool] = None,
        nargs: int = 1,
        default: Any = None,
        metavar: Optional[str] = None,
        callback: Optional[Callable[[Any], Any]] = None,
    ) -> None:
        self.name = name
        self.type = _param_type(type, default)
        self.nargs = nargs
        self.required = (
            (default is None and nargs == 1) if required is None else required
        )
        self.default = default
        self.metavar = metavar
        self.callback = callback

    def make_metavar(self) -> str:
        if self.metavar:
            return self.metavar
        var = self.name.upper()
        if not self.required:
            var = f"[{var}]"
        return var + "..." if self.nargs != 1 else var

    def error_hint(self) -> str:
        return f"'{self.make_metavar()}'"

    def process(self, given: Any) -> Any:
        if self.nargs == -1:
            value = tuple(self.type.convert(v) for v in given)
        elif given is _MISSING:
            if self.required:
                raise UsageError(f"Missing argument {self.error_hint()}.")
            value = None if self.default is None else self.type.convert(self.default)
        else:
            value = self.type.convert(given)
        return self.callback(value) if self.callback else value


def _show_help(ctx: Context) -> None:
    raise Help(ctx.help())


HELP_OPTION = Option(
    ("-h", "--help"),
    is_flag=True,
    help="Show this message and exit.",
    action=_show_help,
)


def _params_of(f: Callable) -> List[Any]:
    if not hasattr(f, "__netdiag_params__"):
        f.__netdiag_params__ = []  # type: ignore[attr-defined]
    return f.__netdiag_params__  # type: ignore[attr-defined]


def option(*decls: str, **attrs: Any) -> Callable[[Callable], Callable]:
    """Declare an option of the command below (see :class:`Option`)."""

    def decorate(f: Callable) -> Callable:
        _params_of(f).insert(0, Option(decls, **attrs))
        return f

    return decorate


def argument(name: str, **attrs: Any) -> Callable[[Callable], Callable]:
    """Declare a positional argument of the command below."""

    def decorate(f: Callable) -> Callable:
        _params_of(f).insert(0, Argument(name, **attrs))
        return f

    return decorate


def version_option(version: str, prog_name: str) -> Callable[[Callable], Callable]:
    def show_version(ctx: Context) -> None:
        raise Help(f"{prog_name}, version {version}")

    return option(
        "--version",
        is_flag=True,
        help="Show the version and exit.",
        action=show_version,
    )


# ----------------------------------------------------------------- commands


class Context:
    """The command being read, under the name the user typed
    (``netdiag peer test``)."""

    def __init__(self, command: Command, path: str) -> None:
        self.command = command
        self.path = path.lstrip()  # an empty program name leaves no gap

    def child(self, name: str) -> Context:
        return Context(self.command.commands[name], f"{self.path} {name}")

    def usage(self) -> str:
        return _usage(self.path, self.command.usage_pieces(), help_width())

    def help(self) -> str:
        return self.command.format_help(self.path, help_width())


class Command:
    """A command: its parameters, its help, and the function that runs it."""

    def __init__(
        self,
        name: str,
        callback: Callable[..., Any],
        params: Sequence[Any] = (),
        help: Any = None,
    ) -> None:
        self.name = name
        self.callback = callback
        self.params = list(params)
        self.help = help
        greedy = [a for a in self.arguments() if a.nargs == -1]
        if greedy and greedy[-1] is not self.arguments()[-1]:
            raise TypeError(f"{name}: only the last argument can take every value")

    def options(self) -> List[Option]:
        return [p for p in self.params if isinstance(p, Option)] + [HELP_OPTION]

    def arguments(self) -> List[Argument]:
        return [p for p in self.params if isinstance(p, Argument)]

    def usage_pieces(self) -> List[str]:
        return ["[OPTIONS]"] + [a.make_metavar() for a in self.arguments()]

    def main(self, args: List[str], ctx: Context) -> Any:
        values, _ = self._read(args, ctx)
        return self._run(values, ctx)

    def _run(self, values: Dict[str, Any], ctx: Context) -> Any:
        try:
            return self.callback(**values)
        except UsageError as e:
            _attach(e, ctx)
            raise

    def _read(self, args: List[str], ctx: Context) -> Tuple[Dict[str, Any], List[str]]:
        try:
            return self.parse(args, ctx)
        except UsageError as e:
            _attach(e, ctx)
            raise

    # A group reads its own options up to the command name, which ends them.
    interspersed = True

    def parse(self, args: List[str], ctx: Context) -> Tuple[Dict[str, Any], List[str]]:
        """Read *args*. Returns the callback's keyword arguments and the
        arguments left over: a group's command line, or a command's extras."""
        given, positional = self._split(args)
        for opt in given:
            if opt.action is not None:
                opt.action(ctx)

        arguments = self.arguments()
        assigned, rest = self._assign(arguments, positional)
        # Values are checked in the order they were typed, then the arguments,
        # then the defaults: the first mistake on the line is the one reported.
        order: List[Any] = [o for o in given if o.action is None] + arguments
        order += [o for o in self.options() if o not in given and o.action is None]
        values: Dict[str, Any] = {}
        for param in order:
            raw = assigned[param] if isinstance(param, Argument) else given.get(param)
            try:
                values[param.name] = param.process(raw)
            except BadParameter as e:
                if e.hint is None:
                    e.hint = param.error_hint()
                raise
        if rest and self.interspersed:
            s = "" if len(rest) == 1 else "s"
            raise UsageError(f"Got unexpected extra argument{s} ({' '.join(rest)})")
        return values, rest

    def _split(self, args: List[str]) -> Tuple[Dict[Option, List[Any]], List[str]]:
        """Options as typed (in order, each with its values) and positionals."""
        long_opts: Dict[str, Option] = {}
        short_opts: Dict[str, Option] = {}
        for opt in self.options():
            for o in opt.opts + opt.secondary:
                (long_opts if o.startswith("--") else short_opts)[o] = opt
        given: Dict[Option, List[Any]] = {}
        positional: List[str] = []
        queue = list(args)
        while queue:
            arg = queue.pop(0)
            if arg == "--":
                break
            if arg.startswith("-") and len(arg) > 1:
                self._read_option(arg, queue, long_opts, short_opts, given)
            elif self.interspersed:
                positional.append(arg)
            else:
                queue.insert(0, arg)
                break
        return given, positional + queue

    @staticmethod
    def _assign(
        arguments: List[Argument], positional: List[str]
    ) -> Tuple[Dict[Argument, Any], List[str]]:
        assigned: Dict[Argument, Any] = {}
        rest = list(positional)
        for a in arguments:
            if a.nargs == -1:
                assigned[a], rest = tuple(rest), []
            else:
                assigned[a] = rest.pop(0) if rest else _MISSING
        return assigned, rest

    @staticmethod
    def _read_option(
        arg: str,
        queue: List[str],
        long_opts: Dict[str, Option],
        short_opts: Dict[str, Option],
        given: Dict[Option, List[Any]],
    ) -> None:
        def found(opt: Option, value: Any) -> None:
            given.setdefault(opt, []).append(value)

        name, eq, attached = arg.partition("=")
        opt = long_opts.get(name)
        if opt is not None:
            if opt.is_flag:
                if eq:
                    raise BadOptionUsage(f"Option {name!r} does not take a value.")
                found(opt, opt.flag_value(name))
            elif eq:
                found(opt, attached)
            elif queue:
                found(opt, queue.pop(0))
            else:
                raise BadOptionUsage(f"Option {name!r} requires an argument.")
            return
        if arg.startswith("--"):
            raise NoSuchOption(name, list(long_opts))
        for i in range(1, len(arg)):
            flag = "-" + arg[i]
            opt = short_opts.get(flag)
            if opt is None:
                raise NoSuchOption(flag)
            if opt.is_flag:
                found(opt, opt.flag_value(flag))
            elif i + 1 < len(arg):
                found(opt, arg[i + 1 :])
                return
            elif queue:
                found(opt, queue.pop(0))
                return
            else:
                raise BadOptionUsage(f"Option {flag!r} requires an argument.")

    def short_help(self, limit: int) -> str:
        """The help's first sentence, cut to *limit* characters."""
        words = str(self.help or "").partition("\n\n")[0].split()
        if words and words[0] == "\b":
            words = words[1:]
        for i, word in enumerate(words):
            # A period followed by a lowercase word ends an abbreviation, not
            # the sentence.
            if word.endswith(".") and (
                i == len(words) - 1 or not words[i + 1][0].islower()
            ):
                words = words[: i + 1]
                break
        text = " ".join(words)
        if len(text) <= limit:
            return text
        if limit < 3:
            return "..."
        return textwrap.shorten(text, limit, placeholder="...", break_on_hyphens=False)

    def format_help(self, path: str, width: int) -> str:
        parts = [_usage(path, self.usage_pieces(), width)]
        text = inspect.cleandoc(str(self.help)).partition("\f")[0] if self.help else ""
        if text:
            parts.append(_wrap(text, width, "  ", "  ", paragraphs=True))
        records = [o.help_record() for o in self.options()]
        parts.append("Options:\n" + _definition_list(records, width))
        return "\n\n".join(parts)


class Group(Command):
    """A command whose first argument names one of its own commands.

    *no_command* runs when none is named. Without it, a group named alone
    shows its help on stderr (exit 4). *before_read* sees the arguments each
    time the group reads its options.
    """

    interspersed = False

    def __init__(
        self,
        name: str,
        callback: Callable[..., Any],
        params: Sequence[Any] = (),
        help: Any = None,
        no_command: Optional[Callable[[Context], Any]] = None,
        before_read: Optional[Callable[[List[str]], None]] = None,
    ) -> None:
        super().__init__(name, callback, params, help)
        self.commands: Dict[str, Command] = {}
        self.no_command = no_command
        self.before_read = before_read

    def usage_pieces(self) -> List[str]:
        sub = "[COMMAND] [ARGS]..." if self.no_command else "COMMAND [ARGS]..."
        return ["[OPTIONS]", sub]

    def _read(self, args: List[str], ctx: Context) -> Tuple[Dict[str, Any], List[str]]:
        if self.before_read is not None:
            self.before_read(args)
        return super()._read(args, ctx)

    def main(self, args: List[str], ctx: Context) -> Any:
        if not args and self.no_command is None:
            raise NoArgsIsHelp(ctx)
        values, rest = self._read(args, ctx)
        if not rest:
            if self.no_command is None:
                raise UsageError("Missing command.", ctx)
            self._run(values, ctx)
            return self.no_command(ctx)
        name = rest[0]
        if name not in self.commands:
            if not name[:1].isalnum():
                # Read it again as this group's options, as click did: after
                # "--", a "--help" still answers and an unknown option is named.
                self._read(rest, ctx)
            raise NoSuchCommand(name, sorted(self.commands), ctx)
        self._run(values, ctx)
        return self.commands[name].main(rest[1:], ctx.child(name))

    def command(self, name: Optional[str] = None, help: Any = None) -> Callable:
        """Declare a command of this group."""
        return self._declare(Command, name, help)

    def group(self, name: Optional[str] = None, help: Any = None) -> Callable:
        """Declare a group inside this group."""
        return self._declare(Group, name, help)

    def _declare(self, kind: type, name: Optional[str], help: Any) -> Callable:
        def decorate(f: Callable) -> Command:
            cmd = kind(
                name or f.__name__.lower().replace("_", "-"),
                f,
                _params_of(f),
                f.__doc__ if help is None else help,
            )
            self.commands[cmd.name] = cmd
            return cmd

        return decorate

    def format_help(self, path: str, width: int) -> str:
        names = sorted(self.commands)
        if not names:
            return super().format_help(path, width)
        limit = width - 6 - max(len(n) for n in names)
        rows = [(n, self.commands[n].short_help(limit).strip()) for n in names]
        return (
            super().format_help(path, width)
            + "\n\nCommands:\n"
            + _definition_list(rows, width)
        )


def group(
    name: Optional[str] = None,
    no_command: Optional[Callable[[Context], Any]] = None,
    before_read: Optional[Callable[[List[str]], None]] = None,
) -> Callable:
    """Declare the top-level group."""

    def decorate(f: Callable) -> Group:
        return Group(
            name or f.__name__, f, _params_of(f), f.__doc__, no_command, before_read
        )

    return decorate


def run(root: Group, args: List[str], prog: str) -> Any:
    """Read *args* and run the command they name. Returns what it returned."""
    return root.main(args, Context(root, prog))


def detect_prog_name() -> str:
    """How netdiag was started: ``netdiag``, or ``python -m netdiag``."""
    main = sys.modules.get("__main__")
    package = getattr(main, "__package__", None)
    script = os.path.basename(sys.argv[0])
    if not package:
        return script
    module = os.path.splitext(script)[0]
    if module != "__main__":
        package = f"{package}.{module}"
    return f"python -m {package.lstrip('.')}"


# --------------------------------------------------------------------- help


def help_width() -> int:
    """Help text width: the terminal's, at most 78 and at least 50."""
    return max(min(shutil.get_terminal_size().columns, 80) - 2, 50)


class _Wrapper(textwrap.TextWrapper):
    """A word longer than the line is cut where the line ends, without looking
    for a hyphen, as click did."""

    def _handle_long_word(self, reversed_chunks, cur_line, cur_len, width):
        space_left = max(width - cur_len, 1)
        chunk = reversed_chunks[-1]
        cur_line.append(chunk[:space_left])
        reversed_chunks[-1] = chunk[space_left:]


def _fill(text: str, width: int, first: str, rest: str) -> str:
    wrapper = _Wrapper(
        width, initial_indent=first, subsequent_indent=rest, replace_whitespace=False
    )
    return wrapper.fill(text)


def _paragraphs(text: str) -> List[Tuple[int, bool, str]]:
    """(indent, keep the line breaks, text) for each paragraph. A paragraph
    whose first line is ``\\b`` keeps its line breaks."""
    out: List[Tuple[int, bool, str]] = []
    lines: List[str] = []
    indent: Optional[int] = None

    def flush() -> None:
        if not lines:
            return
        if lines[0].strip() == "\b":
            out.append((indent or 0, True, "\n".join(lines[1:])))
        else:
            out.append((indent or 0, False, " ".join(lines)))
        lines.clear()

    for line in text.splitlines():
        if not line:
            flush()
            indent = None
            continue
        if indent is None:
            stripped = line.lstrip()
            indent = len(line) - len(stripped)
            line = stripped
        lines.append(line)
    flush()
    return out


def _wrap(
    text: str, width: int, first: str = "", rest: str = "", paragraphs: bool = False
) -> str:
    text = text.expandtabs()
    if not paragraphs:
        return _fill(text, width, first, rest)
    out = []
    for indent, keep, body in _paragraphs(text):
        lead, cont = first + " " * indent, rest + " " * indent
        if keep:
            lines = body.splitlines()
            out.append(
                "\n".join(
                    (lead if i == 0 else cont) + line for i, line in enumerate(lines)
                )
            )
        else:
            out.append(_fill(body, width, lead, cont))
    return "\n\n".join(out)


def _usage(path: str, pieces: List[str], width: int) -> str:
    prefix = f"Usage: {path} "
    args = " ".join(pieces)
    if width >= len(prefix) + 20:
        return _wrap(args, width, prefix, " " * len(prefix))
    indent = " " * (len("Usage: ") + 4)
    return prefix + "\n" + _wrap(args, width, indent, indent)


def _definition_list(rows: List[Tuple[str, str]], width: int) -> str:
    """Rows of term and text under a section heading, indented two spaces."""
    indent, spacing = 2, 2
    first_col = min(max(len(term) for term, _ in rows), 30) + spacing
    text_width = max(width - first_col - 2, 10)
    hang = " " * (first_col + indent)
    lines: List[str] = []
    for term, text in rows:
        line = " " * indent + term
        if not text:
            lines.append(line)
            continue
        if len(term) <= first_col - spacing:
            line += " " * (first_col - len(term))
        else:
            lines.append(line)
            line = hang
        wrapped = _wrap(text, text_width, paragraphs=True).splitlines()
        if not wrapped:
            lines.append(line)
            continue
        lines.append(line + wrapped[0])
        lines += [hang + w for w in wrapped[1:]]
    return "\n".join(lines)
