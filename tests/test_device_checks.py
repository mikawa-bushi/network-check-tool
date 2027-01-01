"""`check` with devices: each verdict follows what was measured.

The network snapshot, the ping sweep and the ARP table are fakes, so each
field situation is exact. Every test is a case that used to give another
verdict or exit code.
"""

import threading
import time
from functools import partial

import pytest

from netdiag import netinfo
from netdiag import runner as runner_mod
from netdiag.core import CheckResult, InputError, Probe, Status, register
from netdiag.core.probe import _REGISTRY
from netdiag.inventory import Device
from netdiag.measure import PingStats, icmp
from netdiag.measure.tcp import PortCheck
from netdiag.netinfo.model import (
    KIND_ETHERNET,
    KIND_WIFI,
    Address,
    HostNetwork,
    Interface,
    LinkStats,
    Neighbor,
    Route,
)
from netdiag.probes import device as device_probes
from netdiag.report import render_check_text
from netdiag.report.common import Style
from netdiag.report.live import check_lines

MAC = "00:00:5e:00:53:27"


def _eth(name="eth0", ip="192.0.2.100", prefix=24, up=True, arp=True):
    return Interface(
        name=name,
        kind=KIND_ETHERNET,
        up=up,
        arp=arp,
        addresses=[Address(ip, prefix)] if ip else [],
        stats=LinkStats(rx_packets=10, tx_packets=10, rx_errors=0),
    )


def _ping(target, received, sent=10, error=None):
    return PingStats(
        target=target,
        address=target,
        sent=sent,
        received=received,
        rtts_ms=[0.4] * received,
        error=error,
    )


@pytest.fixture
def line(monkeypatch):
    """A PC on 192.0.2.0/24; tests set the replies and the ARP table."""
    state = {
        "hn": HostNetwork(interfaces=[_eth()], source="test"),
        "replies": {},
        "table": [],
        # address -> its ARP entry at each look after the pings, or a function
        "arp": {},
        "pinged": [],
    }
    monkeypatch.setattr(netinfo, "snapshot", lambda max_age=5.0: state["hn"])
    monkeypatch.setattr(netinfo, "link_stats", lambda: {})

    def neighbors():
        table = list(state["table"])
        for entry in state["arp"].values() if state["pinged"] else []:
            if callable(entry):
                table.append(entry())
            else:
                table.append(entry.pop(0) if len(entry) > 1 else entry[0])
        return table

    monkeypatch.setattr(netinfo, "neighbors", neighbors)
    monkeypatch.setattr(
        netinfo, "neighbor", lambda ip: {n.ip: n for n in neighbors()}.get(ip)
    )

    def ping_many(targets, on_outcome, count=10, **kw):
        state["pinged"].extend(targets)
        stats = {t: state["replies"].get(t, _ping(t, 0)) for t in targets}
        for t, st in stats.items():
            for k in range(st.sent):
                on_outcome(t, k < st.received)
        return stats

    monkeypatch.setattr(runner_mod, "ping_many", ping_many)
    monkeypatch.setattr(device_probes, "tcp_check_many", _ports("filtered"))
    return state


def _ports(state, after_s=0.0, checked=None):
    """A line whose ports are all in *state*, known after so many seconds.

    Every (address, port) that is checked goes into the list *checked*.
    """

    def tcp_check_many(pairs, attempts=2, **kw):
        time.sleep(after_s)
        found = {}
        for h, p in pairs:
            if checked is not None:
                checked.append((h, p))
            found[h, p] = PortCheck(host=h, port=p, attempts=attempts, state=state)
            if state == "open":
                found[h, p].times_ms = [0.4] * attempts
        return found

    return tcp_check_many


def _mute(checks):
    """Ports that never answer: a check of them ends only when it is told to."""

    def tcp_check_many(pairs, stop, **kw):
        checks.append(pairs)
        give_up = time.monotonic() + 20
        while not stop() and time.monotonic() < give_up:
            time.sleep(0.02)
        return _ports("filtered")(pairs)

    return tcp_check_many


def _check(devices, **kw):
    kw.setdefault("include_host", False)
    return runner_mod.run_check(devices, config={"internet": False}, **kw)


