"""``netdiag mcp``: the tools an AI agent calls, and the protocol around them.

The protocol is tested on a real server process. Everything it writes to stdout
has to be a message. Nothing here pings anything but this PC.
"""

import json
import os
import select
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import namedtuple

import pytest

from netdiag.cli import cli
from netdiag.cli._parser import Context
from netdiag.core import InputError
from netdiag.mcp.tools import command_line, tools

META = "io.modelcontextprotocol/"
MODERN = {META + "protocolVersion": "2026-07-28", META + "clientCapabilities": {}}
PATIENCE = 60  # seconds; a CI runner can be slow


class Agent:
    """An MCP client. Every message from the server is kept, in order."""

    def __init__(self, *command, **popen):
        self.process = subprocess.Popen(
            [sys.executable, *(command or ("-m", "netdiag", "mcp"))],
            **{
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
                **popen,
            },
        )
        self.messages = []
        self.garbage = []
        self.hang_up = False  # close stdout at the next message
        self._news = threading.Condition()
        threading.Thread(target=self._listen, daemon=True).start()

    def _listen(self):
        for line in self.process.stdout:
            if self.hang_up:
                self.process.stdout.close()
                return
            with self._news:
                try:
                    message = json.loads(line)
                    assert message["jsonrpc"] == "2.0"
                    self.messages.append(message)
                except (ValueError, KeyError, TypeError, AssertionError):
                    self.garbage.append(line)
                self._news.notify_all()

    def send_raw(self, data):
        self.process.stdin.write(data + b"\n")
        self.process.stdin.flush()

    def send(self, method, params=None, **more):
        message = {"jsonrpc": "2.0", "method": method, "params": params or {}, **more}
        self.send_raw(json.dumps(message, ensure_ascii=False).encode("utf-8"))

    def call(self, id, tool, arguments, **meta):
        params = {"name": tool, "arguments": arguments, "_meta": meta}
        self.send("tools/call", params, id=id)

    def wait(self, wanted):
        """The first message that *wanted* accepts."""

        def found():
            return next((m for m in self.messages if wanted(m)), None)

        with self._news:
            assert self._news.wait_for(found, PATIENCE), (self.messages, self.garbage)
            return found()

    def answer(self, id):
        return self.wait(lambda m: "method" not in m and m.get("id") == id)

    def request(self, id, method, params=None):
        self.send(method, params, id=id)
        return self.answer(id)

    def progress(self, token):
        return [
            m["params"]
            for m in self.messages
            if m.get("method") == "notifications/progress"
            and m["params"]["progressToken"] == token
        ]

    def start_soak(self, id, name, **meta):
        """Start a soak longer than any test. Returns its process id."""
        device = f"{name}-{uuid.uuid4().hex}=127.0.0.1"
        arguments = {"targets": [device], "duration": "5m"}
        self.call(id, "soak_devices", arguments, **meta)
        if meta:
            self.wait(lambda m: m.get("method") == "notifications/progress")
        return _pid_of(device)

    def end(self):
        """Close stdin and wait. Returns the exit code and stderr."""
        self.process.stdin.close()
        return self.wait_for_end()

    def wait_for_end(self):
        code = self.process.wait(PATIENCE)
        return code, self.process.stderr.read().decode("utf-8")


def _until_out_of_patience():
    deadline = time.monotonic() + PATIENCE
    while time.monotonic() < deadline:
        yield
        time.sleep(0.02)


def _pid_of(word):
    """The process with *word* on its command line, once there is one."""
    for _ in _until_out_of_patience():
        listing = subprocess.run(
            ["ps", "-A", "-ww", "-o", "pid=,args="], capture_output=True, check=True
        ).stdout.decode("utf-8", "replace")
        for line in listing.splitlines():
            if word in line:
                return int(line.split()[0])
    pytest.fail(f"no process with {word} was started")


