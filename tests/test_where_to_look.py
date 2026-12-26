"""`check` compares the devices and says where to look first."""

import json

import pytest

from netdiag.core import CheckResult, Status
from netdiag.diagnosis import Diagnosis, Hypothesis
from netdiag.diagnosis.scope import Place, Seen, Sighting, scopes
from netdiag.i18n import set_language
from netdiag.inventory import Device
from netdiag.report import render_check_html, render_check_json, render_check_text
from netdiag.runner import CheckReport, DeviceReport, gateway_sighting

OK, PRESENT, LOSS, SILENT = Seen.OK, Seen.PRESENT, Seen.LOSS, Seen.SILENT
ELSEWHERE, UNPLUGGED = Seen.OTHER_SUBNET, Seen.LINK_DOWN


def _line(*seen, group="", first=1, nic="eth0", router=None, unplugged=()):
    """Devices PLC-1, PLC-2, ... of one group, with what came back from each."""
    return [
        Sighting(
            Device(f"PLC-{i}", f"192.0.2.{i}", group=group),
            what,
            f"192.0.2.{i}",
            nic,
            router,
            unplugged,
        )
        for i, what in enumerate(seen, first)
    ]


def _gateway(seen=OK, nic="eth0"):
    return Sighting(Device("gateway", "192.0.2.254"), seen, "192.0.2.254", nic)


def _look(sightings, gateway=None):
    return [s.summary for s in scopes(sightings, gateway)]


# ------------------------------------------------------------- what it says


