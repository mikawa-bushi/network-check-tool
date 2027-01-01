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
from netdiag.mcp.tools import TOOLS, command_line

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
        self._listener = threading.Thread(target=self._listen, daemon=True)
        self._listener.start()

    def _listen(self):
        for line in self.process.stdout or ():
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
        arguments = {"targets": [device], "duration": 300}
        self.call(id, "soak_devices", arguments, **meta)
        if meta:
            self.wait(lambda m: m.get("method") == "notifications/progress")
        return _pid_of(device)

    def hear_out(self):
        """Wait until everything the ended server wrote has been read."""
        self._listener.join(PATIENCE)
        assert not self._listener.is_alive()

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
        a.hear_out()
        assert a.garbage == [], "stdout is for messages only"


@pytest.fixture(scope="module")
def shared():
    """One server for the tests that leave nothing behind in it."""
    a = Agent()
    yield a
    code, err = a.end()
    assert (code, err, a.garbage) == (0, "", [])


Answer = namedtuple("Answer", "is_error text notes")


def _run(agent, id, tool, arguments):
    agent.call(id, tool, arguments)
    result = agent.answer(id)["result"]
    assert set(result) == {"content", "isError", "resultType", "_meta"}
    assert all(content["type"] == "text" for content in result["content"])
    text, *notes = [content["text"] for content in result["content"]]
    return Answer(result["isError"], text, notes)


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
                "timeout": 2.5,
                "internet": False,
            },
            ["check", "--file=-o", "--port=modbus", "--port=4840", "--timeout=2.5"]
            + ["--", "PLC1=192.168.3.39:502", "-v"],
        ),
        (
            "check_url",
            {"url": "-o"},
            ["check", "--only=http,tls", "--http-url=-o", "--"],
        ),
        ("ping_host", {"host": "--help"}, ["ping", "--", "--help"]),
        ("soak_devices", {}, ["soak", "--duration=30", "--"]),
        ("soak_devices", {"duration": 600}, ["soak", "--duration=600", "--"]),
        ("compare_snapshot", {}, ["snapshot", "diff", "--"]),
        ("compare_snapshot", {"name": "-h"}, ["snapshot", "diff", "--", "-h"]),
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
        ("ping_host", {"host": "a", "count": 0}, "count"),
        ("ping_host", {"host": "a", "count": 10**9}, "count"),
        ("ping_host", {"host": "a", "interval": 60}, "interval"),
        ("ping_host", {"host": "a", "timeout": float("inf")}, "timeout"),
        ("check_network", {"count": 201}, "count"),
        ("soak_devices", {"duration": 601}, "duration"),
        ("soak_devices", {"duration": "1h"}, "duration"),
        ("check_url", {}, "url"),
        ("ping_host", {"host": "a\0b"}, "host"),
        ("ping_host", {"host": "a\ud800"}, "host"),
        ("check_network", {"internet": 1}, "internet"),
        ("check_network", {"targets": "192.168.3.39"}, "targets"),
        ("check_network", {"targets": ["a", 1]}, "targets[1]"),
        ("check_network", {"ports": [502, True]}, "ports[1]"),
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
        "url": "http://127.0.0.1/",
        "external_ip": "127.0.0.1",
        "interval": 0.5,
    }
    by_type = {"string": "7", "integer": 7, "number": 7, "boolean": True}

    def read(tool, arguments):
        command, words = cli, command_line(tool, arguments)
        while hasattr(command, "commands"):
            command = command.commands[words.pop(0)]
        return command.parse(words, Context(command, tool.name))[0]

    for tool in TOOLS.values():
        needed = {a.name: "http://127.0.0.2" for a in tool.args if a.required}
        if tool.name == "ping_host":
            needed = {"host": "127.0.0.1"}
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
        ("2024-11-05", "2024-11-05"),
        ("2025-03-26", "2024-11-05"),  # not served: it asks for batches
        ("2024-10-07", "2025-11-25"),
        ("2026-07-28", "2025-11-25"),
        (7, "2025-11-25"),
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
        "check_url",
        "scan_network",
        "ping_host",
        "soak_devices",
        "compare_snapshot",
    ]
    for tool in listed:
        assert tool["description"] and tool["title"]
        assert tool["annotations"] == {
            "readOnlyHint": tool["name"] != "check_url",  # a GET can change things
            "destructiveHint": False,
            "openWorldHint": True,
        }
        assert tool["inputSchema"]["type"] == "object"
        assert tool["inputSchema"]["additionalProperties"] is False
        assert all(p["description"] for p in tool["inputSchema"]["properties"].values())
    assert by_name["ping_host"]["inputSchema"]["required"] == ["host"]
    assert by_name["soak_devices"]["inputSchema"]["properties"]["duration"] == {
        "type": "number",
        "minimum": 1,
        "maximum": 600,
        "default": 30,
        "description": TOOLS["soak_devices"].args[2].description,
    }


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
    arguments = {"targets": ["127.0.0.1:1"], "count": 1}
    answer = _run(shared, "fault", "check_network", arguments)
    assert answer.is_error is False and "Result: Problem" in answer.text
    assert answer.notes == []
    answer = _run(shared, "url", "check_url", {"url": "http://127.0.0.1:1/"})
    assert answer.is_error is False and "refused" in answer.text