def _wait_until_gone(pid):
    """Wait until nothing is left of the process group of *pid*."""
    for _ in _until_out_of_patience():
        try:
            os.killpg(pid, 0)
        except ProcessLookupError:
            return
        except PermissionError:  # macOS, for a process that has ended
            pass
    pytest.fail(f"process group {pid} is still there")


@pytest.fixture
def agent():
    agents = []

    def start(*command, **popen):
        agents.append(Agent(*command, **popen))
        return agents[-1]

    yield start
    for a in agents:
        a.process.kill()
        a.process.wait()
        assert a.garbage == [], "stdout is for messages only"


@pytest.fixture(scope="module")
def shared():
    """One server for the tests that leave nothing behind in it."""
    a = Agent()
    yield a
    code, err = a.end()
    assert (code, err, a.garbage) == (0, "", [])


Answer = namedtuple("Answer", "is_error text")


def _run(agent, id, tool, arguments):
    agent.call(id, tool, arguments)
    result = agent.answer(id)["result"]
    assert set(result) == {"content", "isError", "resultType", "_meta"}
    (content,) = result["content"]
    assert content["type"] == "text"
    return Answer(result["isError"], content["text"])


# -------------------------------------------------- arguments to a command line

# A server with other timing, as NAME=SECONDS, or another program to run.
_WITH = """
import sys
from netdiag.cli import main
from netdiag.mcp import server
for setting in sys.argv[1:]:
    name, value = setting.split("=", 1)
    if name == "run":
        sys.executable = value
    else:
        setattr(server, name, float(value))
main(["mcp"])
"""

TOOLS = tools(["link", "gateway"])


@pytest.mark.parametrize(
    "tool, arguments, argv",
    [
        ("check_network", {}, ["check", "--"]),
        (
            "check_network",
            {
                "targets": ["PLC1=192.168.3.39:502", "-v"],
                "device_files": ["-o"],
                "ports": ["modbus", 4840],
                "duration": 2.5,
                "internet": False,
                "only": ["link", "gateway"],
                "skip": [],
                "skip_this_pc": True,
                "format": "json",
            },
            ["check", "--file=-o", "--port=modbus", "--port=4840", "--duration=2.5"]
            + ["--only=link,gateway", "--no-host", "--format=json"]
            + ["--", "PLC1=192.168.3.39:502", "-v"],
        ),
        (
            "ping_host",
            {"host": "--help", "format": "json"},
            ["ping", "--json", "--", "--help"],
        ),
        ("ping_host", {"host": "a", "format": "text"}, ["ping", "--", "a"]),
        ("soak_devices", {}, ["soak", "--duration=30s", "--"]),
        ("soak_devices", {"duration": "1h"}, ["soak", "--duration=1h", "--"]),
    ],
)
def test_arguments_become_a_command_line(tool, arguments, argv):
    assert command_line(TOOLS[tool], arguments) == argv


@pytest.mark.parametrize(
    "tool, arguments, named",
    [
        ("ping_host", {}, "host"),
        ("ping_host", {"host": "a", "save": "x"}, "save"),
        ("ping_host", {"host": 5}, "host"),
        ("ping_host", {"host": None}, "host"),
        ("ping_host", {"host": "a", "count": True}, "count"),
        ("ping_host", {"host": "a", "count": "5"}, "count"),
        ("ping_host", {"host": "a", "count": 1.5}, "count"),
        ("ping_host", {"host": "a", "interval": False}, "interval"),
        ("ping_host", {"host": "a", "format": "html"}, "format"),
        ("ping_host", {"host": "a\0b"}, "host"),
        ("ping_host", {"host": "a\ud800"}, "host"),
        ("check_network", {"internet": 1}, "internet"),
        ("check_network", {"targets": "192.168.3.39"}, "targets"),
        ("check_network", {"targets": ["a", 1]}, "targets[1]"),
        ("check_network", {"ports": [502, True]}, "ports[1]"),
        ("check_network", {"only": ["reach"]}, "only[0]"),
    ],
)
def test_an_argument_that_does_not_fit_is_named(tool, arguments, named):
    with pytest.raises(InputError) as exc:
        command_line(TOOLS[tool], arguments)
    assert repr(named) in str(exc.value)