@pytest.mark.parametrize(
    "sightings, gateway, en, ja",
    [
        (
            _line(SILENT, SILENT, SILENT, group="L1") + _line(OK, OK, first=4),
            None,
            "3 devices do not answer: check the switch, cabling or power they "
            "share (all 3 of L1; 2 others answer)",
            "3台が応答なし。共有するスイッチ・ケーブル・電源を確認"
            "（L1 の全3台。ほか2台は応答）",
        ),
        (
            _line(SILENT, SILENT, OK, group="L1"),
            None,
            "2 devices do not answer: check the switch, cabling or power they "
            "share (L1: PLC-1, PLC-2; 1 other answers)",
            "2台が応答なし。共有するスイッチ・ケーブル・電源を確認"
            "（L1: PLC-1, PLC-2。ほか1台は応答）",
        ),
        (
            _line(SILENT, SILENT),
            _gateway(),
            "2 devices do not answer: check the switch, cabling or power they "
            "share (PLC-1, PLC-2; the gateway answers)",
            "2台が応答なし。共有するスイッチ・ケーブル・電源を確認"
            "（PLC-1, PLC-2。ゲートウェイは応答）",
        ),
        (
            _line(OK, SILENT, OK),
            None,
            "PLC-2 does not answer: check its power, cable and switch port (2 "
            "others answer)",
            "PLC-2 が応答なし。この機器の電源・ケーブル・ポートを確認"
            "（ほか2台は応答）",
        ),
        (
            _line(SILENT),
            _gateway(),
            "PLC-1 does not answer: check its power, cable and switch port (the "
            "gateway answers)",
            "PLC-1 が応答なし。この機器の電源・ケーブル・ポートを確認"
            "（ゲートウェイは応答）",
        ),
        (  # what answers over Wi-Fi does not clear the cable to the line
            _line(SILENT, SILENT, group="L1") + _line(OK, first=3, nic="wlan0"),
            _gateway(nic="wlan0"),
            "none of the 2 devices on eth0 answers: check this PC's cable and IP "
            "settings, or the switch or router they all share (all 2 of L1)",
            "eth0 側の2台がどれも応答なし。このPCのケーブルとIP設定、"
            "共通のスイッチやルーターを確認（L1 の全2台）",
        ),
        (  # one subnet on two NICs: which one they are behind is not certain
            _line(SILENT, SILENT, nic=None),
            _gateway(),
            "none of the 2 devices answers: check this PC's cable and IP "
            "settings, or the switch or router they all share (PLC-1, PLC-2)",
            "2台がどれも応答なし。このPCのケーブルとIP設定、共通のスイッチやルーターを確認"
            "（PLC-1, PLC-2）",
        ),
        (
            _line(SILENT, SILENT, router="192.0.2.9") + _line(OK, first=3),
            _gateway(),
            "none of the 2 devices behind 192.0.2.9 answers: check that router "
            "and what is behind it (PLC-1, PLC-2; 1 other answers)",
            "192.0.2.9 の先の2台がどれも応答なし。このルーターとその先を確認"
            "（PLC-1, PLC-2。ほか1台は応答）",
        ),
        (
            _line(SILENT, router="192.0.2.9"),
            _gateway(),
            "PLC-1 behind 192.0.2.9 does not answer: check that router and what "
            "is behind it (the gateway answers)",
            "192.0.2.9 の先の PLC-1 が応答なし。このルーターとその先を確認"
            "（ゲートウェイは応答）",
        ),
        (
            _line(SILENT, SILENT, OK, router="192.0.2.9"),
            None,
            "2 devices do not answer: check the switch, cabling or power they "
            "share (PLC-1, PLC-2; 1 other answers)",
            "2台が応答なし。共有するスイッチ・ケーブル・電源を確認"
            "（PLC-1, PLC-2。ほか1台は応答）",
        ),
        (
            _line(UNPLUGGED, UNPLUGGED, group="L1") + _line(OK, first=3, nic="eth1"),
            None,
            "this PC's eth0 has no link: check its cable and the switch port "
            "(all 2 of L1)",
            "このPCの eth0 がリンクダウン。そのケーブルとスイッチのポートを確認"
            "（L1 の全2台）",
        ),
        (
            _line(ELSEWHERE, ELSEWHERE, group="L2") + _line(OK, first=3),
            _gateway(),
            "2 devices are in another subnet than this PC: check this PC's IP "
            "settings and gateway (all 2 of L2)",
            "2台がこのPCと別のサブネット。このPCのIP設定とゲートウェイを確認"
            "（L2 の全2台）",
        ),
        (
            _line(ELSEWHERE, nic=None),
            None,
            "PLC-1 is in another subnet than this PC: check this PC's IP settings "
            "and gateway",
            "PLC-1 がこのPCと別のサブネット。このPCのIP設定とゲートウェイを確認",
        ),
        (  # is this PC set wrongly, or is the whole line behind the gateway off?
            _line(ELSEWHERE, ELSEWHERE, group="L2", router="192.0.2.254")
            + _line(OK, first=3),
            _gateway(),
            "2 devices are in another subnet than this PC: check this PC's IP "
            "settings, the gateway and the path past it (all 2 of L2)",
            "2台がこのPCと別のサブネット。このPCのIP設定、ゲートウェイとその先の経路"
            "を確認（L2 の全2台）",
        ),
        (  # the gateway does lead to one other network
            _line(ELSEWHERE, ELSEWHERE, group="L2", router="192.0.2.254")
            + _line(OK, first=3, router="192.0.2.254"),
            _gateway(),
            "2 devices are in another subnet than this PC: check the path past "
            "the gateway, or this PC's IP settings (all 2 of L2; 1 other answers)",
            "2台がこのPCと別のサブネット。ゲートウェイから先の経路か、このPCのIP設定"
            "を確認（L2 の全2台。ほか1台は応答）",
        ),
        (  # the address of a NIC goes with its link
            _line(ELSEWHERE, ELSEWHERE, group="L2", unplugged=["eth1"]),
            _gateway(),
            "2 devices are in another subnet than this PC, and there is no link on "
            "eth1: check the cable there first, then this PC's IP settings and "
            "gateway (all 2 of L2)",
            "2台がこのPCと別のサブネットで、eth1 はリンクダウン。まずそのケーブル、"
            "次にこのPCのIP設定とゲートウェイを確認（L2 の全2台）",
        ),
        (
            _line(ELSEWHERE, router="192.0.2.254", unplugged=["eth1", "eth2"])
            + _line(OK, first=2, router="192.0.2.254"),
            _gateway(),
            "PLC-1 is in another subnet than this PC, and there is no link on eth1, "
            "eth2: check the cable there first, then the path past the gateway, or "
            "this PC's IP settings (1 other answers)",
            "PLC-1 がこのPCと別のサブネットで、eth1, eth2 はリンクダウン。"
            "まずそのケーブル、次にゲートウェイから先の経路か、このPCのIP設定を確認"
            "（ほか1台は応答）",
        ),
        (
            _line(LOSS, OK, OK),
            None,
            "PLC-1 loses packets: check its cable and switch port (2 others lose "
            "none)",
            "PLC-1 にロス。この機器のケーブル・ポートを確認（ほか2台はロスなし）",
        ),
        (
            _line(LOSS, LOSS, OK),
            None,
            "2 devices lose packets: check the switch or cabling they share "
            "(PLC-1, PLC-2; 1 other loses none)",
            "2台にロス。共有するスイッチ・ケーブルを確認"
            "（PLC-1, PLC-2。ほか1台はロスなし）",
        ),
        (
            _line(LOSS, LOSS),
            _gateway(),
            "2 devices lose packets: check the switch or cabling they share "
            "(PLC-1, PLC-2; the gateway loses none)",
            "2台にロス。共有するスイッチ・ケーブルを確認"
            "（PLC-1, PLC-2。ゲートウェイはロスなし）",
        ),
        (
            _line(LOSS, LOSS),
            _gateway(PRESENT),
            "every device on eth0 that answers ping loses packets: check this "
            "PC's cable and port, or the switch or router they all share (PLC-1, PLC-2)",
            "eth0 側の応答する機器すべてにロス。このPCのケーブルとポート、"
            "共通のスイッチやルーターを確認（PLC-1, PLC-2）",
        ),
        (
            _line(LOSS, LOSS, router="192.0.2.9") + _line(OK, OK, first=3),
            None,
            "every device behind 192.0.2.9 that answers ping loses packets: check "
            "that router and what is behind it (PLC-1, PLC-2; 2 others lose none)",
            "192.0.2.9 の先の応答する機器すべてにロス。このルーターとその先を確認"
            "（PLC-1, PLC-2。ほか2台はロスなし）",
        ),
    ],
)
def test_it_says_who_has_the_problem_and_what_to_check(sightings, gateway, en, ja):
    assert _look(sightings, gateway) == [en]
    set_language("ja")
    assert _look(sightings, gateway) == [ja]