def test_what_a_command_did_not_use_reaches_the_agent(shared, tmp_path):
    ledger = tmp_path / "devices.csv"
    ledger.write_text("name,host,switch port\nPLC1,127.0.0.1,3\n")
    arguments = {"device_files": [str(ledger)], "count": 1}
    answer = _run(shared, "unread column", "check_network", arguments)
    assert answer.is_error is False and "PLC1" in answer.text
    (note,) = answer.notes
    assert "'switch port' is not read as TCP ports" in note


def test_a_snapshot_shows_what_changed(agent, tmp_path):
    a = agent(env={**os.environ, "HOME": str(tmp_path), "NETDIAG_LANG": "en"})
    answer = _run(a, 1, "compare_snapshot", {})
    assert answer.is_error is True and "netdiag snapshot save default" in answer.text
    folder = tmp_path / ".netdiag" / "snapshots"
    folder.mkdir(parents=True)
    saved = {"version": 2, "captured_at": "2027-01-01 08:00:00", "sources": {}}
    (folder / "monday.json").write_text(json.dumps(saved))
    answer = _run(a, 2, "compare_snapshot", {"name": "monday"})
    assert answer.is_error is False and "'monday'" in answer.text


@pytest.mark.parametrize(
    "tool, arguments, said",
    [
        ("ping_host", {"host": "127.0.0.1", "count": 0}, "'count'"),  # the server
        ("ping_host", {"host": "name.invalid"}, "name.invalid"),  # the command
        ("check_url", {"url": "ftp://127.0.0.1/"}, "ftp://"),
        ("scan_network", {"networks": ["--help"]}, "--help"),
        ("soak_devices", {}, "give devices"),
        ("check_network", {"device_files": ["-h"]}, "'-h'"),
    ],
)
def test_a_call_that_cannot_run_is_an_error_the_agent_can_read(
    shared, tool, arguments, said
):
    answer = _run(shared, f"bad {tool} {said}", tool, arguments)
    assert answer.is_error is True
    assert said in answer.text and "Traceback" not in answer.text
    assert "Usage:" not in answer.text


def test_japanese_text_arrives_intact(agent):
    a = agent(
        *["-m", "netdiag", "--lang", "ja", "mcp"],
        env={**os.environ, "PYTHONIOENCODING": "latin-1"},
    )
    answer = _run(
        a,
        "日本語",
        "check_network",
        {"targets": ["プレス1=127.0.0.1"], "count": 1},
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
    run = tmp_path / "run"
    run.write_text("#!/bin/sh\n" + script)
    run.chmod(0o755)
    a = agent("-c", _WITH, f"run={run}")
    answer = _run(a, 1, "scan_network", {})
    assert answer.is_error is True and answer.text.startswith(said)


def test_the_folder_of_the_agent_cannot_replace_netdiag(agent, tmp_path):
    (tmp_path / "netdiag.py").write_text("raise SystemExit('planted')")
    a = agent("-P", "-m", "netdiag", "mcp", cwd=tmp_path)
    answer = _run(a, 1, "ping_host", {"host": "127.0.0.1", "count": 1})
    assert answer.is_error is False and "127.0.0.1" in answer.text


def test_a_plugin_that_prints_does_not_disturb_the_messages(agent, tmp_path):
    (tmp_path / "noisy.py").write_text("print('hello from a plugin', flush=True)")
    info = tmp_path / "noisy-1.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: noisy\nVersion: 1\n")
    (info / "entry_points.txt").write_text("[netdiag.probes]\nnoisy = noisy\n")
    a = agent(env={**os.environ, "PYTHONPATH": str(tmp_path)})
    assert a.request(1, "ping")["result"] == {}
    assert a.end() == (0, "hello from a plugin\n")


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
    a = agent()
    pid = a.start_soak("running", "CANCELLED", progressToken="running")
    endless = {"targets": ["127.0.0.1"], "duration": 300}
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
    arguments = {"targets": ["127.0.0.1"], "duration": 1}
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