def test_every_argument_reaches_its_command(tmp_path):
    ledger = tmp_path / "devices.csv"
    ledger.write_text("name,host\nPLC1,127.0.0.1\n")
    special = {
        "host": "127.0.0.2",
        "device_files": [str(ledger)],
        "only": ["link"],
        "skip": ["gateway"],
        "http_url": "http://127.0.0.1/",
        "external_ip": "127.0.0.1",
        "format": "json",
    }
    by_type = {"string": "7", "integer": 7, "number": 7, "boolean": True}

    def read(tool, arguments):
        command = cli.commands[tool.command]
        words = command_line(tool, arguments)[1:]
        return command.parse(words, Context(command, tool.command))[0]

    for tool in TOOLS.values():
        needed = {a.name: "127.0.0.1" for a in tool.args if a.required}
        plain = read(tool, needed)
        for arg in tool.args:
            value = special.get(arg.name, by_type.get(arg.schema["type"], ["7"]))
            values = read(tool, {**needed, arg.name: value})
            changed = [k for k in values if values[k] != plain[k]]
            assert len(changed) == 1, (tool.name, arg.name, changed)


# ---------------------------------------------------------------- the protocol


def test_a_client_of_2026_needs_no_handshake(shared):
    found = shared.request("discover", "server/discover", {"_meta": MODERN})["result"]
    assert found["supportedVersions"] == ["2026-07-28"]
    assert found["capabilities"] == {"tools": {}}
    assert "check_network" in found["instructions"]
    listed = shared.request("list-2026", "tools/list", {"_meta": MODERN})["result"]
    for result in (found, listed):
        assert result["resultType"] == "complete"
        assert result["ttlMs"] >= 0 and result["cacheScope"] in ("public", "private")
        assert result["_meta"][META + "serverInfo"]["name"] == "netdiag"


@pytest.mark.parametrize(
    "asked, given",
    [
        ("2025-11-25", "2025-11-25"),
        ("2025-06-18", "2025-06-18"),
        ("2024-11-05", "2025-11-25"),
        ("2026-07-28", "2025-11-25"),
    ],
)
def test_an_older_client_starts_with_a_handshake(shared, asked, given):
    params = {"protocolVersion": asked, "capabilities": {}, "clientInfo": {}}
    result = shared.request(f"init {asked}", "initialize", params)["result"]
    assert result["protocolVersion"] == given
    assert result["capabilities"] == {"tools": {}}
    assert result["serverInfo"]["name"] == "netdiag" and result["instructions"]
    shared.send("notifications/initialized")
    assert shared.request(f"ping {asked}", "ping")["result"] == {}


def test_the_tools_are_listed_with_their_arguments(shared):
    listed = shared.request("list", "tools/list")["result"]["tools"]
    by_name = {t["name"]: t for t in listed}
    assert list(by_name) == [
        "check_network",
        "scan_network",
        "ping_host",
        "soak_devices",
    ]
    for tool in listed:
        assert tool["description"] and tool["title"]
        assert tool["annotations"] == {"readOnlyHint": True, "openWorldHint": True}
        assert tool["inputSchema"]["type"] == "object"
        assert tool["inputSchema"]["additionalProperties"] is False
        assert all(p["description"] for p in tool["inputSchema"]["properties"].values())
    assert by_name["ping_host"]["inputSchema"]["required"] == ["host"]
    only = by_name["check_network"]["inputSchema"]["properties"]["only"]
    assert "gateway" in only["items"]["enum"]
    assert "reach" not in only["items"]["enum"]  # a check of a device