@pytest.mark.parametrize(
    "sightings, gateway",
    [
        ([], None),
        (_line(OK, PRESENT), None),
        (_line(SILENT), None),  # nothing to compare it with
        (_line(SILENT), _gateway(nic="wlan0")),
        (_line(SILENT) + _line(OK, first=2, nic="wlan0"), None),
        (_line(SILENT, None), None),  # the other one was not measured
        (_line(LOSS, PRESENT, SILENT), _gateway(PRESENT)),  # who loses none?
    ],
)
def test_it_says_nothing_without_a_comparison(sightings, gateway):
    problems = [s.problem for s in scopes(sightings, gateway)]
    assert problems == ([SILENT] if len(sightings) == 3 else [])


def test_every_problem_has_its_own_line_and_this_pcs_link_comes_first():
    found = scopes(
        _line(LOSS, SILENT, SILENT, OK, ELSEWHERE, ELSEWHERE)
        + _line(SILENT, first=7, router="192.0.2.9")
        + _line(UNPLUGGED, first=8, nic="eth1")
        + _line(UNPLUGGED, first=9, nic="eth2")
        + _line(OK, first=10, nic="wlan0")
    )
    assert [(s.problem, s.place, s.others, s.status) for s in found] == [
        (UNPLUGGED, Place.THIS_PC, 0, Status.FAIL),
        (UNPLUGGED, Place.THIS_PC, 0, Status.FAIL),
        (SILENT, Place.SHARED, 2, Status.FAIL),  # a lossy device does answer
        (SILENT, Place.ROUTER, 2, Status.FAIL),
        (ELSEWHERE, Place.THIS_PC, 2, Status.FAIL),
        (LOSS, Place.DEVICE, 1, Status.WARN),
    ]