def _codes(report, i=0):
    return {r.name: r.code for r in report.devices[i].diagnosis.results}


# --------------------------------------------------------- verdict and exit


def test_a_device_that_could_not_be_pinged_makes_check_incomplete(line):
    line["replies"]["192.0.2.39"] = _ping("192.0.2.39", 0, sent=0, error="no ping")
    rep = _check([Device(name="PLC", host="192.0.2.39")])
    assert rep.devices[0].status == Status.UNKNOWN
    assert rep.exit_code == 3


def test_a_healthy_line_checked_without_the_host_exits_0(line):
    line["replies"]["192.0.2.39"] = _ping("192.0.2.39", 10)
    rep = _check([Device(name="PLC", host="192.0.2.39")])
    assert (rep.host_status, rep.status, rep.exit_code) == (Status.SKIP, Status.OK, 0)
    assert rep.to_dict()["host"] is None
    assert rep.to_dict()["devices"][0]["status"] == "ok"


@pytest.mark.parametrize("lang", ["en", "ja"])
def test_a_report_without_the_host_never_claims_this_pc_was_checked(line, lang):
    from netdiag.i18n import set_language
    from netdiag.report import render_check_html

    set_language(lang)
    line["replies"]["192.0.2.39"] = _ping("192.0.2.39", 10)
    rep = _check([Device(name="PLC", host="192.0.2.39")])
    text = render_check_text(rep, color=False)
    html = render_check_html(rep)
    for this_pc in ("This PC", "this PC", "このPC"):
        assert this_pc not in text and this_pc not in html
    assert "1 device(s)" in text or "機器 1台" in text


def test_nic_errors_appear_once_and_follow_only_and_skip(line, monkeypatch):
    grown = {"eth0": LinkStats(rx_packets=20, tx_packets=20, rx_errors=4)}
    monkeypatch.setattr(netinfo, "link_stats", lambda: grown)

    def rows(**kw):
        rep = runner_mod.run_check([], config={"internet": False}, **kw)
        return [r.code for r in rep.host.results if r.name == "link_errors"]

    assert rows(only=["link_errors"]) == ["link_errors.increased"]
    assert rows(only=["interface", "link_errors"]) == ["link_errors.increased"]
    assert rows(only=["interface"]) == []
    assert rows(only=["interface", "link_errors"], skip=["link_errors"]) == []


def test_reasoning_is_recorded_for_the_report(line):
    rep = runner_mod.run_check([], config={"internet": False}, only=["interface"])
    assert rep.host.reasoning
    text = render_check_text(rep, color=False, verbose=True)
    assert "Reasoning:" in text


def test_host_checks_keep_their_own_ping_count(line):
    seen = {}

    @register
    class _CountSpy(Probe):
        name = "count_spy"

        def check(self, ctx):
            seen["count"] = ctx.get("count")
            return CheckResult.ok(self.name, "ok")

    try:
        rep = runner_mod.run_check([], config={}, only=["count_spy"])
    finally:
        _REGISTRY.pop("count_spy")
    assert seen["count"] is None
    assert rep.settings["count"] >= 1


# ----------------------------------------------------------------- the run


def test_the_devices_are_checked_while_this_pc_is(line, monkeypatch):
    both = threading.Barrier(2, timeout=10)
    ping_many = runner_mod.ping_many

    def meeting_ping(targets, **kw):
        both.wait()
        return ping_many(targets, **kw)

    monkeypatch.setattr(runner_mod, "ping_many", meeting_ping)

    @register
    class _Meeting(Probe):
        name = "meeting"

        def check(self, ctx):
            both.wait()
            return CheckResult.ok(self.name, "met")

    line["replies"]["192.0.2.39"] = _ping("192.0.2.39", 10)
    try:
        rep = _check(
            [Device(name="PLC", host="192.0.2.39")],
            include_host=True,
            only=["meeting"],
        )
    finally:
        _REGISTRY.pop("meeting")
    assert (rep.host_status, rep.devices[0].status) == (Status.OK, Status.OK)