def _request(**changes):
    return json.dumps({"jsonrpc": "2.0", "id": "E", "method": "ping", **changes})


def _with_meta(**meta):
    return _request(method="tools/list", params={"_meta": meta})


@pytest.mark.parametrize(
    "line, id, code",
    [
        ("{", None, -32700),
        ('{"id": NaN}', None, -32700),
        (b"\xff\xfe", None, -32700),
        ("[" * 100_000, None, -32700),
        ("[]", None, -32600),
        ("7", None, -32600),
        ("{}", None, -32600),
        (_request(id=None), None, -32600),
        (_request(id=True), None, -32600),
        (_request(id=[1]), None, -32600),
        (_request(jsonrpc="1.0"), "E", -32600),
        (_request(method=5), "E", -32600),
        (_request(method="resources/list"), "E", -32601),
        (_request(params=[]), "E", -32602),
        (_request(method="server/discover"), "E", -32602),
        (_with_meta(**{META + "protocolVersion": "2026-07-28"}), "E", -32602),
        (_with_meta(**{**MODERN, META + "protocolVersion": 7}), "E", -32602),
        (_with_meta(**{**MODERN, META + "protocolVersion": "2030-01-01"}), "E", -32022),
        (_request(method="tools/call", params={"name": "rm"}), "E", -32602),
        (_request(method="tools/call", params={"name": ["ping_host"]}), "E", -32602),
        (
            _request(
                method="tools/call", params={"name": "check_network", "arguments": []}
            ),
            "E",
            -32602,
        ),
    ],
)
def test_a_bad_request_gets_its_error_code(shared, line, id, code):
    shared.messages.clear()
    shared.send_raw(line if isinstance(line, bytes) else line.encode())
    message = shared.answer(id)
    assert message["error"]["code"] == code and message["error"]["message"]
    if code == -32022:
        assert message["error"]["data"] == {
            "supported": ["2026-07-28"],
            "requested": "2030-01-01",
        }


def test_what_is_not_a_request_gets_no_answer(shared):
    shared.messages.clear()
    shared.send("notifications/initialized")
    shared.send("notifications/whatever")
    shared.send("tools/list")  # without an id
    shared.send("notifications/cancelled", {"requestId": "no such call"})
    shared.send("notifications/cancelled", {"requestId": [1]})
    shared.send_raw(b'{"jsonrpc": "2.0", "id": 5, "result": {}}')
    shared.send_raw(b"")
    shared.request("last", "ping")
    assert [m["id"] for m in shared.messages] == ["last"]


# --------------------------------------------------------------- calling tools


def test_a_fault_on_the_network_is_a_successful_call(shared):
    arguments = {"targets": ["127.0.0.1:1"], "skip_this_pc": True, "count": 1}
    text = _run(shared, "fault", "check_network", arguments)
    assert text.is_error is False and "Result: Problem" in text.text
    arguments["format"] = "json"
    report = _run(shared, "fault-json", "check_network", arguments)
    assert report.is_error is False and json.loads(report.text)["status"] == "fail"


@pytest.mark.parametrize(
    "tool, arguments, said",
    [
        ("ping_host", {"host": "127.0.0.1", "count": 0}, "--count"),  # the command
        ("ping_host", {"host": "127.0.0.1\0"}, "'host'"),  # the server
        ("scan_network", {"networks": ["--help"]}, "--help"),
        ("soak_devices", {"targets": ["127.0.0.1"], "duration": "-v"}, "'-v'"),
        ("check_network", {"device_files": ["-h"]}, "'-h'"),
    ],
)
def test_a_call_that_cannot_run_is_an_error_the_agent_can_read(
    shared, tool, arguments, said
):
    answer = _run(shared, f"bad {tool} {said}", tool, arguments)
    assert answer.is_error is True
    assert said in answer.text and "Traceback" not in answer.text