def test_devices_are_named_by_group():
    sightings = (
        _line(SILENT, SILENT, group="L1")
        + _line(SILENT, OK, group="L2", first=3)
        + _line(*[SILENT] * 7, first=5)
        + _line(SILENT, group="L3", first=12)
    )
    (found,) = scopes(sightings)
    assert found.who() == (
        "all 2 of L1; L2: PLC-3; PLC-5, PLC-6, PLC-7, PLC-8, PLC-9 and 2 more; "
        "L3: PLC-12"
    )
    assert found.whole_groups == ["L1"]


def test_a_group_with_an_unmeasured_device_is_not_called_whole():
    (found,) = scopes(_line(SILENT, SILENT, None, group="L1") + _line(OK, first=4))
    assert found.who() == "L1: PLC-1, PLC-2"


def test_devices_with_the_same_name_are_told_apart():
    sightings = _line(SILENT, OK, SILENT)
    sightings[1].device.name = "PLC-1"
    (found,) = scopes(sightings)
    assert found.who() == "PLC-1 (192.0.2.1), PLC-3"


@pytest.mark.parametrize("rows", [(SILENT, PRESENT), (PRESENT, SILENT)])
def test_one_row_that_answers_speaks_for_its_address(rows):
    """The same device with other ports in each row; only one has a port open."""
    again = [s._replace(address="192.0.2.1") for s in _line(*rows)]
    (found,) = scopes(again + _line(SILENT, SILENT, first=3))
    assert (found.who(), found.others) == ("PLC-3, PLC-4", 1)


# ------------------------------------------------- what counts as an answer


def _device(
    i, reach, route="route.on_link", ports=None, group="", steps=None, lost=0, **detail
):
    """A diagnosed device: the codes of its checks, and its next steps."""
    ip = f"192.0.2.{i}"
    status = {
        "reach.ok": Status.OK,
        "reach.icmp_silent_ports_ok": Status.OK,
        "reach.icmp_blocked": Status.WARN,
        "reach.no_icmp": Status.WARN,
        "reach.loss": Status.WARN,
        "reach.unmeasured": Status.UNKNOWN,
        "reach.not_evaluated": Status.SKIP,
    }.get(reach, Status.FAIL)
    path = {"address": ip, "interface": "eth0", "gateway": None}
    results = [
        CheckResult("route", Status.OK, "on-link", detail=path, code=route),
        CheckResult(
            "reach",
            status,
            reach,
            metrics={"loss_pct": 10.0 * lost},
            detail=detail,
            code=reach,
        ),
    ]
    if ports is not None:
        found = CheckResult("ports", Status.FAIL, ports, code=ports)
        found.detail = {"alive": ports != "ports.no_response"}
        results.append(found)
    causes = []
    if steps is not None:
        causes = [
            Hypothesis(
                cause="reach",
                confidence="high",
                summary=f"No device answers for {ip}",
                evidence=[detail.get("evidence", "no reply")],
                consequences=["ports"] if ports else [],
                runbook=[s.format(ip=ip) for s in steps],
                code=reach,
            )
        ]
    device = Device(f"PLC-{i}", ip, group=group)
    return DeviceReport(device, Diagnosis(results, causes, healthy=not causes))


