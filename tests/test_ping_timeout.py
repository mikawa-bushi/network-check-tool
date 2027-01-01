"""``--timeout`` means the same however netdiag pings: an answer that takes
longer than that is a lost request."""

import socket
import threading
import types

import pytest

from netdiag.core import CheckResult
from netdiag.core.util import CommandResult
from netdiag.diagnosis.engine import Diagnosis
from netdiag.diagnosis.scope import Seen
from netdiag.i18n import set_language
from netdiag.inventory import Device
from netdiag.measure import PingStats
from netdiag.measure import icmp as icmpmod
from netdiag.probes._common import ping_summary
from netdiag.runner import DeviceReport, run_check

HOST = "192.0.2.10"
LATE = "late reply (after timeout)"


class _DelayedEcho:
    """An ICMP socket whose peer answers every request after each of *delays*."""

    def __init__(self, delays):
        self.delays = delays
        self.ours, self.peer = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)

    def fileno(self):
        return self.ours.fileno()

    def setblocking(self, flag):
        self.ours.setblocking(flag)

    def sendto(self, packet, address):
        self.asked = address
        reply = b"\x00" + packet[1:]  # type 8 (request) becomes 0 (reply)
        for delay in self.delays:
            timer = threading.Timer(delay, self._answer, [reply])
            timer.daemon = True
            timer.start()

    def _answer(self, reply):
        try:
            self.peer.send(reply)
        except OSError:
            pass  # the run is over

    def recvfrom(self, size):
        return self.ours.recv(size), self.asked

    def close(self):
        self.ours.close()
        self.peer.close()


@pytest.fixture
def echo_after(monkeypatch):
    def use(*delays):
        fake = types.SimpleNamespace(**vars(socket))
        fake.socket = lambda *a: _DelayedEcho(delays)
        monkeypatch.setenv("NETDIAG_PING_METHOD", "socket")
        monkeypatch.setattr(icmpmod, "icmp_socket_available", lambda: True)
        monkeypatch.setattr(icmpmod, "socket", fake)

    return use


@pytest.mark.parametrize(
    "answers_after, timeout",
    [
        (0.03, 0.01),  # was waited for: every timeout was at least 50 ms
        (0.08, 0.06),  # was taken when it came before the next request was due
    ],
)
def test_socket_ping_counts_an_answer_after_the_timeout_as_lost(
    echo_after, answers_after, timeout
):
    echo_after(answers_after)
    outcomes = []
    st = icmpmod.ping_many(
        [HOST],
        count=3,
        interval=0.3,
        timeout=timeout,
        on_outcome=lambda _t, answered: outcomes.append(answered),
    )[HOST]
    assert (st.sent, st.received, st.rtts_ms) == (3, 0, [])
    assert outcomes == [False] * 3
    assert st.errors[LATE] >= 2  # the run ends before the last answer comes


def test_a_short_timeout_still_shows_two_devices_answering_for_one_ip(echo_after):
    echo_after(0.0, 0.2)  # was a late reply, not a duplicate, after 0.1 s
    st = icmpmod.ping(HOST, count=6, interval=0.1, timeout=0.03)
    assert st.duplicates >= 1


def _os_ping(monkeypatch, macos, *lines):
    text = "\n".join([f"PING {HOST} ({HOST}) 32(60) bytes of data.", *lines])
    calls = []

    def fake_run(args, timeout):
        calls.append(args)
        return CommandResult(True, 0, text + "\n", "", True)

    monkeypatch.setenv("NETDIAG_PING_METHOD", "system")
    monkeypatch.setattr(icmpmod, "have", lambda cmd: True)
    monkeypatch.setattr(icmpmod, "is_macos", lambda: macos)
    monkeypatch.setattr(icmpmod, "run", fake_run)
    return calls


def _reply(seq, ms):
    return f"40 bytes from {HOST}: icmp_seq={seq} ttl=64 time={ms} ms"


def test_os_ping_counts_an_answer_after_the_timeout_as_lost(monkeypatch):
    _os_ping(
        monkeypatch,
        False,
        _reply(1, 4.2),
        _reply(2, 20.1),
        _reply(3, 10.0),
        _reply(4, 31.0),
        "",
        f"--- {HOST} ping statistics ---",
        "5 packets transmitted, 4 received, 20% packet loss, time 800ms",
    )
    st = icmpmod.ping(HOST, count=5, timeout=0.01)
    assert (st.sent, st.received, st.rtts_ms) == (5, 2, [4.2, 10.0])
    assert st.errors == {LATE: 2}


def test_macos_ping_keeps_late_answers_in_its_count_but_netdiag_does_not(monkeypatch):
    # With -W, macOS ping does not print a late answer, yet counts it as received.
    _os_ping(
        monkeypatch,
        True,
        _reply(0, 4.2),
        "Request timeout for icmp_seq 1",
        "",
        f"--- {HOST} ping statistics ---",
        "3 packets transmitted, 2 packets received, 33.3% packet loss, "
        "1 packets out of wait time",
    )
    st = icmpmod.ping(HOST, count=3, timeout=0.01)
    assert (st.sent, st.received, st.rtts_ms) == (3, 1, [4.2])
    assert st.errors == {LATE: 1}


def test_macos_ping_is_never_told_to_wait_less_than_asked():
    def wait(timeout):
        args = icmpmod.build_ping_args(HOST, 3, timeout, 0.2, os_name="macos")
        return int(args[args.index("-W") + 1])

    assert wait(1.0) == 1000
    assert wait(0.0105) == 11  # was 10: an answer after 10.2 ms was dropped
    assert wait(0.0005) == 1  # was 0


@pytest.mark.parametrize(
    "lang, text", [("en", "2 too late"), ("ja", "時間切れ後の応答 2")]
)
def test_the_summary_tells_a_late_answer_from_no_answer(lang, text):
    st = PingStats(target=HOST, sent=3)
    set_language(lang)
    assert text not in ping_summary(st)
    st.errors[LATE] = 2
    assert text in ping_summary(st)


def test_a_device_that_answers_too_late_is_not_said_to_block_ping():
    from netdiag.probes._common import why_silent

    st = PingStats(target=HOST, sent=3)
    assert "ICMP disabled" in why_silent(st)
    st.errors[LATE] = 2
    assert "--timeout" in why_silent(st)


def test_a_device_that_answers_too_late_gets_no_advice_about_its_cable(echo_after):
    echo_after(0.03)
    cfg = {"count": 3, "interval": 0.1, "ping_timeout": 0.01}
    rep = run_check([Device(name="PLC", host="127.0.0.1")], cfg, include_host=False)
    device = rep.devices[0]
    assert device.measurement.received == 0
    cause = device.diagnosis.hypotheses[0]
    assert "later than the --timeout" in cause.summary
    assert [s for s in cause.runbook if "cabling" in s] == []
    assert "longer --timeout" in cause.runbook[0]


def test_a_routed_device_that_answers_too_late_is_not_in_another_subnet():
    # Was "subnet mismatch?", with the advice to change this PC's address.
    def sighting(errors):
        ping = PingStats(target=HOST, sent=3, errors=errors)
        results = [
            CheckResult.ok(
                "route", "", detail={"address": HOST}, code="route.via_default"
            ),
            CheckResult.fail(
                "reach", "", detail={"ping": ping.to_dict()}, code="reach.no_reply"
            ),
        ]
        diagnosis = Diagnosis(results=results, hypotheses=[], healthy=False)
        return DeviceReport(Device(name="PLC", host=HOST), diagnosis).sighting.seen

    assert sighting({}) is Seen.SILENT
    assert sighting({LATE: 2}) is Seen.LOSS