def test_japanese_text_arrives_intact(agent):
    a = agent(
        *["-m", "netdiag", "--lang", "ja", "mcp"],
        env={**os.environ, "PYTHONIOENCODING": "latin-1"},
    )
    answer = _run(
        a,
        "日本語",
        "check_network",
        {"targets": ["プレス1=127.0.0.1"], "skip_this_pc": True, "count": 1},
    )
    assert "プレス1" in answer.text and "結論" in answer.text


@pytest.mark.parametrize(
    "script, said",
    [
        ("echo no network to scan >&2; exit 3", "no network to scan"),
        ("exit 5", "netdiag ended with exit code 5 and no message."),
        ("echo half a report; exit 5", "netdiag ended with exit code 5"),
    ],
)
def test_a_run_without_a_report_is_an_error(agent, tmp_path, script, said):
    a = agent("-c", _WITH, _program(tmp_path, script))
    answer = _run(a, 1, "scan_network", {})
    assert answer.is_error is True and answer.text.startswith(said)


def test_the_folder_of_the_agent_cannot_replace_netdiag(agent, tmp_path):
    (tmp_path / "netdiag.py").write_text("raise SystemExit('planted')")
    a = agent("-P", "-m", "netdiag", "mcp", cwd=tmp_path)
    answer = _run(a, 1, "ping_host", {"host": "127.0.0.1", "count": 1})
    assert answer.is_error is False and "127.0.0.1" in answer.text


def test_calls_run_one_at_a_time_in_order(shared):
    began = time.monotonic()
    for id in ("first", "second", "third"):
        arguments = {"host": "127.0.0.1", "count": 3, "interval": 0.2}
        shared.call(id, "ping_host", arguments)
    shared.answer("third")
    assert time.monotonic() - began >= 3 * 2 * 0.2
    order = [m.get("id") for m in shared.messages]
    assert order.index("first") < order.index("second") < order.index("third")


def test_a_cancelled_call_ends_and_is_not_heard_of_again(agent):
    a = agent("-c", _WITH, "GRACE=600")
    pid = a.start_soak("running", "CANCELLED", progressToken="running")
    endless = {"targets": ["127.0.0.1"], "duration": "5m"}
    a.call("waiting", "soak_devices", endless, progressToken="waiting")
    a.call("next", "ping_host", {"host": "127.0.0.1", "count": 1})
    a.request("meanwhile", "tools/list")
    a.send("notifications/cancelled", {"requestId": "waiting"})
    a.send("notifications/cancelled", {"requestId": "running"})
    a.request("cancelled", "ping")
    _wait_until_gone(pid)
    a.answer("next")
    assert [m["id"] for m in a.messages if "id" in m] == [
        "meanwhile",
        "cancelled",
        "next",
    ]
    last_word = a.messages.index(a.answer("cancelled"))
    assert all("id" in m for m in a.messages[last_word:])
    assert a.end() == (0, "")


def test_progress_grows_and_tells_what_the_command_says(agent):
    a = agent("-c", _WITH, "TICK=0.2", "_LOOK=0.1")
    arguments = {"targets": ["127.0.0.1"], "duration": "1s"}
    a.call("P", "soak_devices", arguments, progressToken=7)
    a.call("Q", "ping_host", {"host": "127.0.0.1", "count": 3}, progressToken="q")
    a.call("R", "ping_host", {"host": "127.0.0.1", "count": 3})
    a.answer("R")
    told = a.progress(7)
    values = [p["progress"] for p in told]
    assert values == sorted(set(values))
    messages = [p.get("message", "") for p in told if "message" in p]
    assert "Measuring 1 device" in messages[0] and "Stopping" in messages[-1]
    assert len(told) > len(messages)  # a sign of life while the command is silent
    # A call that waits for its turn is alive too. Nothing follows an answer.
    answered = a.messages.index(a.answer("P"))
    tokens = [m.get("params", {}).get("progressToken") for m in a.messages]
    assert "q" in tokens[:answered] and 7 not in tokens[answered:]
    assert "q" not in tokens[a.messages.index(a.answer("Q")) :]