@pytest.mark.parametrize(
    "report, seen",
    [
        (_device(1, "reach.ok"), OK),
        (_device(1, "reach.latency"), OK),
        (_device(1, "reach.duplicate_reply"), OK),
        (_device(1, "reach.ok", lost=1), PRESENT),  # within the device's limit
        (_device(1, "reach.icmp_blocked", lost=10), PRESENT),
        (_device(1, "reach.icmp_silent_ports_ok", lost=10), PRESENT),
        (_device(1, "reach.no_icmp", ports="ports.closed", lost=10), PRESENT),
        (_device(1, "reach.loss", lost=1), LOSS),
        (_device(1, "reach.no_arp", lost=10), SILENT),
        (_device(1, "reach.no_reply", lost=10), SILENT),
        (_device(1, "reach.no_icmp", ports="ports.no_response", lost=10), SILENT),
        (_device(1, "reach.not_evaluated", route="route.link_down"), UNPLUGGED),
        (_device(1, "reach.not_evaluated", route="route.no_route"), ELSEWHERE),
        (_device(1, "reach.no_reply", route="route.default_only"), ELSEWHERE),
        (_device(1, "reach.not_evaluated", route="route.dns"), None),
        (_device(1, "reach.unmeasured"), None),
        (_device(1, "reach.ok", route="route.self"), None),
        (_device(1, "reach.ok", route="route.loopback"), None),
        (DeviceReport(Device("PLC-1", "192.0.2.1"), None, "not evaluated"), None),
    ],
)
def test_what_came_back_from_a_device(report, seen):
    assert report.sighting.seen is seen


def test_the_nic_towards_a_device_is_unknown_when_two_share_its_subnet():
    assert _device(1, "reach.ok").sighting.nic == "eth0"
    assert _device(1, "reach.ok", route="route.ambiguous").sighting.nic is None


@pytest.mark.parametrize(
    "code, loss_pct, seen",
    [
        ("gateway.ok", 0.0, OK),
        ("gateway.degraded", 0.0, OK),  # slow
        ("gateway.degraded", 10.0, PRESENT),
        ("gateway.icmp_blocked", 100.0, PRESENT),
        ("gateway.unreachable_closed", 100.0, None),
        ("gateway.none_closed", None, None),
    ],
)
def test_what_came_back_from_the_gateway(code, loss_pct, seen):
    detail = {"gateway": "192.0.2.254", "interface": "eth0"}
    metrics = {} if loss_pct is None else {"loss_pct": loss_pct}
    result = CheckResult(
        "gateway", Status.OK, "", metrics=metrics, detail=detail, code=code
    )
    rep = _check_report(
        _device(1, "reach.no_arp"), _device(2, "reach.no_arp"), host=[result]
    )
    (found,) = rep.where_to_look
    assert ("the gateway answers" in found.summary) is (seen is not None)
    sighting = gateway_sighting([result])
    assert (sighting.seen if sighting else None) is seen


def _check_report(*devices, host=()):
    return CheckReport(
        host=Diagnosis(list(host), [], True),
        devices=list(devices),
        started_at=1_760_000_040.0,
        hostname="LINE-PC",
        platform="test",
        host_checked=bool(host),
    )


# --------------------------------------------------------------- the report

STEPS = ["Check the power", "Is the device really {ip}?", "ping 192.0.2.10"]


def _section(text, title):
    lines = text.splitlines()
    return lines[lines.index(title) + 1 :]


def test_the_report_says_where_to_look_under_the_verdict():
    rep = _check_report(
        _device(1, "reach.no_arp", group="L1", steps=STEPS),
        _device(2, "reach.no_arp", group="L1", steps=STEPS),
        _device(3, "reach.ok", group="L1"),
    )
    look = (
        "2 devices do not answer: check the switch, cabling or power they share "
        "(L1: PLC-1, PLC-2; 1 other answers)"
    )
    lines = render_check_text(rep, color=False, unicode=True).splitlines()
    assert lines[1:3] == [
        "✘ Result: Problem — 2 of 3 devices failing (PLC-1, PLC-2)",
        f"  → {look}",
    ]
    assert f"<p>→ {look}</p></div>" in render_check_html(rep)
    assert json.loads(render_check_json(rep))["where_to_look"] == [
        {
            "code": "devices.silent",
            "status": "fail",
            "place": "shared",
            "devices": [
                {"name": "PLC-1", "host": "192.0.2.1"},
                {"name": "PLC-2", "host": "192.0.2.2"},
            ],
            "whole_groups": [],
            "others": 1,
            "summary": look,
        }
    ]