@pytest.mark.parametrize("waiting_for", ["arp", "ports"])
def test_silent_devices_are_named_early_and_hold_up_no_other(
    line, monkeypatch, waiting_for
):
    monkeypatch.setattr(device_probes, "tcp_check_many", _ports("filtered", 0.8))
    silent = [f"192.0.2.{i}" for i in range(1, runner_mod.DEVICE_WORKERS + 1)]
    for ip in silent:
        asked = Neighbor(ip, mac=MAC, state="delay")
        failed = Neighbor(ip, state="failed")
        stale = Neighbor(ip, mac=MAC, state="stale", confirmed_age=90)
        line["arp"][ip] = [asked, asked, failed] if waiting_for == "arp" else [stale]
    line["replies"]["192.0.2.99"] = _ping("192.0.2.99", 10)
    ports = [502] if waiting_for == "ports" else []
    screens = []
    rep = _check(
        [
            *(Device(name=ip, host=ip, ports=ports) for ip in silent),
            Device(name="192.0.2.99", host="192.0.2.99"),
        ],
        watch=lambda p: screens.append(check_lines(p, Style(unicode=True), 20)),
    )
    assert [
        "… 1 of 17 devices diagnosed",
        "? 16 devices do not answer ping so far (checking; 192.0.2.1, 192.0.2.2, "
        "192.0.2.3, 192.0.2.4, 192.0.2.5 and 11 more; 1 other answers)",
        *(f"? {ip} — no ping reply so far (checking)" for ip in silent),
    ] in screens
    assert [d.device.host for d in rep.devices] == [*silent, "192.0.2.99"]
    assert [d.status for d in rep.devices] == [Status.FAIL] * 16 + [Status.OK]


def test_an_unknown_check_name_is_refused_before_anything_is_measured(line):
    with pytest.raises(InputError):
        _check(
            [Device(name="PLC", host="192.0.2.39")], include_host=True, only=["nope"]
        )
    assert line["pinged"] == []


@pytest.mark.parametrize("devices, pings", [(1, 30), (40, 30), (100, 12)])
def test_duration_holds_however_many_devices_share_the_ping_rate(
    line, monkeypatch, run_cli, devices, pings
):
    # 200 pings a second in all: 100 devices get one every 0.5 s, not every 0.2 s.
    monkeypatch.setattr(icmp, "icmp_socket_available", lambda: True)
    asked = []

    def ping_many(targets, on_outcome, count, **kw):
        asked.append((len(targets), count))
        return {t: _ping(t, count, count) for t in targets}

    monkeypatch.setattr(runner_mod, "ping_many", ping_many)
    hosts = [f"192.0.2.{i}" for i in range(101, 101 + devices)]
    run_cli(["check", "--no-host", "--duration", "6", *hosts])
    assert asked == [(devices, pings)]


def test_ctrl_c_ends_a_check_and_its_pings(line, monkeypatch):
    told_to_stop = []

    def ping_many(targets, stop, **kw):
        told_to_stop.append(stop.wait(20))
        return {t: _ping(t, 0) for t in targets}

    def ctrl_c(_progress):
        raise KeyboardInterrupt

    monkeypatch.setattr(runner_mod, "ping_many", ping_many)
    began = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        _check([Device(name="PLC", host="192.0.2.39")], watch=ctrl_c)
    assert time.monotonic() - began < 2.0
    assert told_to_stop == [True]


def test_ctrl_c_does_not_wait_for_arp_or_for_a_port(line, monkeypatch):
    line["arp"]["192.0.2.39"] = [Neighbor("192.0.2.39", mac=MAC, state="delay")]
    checks = []
    monkeypatch.setattr(device_probes, "tcp_check_many", _mute(checks))

    def ctrl_c_once_silent(progress):
        if checks:
            raise KeyboardInterrupt

    began = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        _check(
            [Device(name="PLC", host="192.0.2.39", ports=[502])],
            watch=ctrl_c_once_silent,
        )
    assert time.monotonic() - began < 1.5
    assert checks == [[("192.0.2.39", 502)]]  # and none was started after that


# ------------------------------------------------------------------- route


def _with_default_gateway(line, *extra_routes):
    line["hn"].routes = [
        Route("0.0.0.0/0", gateway="192.0.2.1", interface="eth0"),
        *extra_routes,
    ]