# ------------------------------------------------------------------ the end


@pytest.mark.parametrize("how", ["eof", "SIGTERM", "SIGHUP", "stdout"])
def test_the_run_ends_with_the_server(agent, how):
    a = agent("-c", _WITH, "GRACE=600")
    pid = a.start_soak(1, f"ENDED-BY-{how}")
    a.request("serving", "ping")
    if how == "eof":
        a.process.stdin.close()
    elif how == "stdout":
        a.hang_up = True
        a.send("ping", id="the last message")
    else:
        a.process.send_signal(getattr(signal, how))
    assert a.wait_for_end() == (0, "")
    _wait_until_gone(pid)


def test_ctrl_c_ends_the_server_and_its_run(agent):
    a = agent("-c", _WITH, "GRACE=600")
    pid = a.start_soak(1, "CTRL-C", progressToken=1)
    a.process.send_signal(signal.SIGINT)
    assert a.wait_for_end() == (130, "\nInterrupted.\n")
    _wait_until_gone(pid)


# Stand in for a run: one does not react to Ctrl-C, the other leaves a program
# behind that does not.
_STUBBORN = """
trap '' INT
sleep 300 &
echo "pid $$" >&2
wait
"""
_LEAVES_ONE_BEHIND = """
(trap '' INT; exec sleep 300) &
echo "pid $$" >&2
wait
"""
_MISSES_THE_FIRST = """
trap 'trap - INT' INT
echo "pid $$" >&2
while :; do sleep 0.1; done
"""


def _program(tmp_path, script):
    run = tmp_path / "run"
    run.write_text("#!/bin/sh\n" + script)
    run.chmod(0o755)
    return f"run={run}"


@pytest.mark.parametrize(
    "script, grace, how",
    [
        (_STUBBORN, "GRACE=0.2", "cancel"),
        (_STUBBORN, "GRACE=600", "second signal"),
        (_LEAVES_ONE_BEHIND, "GRACE=600", "cancel"),
        (_MISSES_THE_FIRST, "GRACE=600", "cancel"),
    ],
    ids=["after the grace period", "at the second signal", "left behind", "missed"],
)
def test_what_does_not_stop_is_killed(agent, tmp_path, script, grace, how):
    a = agent("-c", _WITH, _program(tmp_path, script), grace, "_LOOK=0.1")
    a.call(1, "check_network", {}, progressToken="t")
    started = a.wait(lambda m: "pid" in m.get("params", {}).get("message", ""))
    pid = int(started["params"]["message"].split()[1])
    if how == "cancel":
        a.send("notifications/cancelled", {"requestId": 1})
    else:
        a.process.stdin.close()
        # Each signal after the end has begun cuts the grace period short. One
        # that arrives while Python itself shuts down ends it the plain way.
        for _ in _until_out_of_patience():
            if a.process.poll() is not None:
                break
            a.process.send_signal(signal.SIGTERM)
        assert a.process.returncode in (0, -signal.SIGTERM)
    _wait_until_gone(pid)


def test_a_client_that_stops_reading_does_not_keep_the_server(agent):
    a = agent()
    a.request("serving", "ping")
    with a._news:  # the listener stops at its next message
        for id in range(40):
            a.send("tools/list", id=id)
        select.select([a.process.stdout], [], [], PATIENCE)
        a.process.send_signal(signal.SIGTERM)
        assert a.process.wait(PATIENCE) == 0


def test_a_person_at_a_terminal_is_told_what_this_is(agent):
    terminal, side = os.openpty()
    a = agent(stdin=side)
    os.close(side)
    assert b"An AI agent starts this" in a.process.stderr.readline()
    os.close(terminal)
    assert a.wait_for_end()[0] == 0
