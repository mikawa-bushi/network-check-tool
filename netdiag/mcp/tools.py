"""The tools an AI agent can call, each one a netdiag command.

One table drives both what ``tools/list`` shows and the command line of a call.
Only names and JSON types are checked here. Ranges and formats are left to the
command itself, whose usage error the agent gets to read.

The text is for a language model, so it is English whatever the display language.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Sequence, Tuple

from ..core import InputError

Argv = Callable[[Any], List[str]]


@dataclass(frozen=True)
class Arg:
    """One argument of a tool. *argv* gives its words on the command line."""

    name: str
    description: str
    schema: Mapping[str, Any]
    argv: Argv
    positional: bool = False
    required: bool = False


@dataclass(frozen=True)
class Tool:
    name: str
    title: str
    description: str
    command: str
    args: Tuple[Arg, ...]

    def listing(self) -> Dict[str, Any]:
        """The tool as ``tools/list`` shows it."""
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": {
                "type": "object",
                "properties": {
                    a.name: {**a.schema, "description": a.description}
                    for a in self.args
                },
                "required": [a.name for a in self.args if a.required],
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": True, "openWorldHint": True},
        }


def command_line(tool: Tool, arguments: Mapping[str, Any]) -> List[str]:
    """The netdiag command and its words for a call with *arguments*.

    No value can be read as an option: each is attached to its own
    (``--option=value``) or comes after ``--``. Raises InputError naming the
    argument that does not fit.
    """
    known = [a.name for a in tool.args]
    for name in arguments:
        if name not in known:
            raise InputError(
                f"{tool.name} has no argument {name!r}. It takes: {', '.join(known)}."
            )
    options: List[str] = []
    positionals: List[str] = []
    for arg in tool.args:
        if arg.name in arguments:
            value = arguments[arg.name]
            _check(arg.name, value, arg.schema)
        elif arg.required:
            raise InputError(f"{tool.name} needs the argument {arg.name!r}.")
        elif "default" in arg.schema:
            value = arg.schema["default"]
        else:
            continue
        (positionals if arg.positional else options).extend(arg.argv(value))
    return [tool.command, *options, "--", *positionals]


_JSON_TYPES: Dict[str, Tuple[type, ...]] = {
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "array": (list,),
}


def _is(value: Any, json_type: str) -> bool:
    if isinstance(value, bool):  # an int to Python, but not to JSON
        return json_type == "boolean"
    return isinstance(value, _JSON_TYPES[json_type])


def _check(name: str, value: Any, schema: Mapping[str, Any]) -> None:
    wanted = schema["type"]
    types = [wanted] if isinstance(wanted, str) else wanted
    if not any(_is(value, t) for t in types):
        raise InputError(f"{name!r} must be of type {' or '.join(types)}.")
    if "enum" in schema and value not in schema["enum"]:
        raise InputError(
            f"{name!r} cannot be {value!r}. Use one of: {', '.join(schema['enum'])}."
        )
    if isinstance(value, str) and not _fits_a_command_line(value):
        raise InputError(f"{name!r} holds a character that no command can take.")
    if isinstance(value, list):
        for i, item in enumerate(value):
            _check(f"{name}[{i}]", item, schema["items"])


def _fits_a_command_line(text: str) -> bool:
    try:
        return b"\0" not in text.encode("utf-8")
    except UnicodeEncodeError:  # half of a surrogate pair, as "\ud800" in JSON
        return False


# -------------------------------------------------- arguments on a command line


def _value(option: str) -> Argv:
    return lambda value: [f"{option}={value}"]


def _each(option: str) -> Argv:
    return lambda values: [f"{option}={value}" for value in values]


def _joined(option: str) -> Argv:
    return lambda values: [f"{option}={','.join(values)}"] if values else []


def _flag(option: str) -> Argv:
    return lambda on: [option] if on else []


def _strings(**items: Any) -> Dict[str, Any]:
    return {"type": "array", "items": {"type": "string", **items}}


_STRING = {"type": "string"}
_INTEGER = {"type": "integer"}
_NUMBER = {"type": "number"}
_BOOLEAN = {"type": "boolean"}


def _targets(description: str) -> Arg:
    return Arg("targets", description, _strings(), list, positional=True)


_DEVICE_FILES = Arg(
    "device_files",
    "Paths of device lists on this PC (CSV, JSON, TOML or YAML with name, address, "
    "ports and group of each device). Use absolute paths.",
    _strings(),
    _each("--file"),
)
_TIMEOUT = Arg(
    "timeout",
    "Seconds to wait for each ping reply. A later reply counts as lost. Default 1.",
    _NUMBER,
    _value("--timeout"),
)


def _interval(per: str) -> Arg:
    return Arg(
        "interval",
        f"Seconds between pings{per}. Default 0.2.",
        _NUMBER,
        _value("--interval"),
    )


def _ports(description: str) -> Arg:
    return Arg(
        "ports",
        description,
        {"type": "array", "items": {"type": ["string", "integer"]}},
        _each("--port"),
    )


def _format(json_option: str) -> Arg:
    return Arg(
        "format",
        '"text" (default) is the short report. "json" holds every measured value '
        "and stable result codes, and is much longer.",
        {"type": "string", "enum": ["text", "json"]},
        lambda value: [json_option] if value == "json" else [],
    )


# ------------------------------------------------------------------- the tools


def tools(check_names: Sequence[str]) -> Dict[str, Tool]:
    """Every tool by its name. *check_names* are the checks of this PC that
    ``check_network`` can be limited to."""
    checks = _strings(enum=sorted(check_names))
    table = (
        Tool(
            "check_network",
            "Check this PC's network and devices",
            "Find out what is wrong with the network of this PC and with devices on "
            "it (PLCs, HMIs, robots, servers), and why. Start here for any network "
            "problem. Without arguments it checks this PC only: link, IP settings, "
            "gateway, ARP. With targets or device_files it also checks the route, "
            "ping and listed TCP ports of each device, and compares the devices to "
            "say where to look first. The report names the cause and the next steps. "
            "It sends pings and opens TCP connections only to the ports you give. "
            "It usually takes 2 to 15 seconds, and longer with a high count or a "
            "duration.",
            "check",
            (
                _targets(
                    "Devices to check: an IP address or host name, with optional "
                    "ports and a name. Examples: 192.168.3.39, 192.168.3.39:502, "
                    "PLC1=192.168.3.39:modbus,4840."
                ),
                _DEVICE_FILES,
                _ports(
                    "TCP ports to check on every device: numbers, or names such as "
                    "modbus, enip, opcua, s7, melsoft, fins, http, https, ssh."
                ),
                Arg(
                    "count",
                    "Pings per device. Default 10. Use 100 to 300 (20 to 60 seconds) "
                    "to find packet loss that comes and goes.",
                    _INTEGER,
                    _value("--count"),
                ),
                Arg(
                    "duration",
                    "Ping for this many seconds, instead of count.",
                    _NUMBER,
                    _value("--duration"),
                ),
                _TIMEOUT,
                Arg(
                    "internet",
                    "Also check internet access: an external address, DNS, IPv6. "
                    "Default false, because equipment networks are often closed.",
                    _BOOLEAN,
                    _flag("--internet"),
                ),
                Arg(
                    "external_ip",
                    "IP address for the internet check, instead of 1.1.1.1. "
                    "Turns internet on.",
                    _STRING,
                    _value("--external-ip"),
                ),
                Arg(
                    "dns_name",
                    "Host name for the DNS check, instead of example.com. "
                    "Turns internet on.",
                    _STRING,
                    _value("--dns-name"),
                ),
                Arg(
                    "tcp",
                    "TCP services to connect to from this PC, each as host:port.",
                    _strings(),
                    _each("--tcp"),
                ),
                Arg(
                    "http_url",
                    "URL to fetch, to time its DNS, TCP, TLS and HTTP steps.",
                    _STRING,
                    _value("--http-url"),
                ),
                Arg(
                    "only",
                    "Run only these checks of this PC. The checks of the devices "
                    "still run.",
                    checks,
                    _joined("--only"),
                ),
                Arg(
                    "skip",
                    "Leave out these checks of this PC.",
                    checks,
                    _joined("--skip"),
                ),
                Arg(
                    "skip_this_pc",
                    "Check the devices only. Needs targets or device_files.",
                    _BOOLEAN,
                    _flag("--no-host"),
                ),
                _format("--format=json"),
            ),
        ),
        Tool(
            "scan_network",
            "List the devices on a network",
            "List the devices that are on a network, with IP address, MAC address, "
            "vendor and round-trip time. Use it when you do not know the addresses, "
            "or to find two devices with one IP address. It pings every address of "
            "the range twice and reads the ARP table, so it also finds devices of "
            "the local subnet that do not answer ping. It usually takes under 15 "
            "seconds. Scan only networks that the user is responsible for.",
            "scan",
            (
                Arg(
                    "networks",
                    "Ranges to scan, such as 192.168.3.0/24, 192.168.3.10-60 or "
                    "192.168.3.39. Default: the subnets of this PC.",
                    _strings(),
                    list,
                    positional=True,
                ),
                _ports(
                    "TCP ports to check on the devices found: numbers, or names such "
                    "as modbus. Default: none, and no port is touched."
                ),
                Arg(
                    "names",
                    "Also look up host names. Default false.",
                    _BOOLEAN,
                    _flag("--names"),
                ),
                Arg(
                    "max_hosts",
                    "The most addresses to scan. A larger range is refused. "
                    "Default 512.",
                    _INTEGER,
                    _value("--max-hosts"),
                ),
                _format("--format=json"),
            ),
        ),
        Tool(
            "ping_host",
            "Ping one host",
            "Measure round-trip time, jitter and packet loss to one host, with the "
            "95% upper bound of the loss. Use it for numbers only. To learn why a "
            "host does not answer, use check_network. It takes count x interval "
            "seconds, 2 by default, plus the wait for the last reply.",
            "ping",
            (
                Arg(
                    "host",
                    "IP address or host name.",
                    _STRING,
                    lambda value: [value],
                    positional=True,
                    required=True,
                ),
                Arg(
                    "count",
                    "Number of pings. Default 10.",
                    _INTEGER,
                    _value("--count"),
                ),
                _interval(""),
                _TIMEOUT,
                _format("--json"),
            ),
        ),
        Tool(
            "soak_devices",
            "Watch devices for drops",
            "Ping devices without a break for a set time, to catch connections that "
            "drop now and then. The report gives the start and length of every drop, "
            "says whether one, some or all devices dropped together, and so where to "
            "look. Give several devices on the same switch: one device alone cannot "
            "show where the fault is. The call takes as long as duration. Other calls "
            "that measure wait until it ends.",
            "soak",
            (
                _targets(
                    "Devices to watch, each as an IP address, a host name or "
                    "NAME=address. Give targets, device_files or both."
                ),
                _DEVICE_FILES,
                Arg(
                    "duration",
                    "How long to watch, such as 45s, 10m or 1h30m. Default 30s. Many "
                    "clients give up on a call after 60 seconds, so ask for more only "
                    "if yours waits longer.",
                    {**_STRING, "default": "30s"},
                    _value("--duration"),
                ),
                _interval(" to each device"),
                _TIMEOUT,
                Arg(
                    "min_lost",
                    "Lost pings in a row that count as a drop. Default 2.",
                    _INTEGER,
                    _value("--min-lost"),
                ),
                _format("--format=json"),
            ),
        ),
    )
    return {tool.name: tool for tool in table}