def test_a_silent_device_only_the_default_gateway_leads_to_is_a_subnet_mismatch(
    line,
):
    _with_default_gateway(line)
    rep = _check([Device(name="PLC", host="198.51.100.39")])
    diag = rep.devices[0].diagnosis
    assert diag.primary.code == "route.default_only"
    assert "reach" in diag.primary.consequences
    assert "subnet mismatch" in diag.results_by_name()["route"].summary
    assert any("198.51.100.x/24" in s for s in diag.primary.runbook)


@pytest.mark.parametrize("answers", ["ping", "a port"])
def test_a_silent_device_is_not_in_another_subnet_when_its_neighbour_answers(
    line, monkeypatch, answers
):
    """An office PC checks a line behind its router, and one device is off."""
    _with_default_gateway(line)
    line["hn"].interfaces.append(_eth("eth1", ip=None, up=False))
    up = Device(name="PLC-0", host="198.51.100.40")
    if answers == "ping":
        line["replies"][up.host] = _ping(up.host, 10)
    else:  # the router lets no ping through
        up.ports = [502]
        monkeypatch.setattr(device_probes, "tcp_check_many", _ports("open", 0.2))
    rep = _check(
        [
            up,
            Device(name="PLC-1", host="198.51.100.41"),
            Device(name="PLC-2", host="203.0.113.41"),
        ]
    )
    assert _codes(rep, 1) == {"route": "route.via_default", "reach": "reach.no_reply"}
    assert _codes(rep, 2)["route"] == "route.default_only"  # nothing answers there
    assert [s.summary for s in rep.where_to_look] == [
        "PLC-1 does not answer: check its power, cable and switch port (1 other "
        "answers)",
        "PLC-2 is in another subnet than this PC, and there is no link on eth1: "
        "check the cable there first, then the path past the gateway, or this PC's "
        "IP settings (1 other answers)",
    ]


def test_a_routed_device_needs_a_link_on_the_nic_to_the_router(line):
    _with_default_gateway(line)
    line["hn"].interfaces = [_eth(up=False), _eth("eth1", "198.51.100.100")]
    rep = _check([Device(name="PLC", host="203.0.113.39")])
    assert _codes(rep) == {"route": "route.link_down", "reach": "reach.not_evaluated"}
    assert [s.summary for s in rep.where_to_look] == [
        "this PC's eth0 has no link: check its cable and the switch port (PLC)"
    ]


def test_devices_behind_a_nic_without_a_link_are_not_pinged(line):
    """No answer can come, and waiting for one would delay the report by 2 s."""
    _with_default_gateway(line)
    line["hn"].interfaces = [_eth(up=False), _eth("eth1", "198.51.100.100")]
    hosts = ["192.0.2.39", "203.0.113.39", "198.51.100.39"]
    rep = _check([Device(name=h, host=h) for h in hosts])
    assert [_codes(rep, i)["route"] for i in range(3)] == [
        "route.link_down",
        "route.link_down",
        "route.on_link",
    ]
    assert line["pinged"] == ["198.51.100.39"]


def test_a_nic_that_lost_its_address_with_its_link_is_named(line):
    """The cable to the line is out, and this PC is still on the office Wi-Fi."""
    wifi = _eth("wlan0", "198.51.100.100")
    wifi.kind = KIND_WIFI
    line["hn"].interfaces = [_eth(ip=None, up=False), wifi]
    line["hn"].routes = [Route("0.0.0.0/0", gateway="198.51.100.1", interface="wlan0")]
    rep = _check([Device(name="PLC", host="192.0.2.39")])
    assert [s.summary for s in rep.where_to_look] == [
        "PLC is in another subnet than this PC, and there is no link on eth0: check "
        "the cable there first, then this PC's IP settings, the gateway and the path "
        "past it"
    ]
    cause = rep.devices[0].diagnosis.primary
    assert cause.code == "route.default_only"
    assert "no link on eth0, or an IP settings mismatch" in cause.summary
    assert "check the cable first" in cause.runbook[0]