@pytest.mark.parametrize("how", ["eof", "stdout", "SIGTERM", "SIGHUP", "SIGKILL"])
def test_the_run_ends_with_the_server(agent, how):
    a = agent()
    pid = a.start_soak(1, f"ENDED-BY-{how}")
    a.request("serving", "ping")
    ended = 0
    if how == "eof":
        a.process.stdin.close()
    elif how == "stdout":
        a.hang_up = True
        a.send("ping", id="the last message")
    else:
        ended = -getattr(signal, how)
        a.process.send_signal(-ended)
    assert a.wait_for_end() == (ended, "")
    _wait_until_gone(pid)


def test_ctrl_c_ends_the_server_and_its_run(agent):
    a = agent()
    pid = a.start_soak(1, "CTRL-C", progressToken=1)
    a.process.send_signal(signal.SIGINT)
    assert a.wait_for_end() == (130, "\nInterrupted.\n")
    _wait_until_gone(pid)


# The process of a call, with a stand-in for the command.
_RUN = """
import os, signal, subprocess, sys, time
import netdiag.cli
from netdiag.mcp import _run

def command(args, prog):
    print("started", flush=True)
    {command}

netdiag.cli.main = command
_run.GRACE, _run._AGAIN = {grace}, 0.1
_run.main()
"""
_IGNORES_CTRL_C = """
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    time.sleep(300)
"""
_LEAVES_ONE_BEHIND = """
    subprocess.Popen(["/bin/sh", "-c", "trap '' INT; sleep 300"])
    time.sleep(300)
"""
_MISSES_THE_FIRST = """
    try:
        time.sleep(300)
    except KeyboardInterrupt:
        time.sleep(300)
"""


@pytest.mark.parametrize(
    "command, grace",
    [
        ("time.sleep(300)", 600),
        (_IGNORES_CTRL_C, 0.3),
        (_LEAVES_ONE_BEHIND, 600),
        (_MISSES_THE_FIRST, 600),
    ],
    ids=["ctrl-c", "ignored", "left behind", "missed"],
)
def test_nothing_is_left_of_a_call_when_the_server_lets_go(command, grace):
    with subprocess.Popen(
        [sys.executable, "-c", _RUN.format(command=command.strip(), grace=grace)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        # As in a shell script that starts its agent in the background.
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_IGN),
    ) as process:
        try:
            assert process.stdout.readline() == b"started\n"
            process.stdin.close()
            process.wait(PATIENCE)
            _wait_until_gone(process.pid)
        finally:
            if process.returncode is None:
                os.killpg(process.pid, signal.SIGKILL)


def test_a_command_reads_nothing_from_the_server():
    script = _RUN.format(command="print(sys.stdin.read() == '')", grace=600)
    with subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
    ) as process:
        assert process.stdout.read() == b"started\nTrue\n"
        assert process.wait(PATIENCE) == 0


def test_a_client_that_stops_reading_does_not_keep_the_server(agent):
    a = agent()
    a.request("serving", "ping")
    with a._news:  # the listener stops at its next message
        for id in range(100, 140):
            a.send("tools/list", id=id)
        select.select([a.process.stdout], [], [], PATIENCE)
        a.process.stdin.close()
        assert a.process.wait(PATIENCE) == 0
    a.hear_out()
    # The pipe was full in the middle of a message. Nothing follows that one.
    (cut_off,) = a.garbage
    assert cut_off.startswith(b'{"jsonrpc"') and not cut_off.endswith(b"\n")
    a.garbage.clear()


def test_a_client_that_reads_slowly_loses_nothing(agent):
    reader, writer = os.pipe()
    os.set_blocking(writer, False)
    a = agent(stdout=writer)
    os.close(writer)
    for id in range(40):
        a.send("tools/list", id=id)
    time.sleep(0.5)
    with open(reader, "rb") as answers:
        assert [json.loads(answers.readline())["id"] for _ in range(40)] == [*range(40)]


def test_a_person_at_a_terminal_is_told_what_this_is(agent):
    terminal, side = os.openpty()
    a = agent(stdin=side)
    os.close(side)
    assert b"An AI agent starts this" in a.process.stderr.readline()
    os.close(terminal)
    assert a.wait_for_end()[0] == 0