def test_the_html_report_escapes_the_names_in_that_line():
    off = _device(1, "reach.no_arp")
    off.device.name = "<PLC>"
    page = render_check_html(_check_report(off, _device(2, "reach.ok")))
    assert "<p>→ &lt;PLC&gt; does not answer" in page


def test_a_healthy_report_has_no_such_line():
    rep = _check_report(_device(1, "reach.ok"), _device(2, "reach.ok"))
    assert "→" not in render_check_text(rep, color=False, unicode=True)
    assert "→" not in render_check_html(rep)
    assert json.loads(render_check_json(rep))["where_to_look"] == []


def test_a_device_that_was_not_evaluated_is_listed_with_the_reason():
    rep = _check_report(DeviceReport(Device("PLC-1", "192.0.2.1"), None, "no link"))
    text = render_check_text(rep, color=False, unicode=True)
    assert _section(text, "■ Diagnosis and next steps") == [
        "  — PLC-1 (192.0.2.1): no link"
    ]


def test_devices_with_the_same_cause_share_the_next_steps():
    rep = _check_report(
        _device(1, "reach.no_arp", steps=STEPS, ports="ports.not_evaluated"),
        _device(2, "reach.no_arp", steps=["Another step"]),
        _device(3, "reach.no_arp", steps=STEPS),
    )
    text = render_check_text(rep, color=False, unicode=True)
    assert _section(text, "■ Diagnosis and next steps") == [
        "  ✘ PLC-1 (192.0.2.1) — No device answers for 192.0.2.1  [confidence: high]",
        "  ✘ PLC-3 (192.0.2.3) — No device answers for 192.0.2.3  [confidence: high]",
        "      Evidence: no reply",
        "      1. Check the power",
        "      2. Is the device really <device-ip>?",
        "      3. ping 192.0.2.10",
        "      Consequently skipped/failed: ports",
        "  ✘ PLC-2 (192.0.2.2) — No device answers for 192.0.2.2  [confidence: high]",
        "      Evidence: no reply",
        "      1. Another step",
    ]


def test_a_device_alone_keeps_its_address_in_the_steps():
    rep = _check_report(_device(1, "reach.no_arp", steps=STEPS))
    text = render_check_text(rep, color=False, unicode=True)
    assert "      2. Is the device really 192.0.2.1?" in text.splitlines()


def test_each_device_keeps_the_evidence_that_only_it_has():
    rep = _check_report(
        _device(1, "reach.loss", steps=STEPS, evidence="8/10 replies"),
        _device(2, "reach.loss", steps=STEPS, evidence="9/10 replies"),
    )
    text = render_check_text(rep, color=False, unicode=True)
    assert _section(text, "■ Diagnosis and next steps")[:5] == [
        "  ✘ PLC-1 (192.0.2.1) — No device answers for 192.0.2.1  [confidence: high]",
        "      Evidence: 8/10 replies",
        "  ✘ PLC-2 (192.0.2.2) — No device answers for 192.0.2.2  [confidence: high]",
        "      Evidence: 9/10 replies",
        "      1. Check the power",
    ]


def test_the_html_report_shares_the_steps_too_and_escapes_them():
    rep = _check_report(
        _device(1, "reach.no_arp", steps=STEPS),
        _device(2, "reach.no_arp", steps=STEPS),
        _device(3, "reach.no_reply", steps=["Another step"]),
    )
    page = render_check_html(rep)
    assert page.count("<li>Check the power</li>") == 1
    assert "<li>Is the device really &lt;device-ip&gt;?</li>" in page
    assert page.count("<li>no reply</li>") == 2
    for title in (
        "1. PLC-1 (192.0.2.1) — No",
        "2. PLC-2 (192.0.2.2) — No",
        "3. PLC-3 (192.0.2.3) — No",
    ):
        assert f"<h3>{title}" in page