@pytest.mark.parametrize(
    "link, says",
    [
        (True, "none of the 2 devices on eth0 answers: check this PC's cable"),
        (False, "this PC's eth0 has no link: check its cable"),
    ],
)
def test_an_answer_on_another_nic_does_not_clear_the_cable_to_the_line(
    line, link, says
):
    line["hn"].interfaces = [_eth(up=link), _eth("eth1", "198.51.100.100")]
    line["replies"]["198.51.100.5"] = _ping("198.51.100.5", 10)
    rep = _check(
        [
            Device(name="PLC-1", host="192.0.2.1"),
            Device(name="PLC-2", host="192.0.2.2"),
            Device(name="Server", host="198.51.100.5"),
        ]
    )
    (look,) = rep.where_to_look
    assert look.summary.startswith(says)


def test_a_reply_from_this_pcs_own_network_says_nothing_about_the_gateway(line):
    """The mask is too long: the other half of the line seems to be elsewhere."""
    _with_default_gateway(line)
    line["hn"].interfaces[0].addresses = [Address("192.0.2.100", 25)]
    line["replies"]["192.0.2.39"] = _ping("192.0.2.39", 10)
    rep = _check(
        [
            Device(name="PLC-1", host="192.0.2.39"),
            Device(name="PLC-2", host="192.0.2.139"),
        ]
    )
    assert _codes(rep, 0)["route"] == "route.on_link"
    assert _codes(rep, 1)["route"] == "route.default_only"


def test_a_routed_device_that_answers_keeps_its_route(line):
    _with_default_gateway(line)
    line["replies"]["198.51.100.39"] = _ping("198.51.100.39", 10)
    rep = _check([Device(name="PLC", host="198.51.100.39")])
    assert _codes(rep)["route"] == "route.via_default"
    assert rep.devices[0].status == Status.OK


def test_a_device_behind_a_specific_route_is_not_blamed_on_the_subnet(line):
    _with_default_gateway(
        line, Route("198.51.100.0/24", gateway="192.0.2.254", interface="eth0")
    )
    rep = _check([Device(name="PLC", host="198.51.100.39")])
    assert _codes(rep)["route"] == "route.via_gateway"
    assert rep.devices[0].diagnosis.primary.code == "reach.no_reply"


@pytest.mark.parametrize(
    "other, ambiguous",
    [
        (_eth("eth1", "192.0.2.101", up=False), False),  # unplugged NIC
        (_eth("eth1", "192.0.0.5", prefix=16), False),  # wider overlapping subnet
        (_eth("eth1", "192.0.2.101"), True),  # the same subnet twice
    ],
)
def test_only_an_equal_up_subnet_makes_the_outgoing_nic_ambiguous(
    line, other, ambiguous
):
    line["hn"].interfaces.append(other)
    line["replies"]["192.0.2.39"] = _ping("192.0.2.39", 10)
    rep = _check([Device(name="PLC", host="192.0.2.39")])
    assert (_codes(rep)["route"] == "route.ambiguous") is ambiguous


# --------------------------------------------------------------- ARP evidence


def _arp_entry(line, confirmed_age):
    entry = Neighbor(
        "192.0.2.39", mac=MAC, state="reachable", confirmed_age=confirmed_age
    )
    line["table"] = [entry]


def test_an_arp_answer_during_the_test_shows_a_silent_device_is_present(line):
    _arp_entry(line, confirmed_age=0.5)
    rep = _check([Device(name="HMI", host="192.0.2.39")])
    assert _codes(rep)["reach"] == "reach.icmp_blocked"
    assert rep.devices[0].status == Status.WARN


@pytest.mark.parametrize("died_ago", [5.0, 20.0, 40.0])
@pytest.mark.parametrize(
    "ports, codes",
    [
        ([], {"reach": "reach.no_reply"}),
        ([502], {"reach": "reach.no_icmp", "ports": "ports.no_response"}),
    ],
)
def test_a_device_that_just_lost_power_is_not_called_present(
    line, monkeypatch, died_ago, ports, codes
):
    _arp_entry(line, confirmed_age=died_ago)
    monkeypatch.setattr(
        device_probes,
        "tcp_check_many",
        lambda pairs, **kw: {
            (h, p): PortCheck(host=h, port=p, attempts=2, state="filtered")
            for h, p in pairs
        },
    )
    rep = _check([Device(name="PLC", host="192.0.2.39", ports=ports)])
    assert {k: v for k, v in _codes(rep).items() if k != "route"} == codes
    assert (rep.devices[0].status, rep.exit_code) == (Status.FAIL, 1)


