"""The tools an AI agent can call, each one a netdiag command.

One table drives both what ``tools/list`` shows and the command line of a call.
Names, JSON types and the limits in the schemas are checked here. The rest is left
to the command itself, whose usage error the agent gets to read.

A tool takes only what changes an answer. Each call has an upper limit on its
length, because a client that gives up on one may not say so, and every later
call waits for it.

The text is for a language model, so it is English whatever the display language.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Tuple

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
    command: Tuple[str, ...]
    args: Tuple[Arg, ...]
    read_only: bool = True  # clients may run these without asking the user
    narrates: bool = False  # says on stderr how the run is going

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
            "annotations": {
                "readOnlyHint": self.read_only,
                "destructiveHint": False,
                "openWorldHint": True,
            },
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
    return [*tool.command, *options, "--", *positionals]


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
    low, high = schema.get("minimum"), schema.get("maximum")
    if (low is not None and value < low) or (high is not None and value > high):
        raise InputError(f"{name!r} must be from {low} to {high}.")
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


def _flag(option: str) -> Argv:
    return lambda on: [option] if on else []


_STRING = {"type": "string"}
_STRINGS = {"type": "array", "items": _STRING}
_BOOLEAN = {"type": "boolean"}


def _from(low: float, high: float, json_type: str = "number") -> Dict[str, Any]:
    return {"type": json_type, "minimum": low, "maximum": high}


def _targets(description: str) -> Arg:
    return Arg("targets", description, _STRINGS, list, positional=True)


_DEVICE_FILES = Arg(
    "device_files",
    "Absolute paths of device lists on this PC: CSV, JSON or TOML files with the "
    "name, address, ports and group of each device.",
    _STRINGS,
    _each("--file"),
)
_TIMEOUT = Arg(
    "timeout",
    "Seconds to wait for each ping reply. A later reply counts as lost. Default 1.",
    _from(0.001, 10),
    _value("--timeout"),
)


def _interval(per: str) -> Arg:
    return Arg(
        "interval",
        f"Seconds between pings{per}. Default 0.2.",
        _from(0.01, 1),
        _value("--interval"),
    )


def _ports(description: str) -> Arg:
    return Arg(
        "ports",
        description,
        {"type": "array", "items": {"type": ["string", "integer"]}},
        _each("--port"),
    )


# ------------------------------------------------------------------- the tools

_TABLE = (
    Tool(
        "check_network",
        "Check this PC's network and devices",
        "Find out what is wrong with the network of this PC and with devices on it "
        "(PLCs, HMIs, robots, servers), and why. Start here for any network problem. "
        "It always checks this PC: link, IP settings, gateway, ARP. With targets or "
        "device_files it also checks the route, ping and listed TCP ports of each "
        "device, and compares the devices to say where to look first. Name a device "
        "that works next to one that does not, if you can. The report names the "
        "cause and the next steps. It sends pings, and opens TCP connections only to "
        "the ports you give. It usually takes 2 to 15 seconds.",
        ("check",),
        (
            _targets(
                "Devices to check: an IP address or host name, with optional ports "
                "and a name. Examples: 192.168.3.39, 192.168.3.39:502, "
                "PLC1=192.168.3.39:modbus,4840."
            ),
            _DEVICE_FILES,
            _ports(
                "TCP ports to check on every device: numbers, or names such as "
                "modbus, enip, opcua, s7, melsoft, fins, http, https, ssh."
            ),
            Arg(
                "count",
                "Pings to each device and to the gateway. Default 10, or 5 where "
                "only the ping command of the system can be used. 200 find a loss of "
                "a few percent. They take about 40 seconds, more with over 40 "
                "devices, and twice as long with internet. Many clients give up on a "
                "call after 60 seconds.",
                _from(1, 200, "integer"),
                _value("--count"),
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
                "IP address for the internet check, instead of 1.1.1.1. Turns "
                "internet on.",
                _STRING,
                _value("--external-ip"),
            ),
            Arg(
                "dns_name",
                "Host name for the DNS check, instead of example.com. Turns "
                "internet on.",
                _STRING,
                _value("--dns-name"),
            ),
        ),
    ),
    Tool(
        "check_url",
        "Time a web address",
        "Fetch a URL once, and time each step: DNS, TCP connection, TLS and first "
        "byte. Also check the certificate. Use it when a web page or a web API is "
        "slow or fails. It sends a GET request and follows redirects. The page of a "
        "device can act on a GET, so give only a URL that the user named.",
        ("check", "--only=http,tls"),
        (
            Arg(
                "url",
                "The address, starting with http:// or https://.",
                _STRING,
                _value("--http-url"),
                required=True,
            ),
        ),
        read_only=False,
    ),
    Tool(
        "scan_network",
        "List the devices on a network",
        "List the devices that are on a network, with IP address, MAC address, "
        "vendor and round-trip time. Use it when you do not know the addresses, or "
        "to find two devices with one IP address. It pings every address of the "
        "range twice and reads the ARP table, so it also finds devices of the local "
        "subnet that do not answer ping. It usually takes under 15 seconds. Scan "
        "only networks that the user is responsible for.",
        ("scan",),
        (
            Arg(
                "networks",
                "Ranges to scan, such as 192.168.3.0/24, 192.168.3.10-60 or "
                "192.168.3.39, with at most 512 addresses in one call. Default: the "
                "subnets of this PC, where a larger one is narrowed to the 256 "
                "addresses around this PC.",
                _STRINGS,
                list,
                positional=True,
            ),
            _ports(
                "TCP ports to check on the devices found: numbers, or names such as "
                "modbus. Default: none, and no port is touched."
            ),
            Arg(
                "names",
                "Also look up host names. Default false.",
                _BOOLEAN,
                _flag("--names"),
            ),
        ),
    ),
    Tool(
        "ping_host",
        "Ping one host",
        "Measure round-trip time, jitter and packet loss to one host, with the 95% "
        "upper bound of the loss. Use it for numbers only. To learn why a host does "
        "not answer, use check_network. It takes count x interval seconds, 2 by "
        "default, plus the wait for the last reply. Many clients give up on a call "
        "after 60 seconds.",
        ("ping",),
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
                _from(1, 300, "integer"),
                _value("--count"),
            ),
            _interval(""),
            _TIMEOUT,
        ),
    ),
    Tool(
        "soak_devices",
        "Watch devices for drops",
        "Ping devices without a break for a set time, to catch connections that drop "
        "now and then. The report gives the start and length of every drop, says "
        "whether one, some or all devices dropped together, and so where to look. "
        "Give several devices on the same switch: one device alone cannot show where "
        "the fault is. The call takes as long as duration. Other calls that measure "
        "wait until it ends. It cannot watch for more than 10 minutes. For that, do not "
        "call it again and again, but give the user a command to run in a terminal, "
        "such as: netdiag soak 192.168.3.39 192.168.3.40 --duration 3h",
        ("soak",),
        (
            _targets(
                "Devices to watch, each as an IP address, a host name or "
                "NAME=address. Give targets, device_files or both."
            ),
            _DEVICE_FILES,
            Arg(
                "duration",
                "How many seconds to watch. Default 30. Many clients give up on a "
                "call after 60 seconds, so ask for more only if yours waits longer.",
                {**_from(1, 600), "default": 30},
                _value("--duration"),
            ),
            _interval(" to each device"),
            _TIMEOUT,
            Arg(
                "min_lost",
                "Lost pings in a row that count as a drop. Default 2.",
                _from(1, 100, "integer"),
                _value("--min-lost"),
            ),
        ),
        narrates=True,
    ),
    Tool(
        "compare_snapshot",
        "Show what changed on this PC",
        "Compare the network settings of this PC with a snapshot that was saved "
        "while the network worked: adapters, addresses, routes, DNS, ARP. Use it for "
        "'it worked yesterday'. It needs a snapshot that the user saved before with "
        "'netdiag snapshot save'. Without one the call is an error, and nothing can "
        "tell what changed.",
        ("snapshot", "diff"),
        (
            Arg(
                "name",
                "Name of the snapshot. Default: the one saved without a name.",
                _STRING,
                lambda value: [value],
                positional=True,
            ),
        ),
    ),
)

TOOLS: Dict[str, Tool] = {tool.name: tool for tool in _TABLE}