def test_an_arp_entry_being_verified_is_waited_for(line):
    line["arp"]["192.0.2.39"] = [
        Neighbor("192.0.2.39", mac=MAC, state="delay", confirmed_age=25),
        Neighbor("192.0.2.39", mac=MAC, state="probe", confirmed_age=30),
        Neighbor("192.0.2.39", mac=MAC, state="reachable", confirmed_age=0),
    ]
    rep = _check([Device(name="HMI", host="192.0.2.39")])
    assert _codes(rep)["reach"] == "reach.icmp_blocked"


@pytest.mark.parametrize(
    "state, reach, ports, status",
    [
        ("open", "reach.icmp_silent_ports_ok", "ports.ok", Status.OK),
        ("closed", "reach.icmp_blocked", "ports.closed", Status.FAIL),
    ],
)
def test_a_port_that_answers_shows_a_device_is_there_before_arp_does(
    line, monkeypatch, state, reach, ports, status
):
    checked = []
    monkeypatch.setattr(device_probes, "tcp_check_many", _ports(state, checked=checked))
    line["arp"]["192.0.2.39"] = [Neighbor("192.0.2.39", mac=MAC, state="delay")]
    began = time.monotonic()
    rep = _check([Device(name="HMI", host="192.0.2.39", ports=[5900])])
    assert time.monotonic() - began < 1.5  # ARP would have taken 8 s
    assert _codes(rep) == {"route": "route.on_link", "reach": reach, "ports": ports}
    assert rep.devices[0].status == status
    assert rep.devices[0].result("reach").detail["l2"] == "present"
    # Once: a PLC may take one connection at a time, and refuse the next.
    assert checked == [("192.0.2.39", 5900)]


def test_the_ports_of_many_silent_devices_are_tried_side_by_side(line, monkeypatch):
    monkeypatch.setattr(device_probes, "tcp_check_many", _ports("open", 0.3))
    hmis = [f"192.0.2.{i}" for i in range(1, 21)]
    for ip in hmis:
        line["arp"][ip] = [Neighbor(ip, mac=MAC, state="delay")]
    began = time.monotonic()
    rep = _check([Device(name=ip, host=ip, ports=[5900]) for ip in hmis])
    assert time.monotonic() - began < 3
    assert rep.status == Status.OK


def test_a_port_that_answers_speaks_for_every_row_with_that_address(line, monkeypatch):
    monkeypatch.setattr(device_probes, "tcp_check_many", _ports("open"))
    line["arp"]["192.0.2.39"] = [Neighbor("192.0.2.39", mac=MAC, state="delay")]
    rep = _check(
        [
            Device(name="HMI", host="192.0.2.39"),
            Device(name="HMI screen", host="192.0.2.39", ports=[5900]),
        ]
    )
    assert _codes(rep, 0)["reach"] == "reach.icmp_blocked"
    assert "it answers TCP" in rep.devices[0].result("reach").summary
    assert _codes(rep, 1)["reach"] == "reach.icmp_silent_ports_ok"


@pytest.mark.parametrize(
    "arp, codes",
    [
        (
            Neighbor("192.0.2.39", state="failed"),
            {"reach": "reach.no_arp", "ports": "ports.not_evaluated"},
        ),
        (
            Neighbor("192.0.2.39", mac=MAC, state="reachable", confirmed_age=0.0),
            {"reach": "reach.icmp_blocked", "ports": "ports.no_answer"},
        ),
    ],
)
def test_arp_still_decides_when_no_port_answers(line, monkeypatch, arp, codes):
    checked = []
    monkeypatch.setattr(
        device_probes, "tcp_check_many", _ports("filtered", checked=checked)
    )
    asked = Neighbor("192.0.2.39", mac=MAC, state="delay")
    line["arp"]["192.0.2.39"] = [asked, asked, arp]
    rep = _check([Device(name="PLC", host="192.0.2.39", ports=[502])])
    assert _codes(rep) == {"route": "route.on_link", **codes}
    assert checked == [("192.0.2.39", 502)]


def test_the_ports_of_a_device_that_arp_calls_absent_hold_nothing_up(line, monkeypatch):
    checks = []
    monkeypatch.setattr(device_probes, "tcp_check_many", _mute(checks))
    asked = Neighbor("192.0.2.39", mac=MAC, state="delay")
    line["arp"]["192.0.2.39"] = [asked, asked, Neighbor("192.0.2.39", state="failed")]
    began = time.monotonic()
    rep = _check([Device(name="PLC", host="192.0.2.39", ports=[502])])
    assert time.monotonic() - began < 3
    assert _codes(rep)["reach"] == "reach.no_arp"
    assert len(checks) == 1


def test_a_slow_port_of_a_device_that_arp_calls_present_is_waited_for(
    line, monkeypatch
):
    def tcp_check_many(pairs, stop, **kw):
        opens = time.monotonic() + 1.0
        while time.monotonic() < opens:
            if stop():
                return _ports("filtered")(pairs)
            time.sleep(0.02)
        return _ports("open")(pairs)

    monkeypatch.setattr(device_probes, "tcp_check_many", tcp_check_many)
    line["arp"]["192.0.2.39"] = [
        Neighbor("192.0.2.39", mac=MAC, state="delay"),
        Neighbor("192.0.2.39", mac=MAC, state="reachable", confirmed_age=0.0),
    ]
    rep = _check([Device(name="HMI", host="192.0.2.39", ports=[5900])])
    assert _codes(rep)["ports"] == "ports.ok"


def test_a_port_that_answers_from_another_mac_is_not_the_registered_device(
    line, monkeypatch
):
    monkeypatch.setattr(device_probes, "tcp_check_many", _ports("open"))
    line["arp"]["192.0.2.39"] = [
        Neighbor("192.0.2.39", mac=MAC, state="delay"),  # the one it replaced
        Neighbor("192.0.2.39", mac="00:00:5e:00:53:99", state="reachable"),
    ]
    rep = _check([Device(name="PLC", host="192.0.2.39", ports=[502], mac=MAC)])
    assert _codes(rep)["reach"] == "reach.mac_mismatch"


def test_a_present_device_is_not_called_dead_because_others_took_long(
    line, monkeypatch
):
    def answered_arp(ip, at):
        age = time.monotonic() - at
        if age < 0:
            return Neighbor(ip, mac=MAC, state="delay", confirmed_age=30)
        return Neighbor(ip, mac=MAC, state="reachable", confirmed_age=age)

    monkeypatch.setattr(device_probes, "tcp_check_many", _ports("filtered", 1.2))
    slow = [f"192.0.2.{i}" for i in range(1, 2 * runner_mod.DEVICE_WORKERS + 1)]
    line["replies"] = {ip: _ping(ip, 10) for ip in slow}
    now = time.monotonic()
    cameras = {"192.0.2.98": now, "192.0.2.99": now + 0.3}
    line["arp"] = {ip: partial(answered_arp, ip, at) for ip, at in cameras.items()}
    devices = [Device(name=ip, host=ip, ports=[502]) for ip in slow]
    rep = _check([*devices, *(Device(name=ip, host=ip) for ip in cameras)])
    for i in (-2, -1):
        assert _codes(rep, i)["reach"] == "reach.icmp_blocked"


def test_a_silent_device_behind_a_tunnel_is_not_called_powered_off(line):
    wg = _eth("wg0", "10.99.0.2", prefix=32, arp=False)
    line["hn"].interfaces.append(wg)
    line["hn"].routes = [Route("10.50.0.0/16", gateway=None, interface="wg0")]
    rep = _check([Device(name="PLC", host="10.50.1.10")])
    reach = rep.devices[0].diagnosis.results_by_name()["reach"]
    assert reach.code == "reach.no_reply"
    assert "ARP" not in reach.summary
    assert reach.detail["arp"] is False


def test_probes_use_the_sweep_and_never_ping_on_their_own(line, monkeypatch):
    def no_second_ping(*a, **kw):
        raise AssertionError("a device probe pinged on its own")

    monkeypatch.setattr(device_probes, "ping", no_second_ping)
    line["replies"]["127.0.0.1"] = _ping("127.0.0.1", 10)
    rep = _check([Device(name="self", host="127.0.0.1")])
    assert line["pinged"] == ["127.0.0.1"]
    assert _codes(rep)["reach"] == "reach.ok"
