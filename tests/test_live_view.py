"""What `check` and `soak` show on the terminal while they measure.

A small terminal stands in for stderr, so these tests see the screen a person
would see, not the escape codes that draw it.
"""

import io
import logging
import os
import random
import re
import time
import unicodedata

import pytest

from netdiag import netinfo
from netdiag.cli import main
from netdiag.cli._app import Progress
from netdiag.core import CheckResult, Probe, Status, register
from netdiag.core.probe import _REGISTRY
from netdiag.diagnosis import Diagnosis, Engine
from netdiag.inventory import Device
from netdiag.measure.icmp import PingStats
from netdiag.netinfo import linux
from netdiag.netinfo.model import (
    KIND_ETHERNET,
    KIND_WIFI,
    HostNetwork,
    Interface,
    Link,
    LinkStats,
)
from netdiag.report.common import Style
from netdiag.report.live import check_lines, soak_lines, where_to_look
from netdiag.runner import CheckProgress, CheckReport, DeviceReport
from netdiag.scenario.loader import Scenario, ScenarioCheck
from netdiag.scenario.run import run_scenario
from netdiag.soak import (
    DeviceTrack,
    NicWatch,
    SoakLive,
    SoakRecorder,
    group_incidents,
    request_spacing,
    run_soak,
    start_tolerance,
)

T0 = 1_760_000_040.0


class Terminal(io.StringIO):
    """A terminal *cols* by *rows* that keeps what scrolled off its top.

    Terminals differ on the *wide* classes: some draw "→" two cells wide.
    """

    encoding = "utf-8"

    def __init__(self, cols=80, rows=24, wide="WF"):
        super().__init__()
        self.size = os.terminal_size((cols, rows))
        self.wide = wide
        self.lines = [[]]
        self.row = self.col = 0

    def isatty(self):
        return True

    def fileno(self):
        return 2

    def write(self, text):
        for code, char in re.findall(r"\033\[([\d;]*[A-Za-z])|(.|\n)", text):
            if code == "K":
                del self.lines[self.row][self.col :]
            elif code == "J":
                del self.lines[self.row][self.col :]
                del self.lines[self.row + 1 :]
            elif code.endswith("A"):
                top = max(0, len(self.lines) - self.size.lines)
                self.row = max(top, self.row - int(code[:-1] or 1))
            elif char == "\r":
                self.col = 0
            elif char == "\n":
                self._next_line()
            elif char:
                cells = [char]
                if unicodedata.east_asian_width(char) in self.wide:
                    cells.append("")
                if self.col + len(cells) > self.size.columns:
                    self._next_line()
                line = self.lines[self.row]
                line += [" "] * (self.col - len(line))
                line[self.col : self.col + len(cells)] = cells
                self.col += len(cells)
        return len(text)

    def _next_line(self):
        self.row += 1
        self.col = 0
        if self.row == len(self.lines):
            self.lines.append([])

    @property
    def text(self):
        return "\n".join("".join(line).rstrip() for line in self.lines).rstrip("\n")


@pytest.fixture
def terminal(monkeypatch):
    """Make stderr a terminal of the given size."""

    def make(*args, **kw):
        t = Terminal(*args, **kw)
        monkeypatch.setenv("TERM", "xterm")
        monkeypatch.setattr("sys.stderr", t)
        monkeypatch.setattr(os, "get_terminal_size", lambda fd=2: t.size)
        monkeypatch.setattr(os, "tcgetpgrp", lambda fd: os.getpgrp())
        return t

    return make


# --------------------------------------------------------------- status lines


def test_status_lines_are_redrawn_in_place_and_leave_nothing_behind(terminal):
    t = terminal()
    t.write("$ netdiag soak\n")
    view = Progress()
    view.show(["one", "two", "three"])
    assert t.text == "$ netdiag soak\none\ntwo\nthree"
    view.show(["ONE", "2"])
    assert t.text == "$ netdiag soak\nONE\n2"
    view.done()
    assert t.text == "$ netdiag soak"


def test_a_logged_line_stays_above_the_status_lines(terminal):
    t = terminal()
    view = Progress()
    view.show(["status 1", "status 2"])
    view.log("12:00:00 PLC dropped")
    view.show(["status 3", "status 4"])
    view.log("12:00:09 PLC back")
    assert t.text == "12:00:00 PLC dropped\n12:00:09 PLC back\nstatus 3\nstatus 4"
    view.done()
    assert t.text == "12:00:00 PLC dropped\n12:00:09 PLC back"


@pytest.mark.parametrize("wide", ["WF", "WFA"])
@pytest.mark.parametrize(
    "line", ["x" * 200, "機器" * 60, "\033[31m✘\033[0m 断→" * 30, "1号機\r\nPLC\t" * 9]
)
def test_status_lines_never_wrap_or_scroll_the_screen(terminal, line, wide):
    t = terminal(cols=40, rows=6, wide=wide)
    t.write("before\n")
    view = Progress()
    for i in range(5):
        view.show([f"{i} {line}"] * 20)
    drawn = t.text.splitlines()
    assert drawn[0] == "before"
    assert len(drawn) - 1 == view.rows == 5
    assert all(row.startswith("4 ") for row in drawn[1:])
    view.done()
    assert t.text == "before"


def test_the_ctrl_c_a_terminal_prints_does_not_leave_a_line_behind(terminal):
    t = terminal(cols=40)
    view = Progress()
    view.show(["status", "x" * 200])
    t.write("^C")
    view.done()
    assert t.text == ""


def test_a_job_in_the_background_leaves_the_prompt_alone(terminal, monkeypatch):
    def in_front(yes):
        monkeypatch.setattr(os, "tcgetpgrp", lambda fd: os.getpgrp() if yes else 1)

    t = terminal()
    view = Progress()
    view.show(["status 1", "status 2"])
    in_front(False)  # Ctrl-Z and bg
    t.write("\n$ ls\n")
    view.show(["status 3"])
    assert not view.enabled
    in_front(True)  # fg
    view.show(["status 4"])
    assert t.text == "status 1\nstatus 2\n$ ls\nstatus 4"
    in_front(False)
    view.log("\nnews")
    assert t.text == "status 1\nstatus 2\n$ ls\nstatus 4\nnews"


@pytest.mark.parametrize("why", ["a file", "a dumb terminal", "a debug log", "quiet"])
def test_no_status_lines_where_they_would_be_in_the_way(terminal, monkeypatch, why):
    t = terminal()
    log = logging.getLogger("netdiag")
    if why == "a file":
        t.isatty = lambda: False
    elif why == "a dumb terminal":
        monkeypatch.setenv("TERM", "dumb")
    elif why == "a debug log":
        monkeypatch.setattr(log, "handlers", [logging.StreamHandler(t)])
    view = Progress(wanted=why != "quiet")
    view.show(["status"])
    view.log("news")
    view.done()
    assert t.text == "news"


# ----------------------------------------------------------------------- check


def _plain(rows=24):
    return Style(color=False, unicode=True), rows


def test_check_puts_what_is_wrong_first():
    p = CheckProgress(
        [Device(name=n, host=f"192.0.2.{i}") for i, n in enumerate("ABC")]
    )
    assert check_lines(p, *_plain()) == ["… checking 3 device(s)"]

    p.probe = "gateway"
    p.pinging(["192.0.2.0", "192.0.2.1", None], ["192.0.2.0", "192.0.2.1"])
    p.outcome("192.0.2.0", True)
    p.outcome("192.0.2.1", False)
    assert check_lines(p, *_plain()) == [
        "… checking gateway, 1 of 3 devices answer"
    ]  # one lost ping is not worth a line yet

    p.outcome("192.0.2.1", False)
    p.host += [
        CheckResult.ok("link", "fine"),
        CheckResult.warn("system", "very high CPU load"),
        CheckResult.fail("gateway", "no reply from 192.0.2.254"),
    ]
    status, *problems = check_lines(p, *_plain())
    assert [line[0] for line in problems] == ["✘", "⚠", "?"]
    assert "no reply from 192.0.2.254" in problems[0]
    assert "very high CPU load" in problems[1]
    assert "B (192.0.2.1) — no ping reply so far" in problems[2]

    assert len(check_lines(p, *_plain(rows=3))) == 3
    assert check_lines(p, *_plain(rows=3))[-1].strip() == "and 2 more"


def _pinged(answered, groups=""):
    """A check whose devices A, B, C ... have (answered, lost) so many pings."""
    hosts = [f"192.0.2.{i}" for i in range(1, len(answered) + 1)]
    names = [chr(ord("A") + i) for i in range(len(hosts))]
    groups = groups or " " * len(hosts)
    p = CheckProgress(
        [
            Device(name=n, host=h, group=g.strip())
            for n, h, g in zip(names, hosts, groups)
        ]
    )
    pinged = [h for h, got in zip(hosts, answered) if got is not None]
    p.pinging([h if h in pinged else None for h in hosts], pinged)
    for h, got in zip(hosts, answered):
        for ok, times in zip((True, False), got or (0, 0)):
            for _ in range(times):
                p.outcome(h, ok)
    return p


def _diagnosed(p, i, code, status):
    path = {"address": p.addresses[i], "interface": "eth0"}
    results = [
        CheckResult.ok("route", "on-link", detail=path),
        CheckResult("reach", status, code, code=code),
    ]
    found = Engine().diagnose(results)
    p.reports[i] = DeviceReport(p.devices[i], found)


@pytest.mark.parametrize(
    "answered, groups, says",
    [
        (
            [(0, 2), (0, 3), (2, 0)],
            "11 ",
            "2 devices do not answer ping so far (checking; all 2 of 1; 1 "
            "other answers)",
        ),
        ([(0, 2), (0, 2)], "", "none of the 2 devices answers ping so far (checking)"),
        ([(0, 2), (0, 2), (0, 1), (2, 0)], "", None),  # C may still answer
        ([(0, 2), (2, 0), (2, 0)], "", None),  # the line about A says it
        (
            [(0, 2), (0, 2), None, (1, 0)],  # C has no address
            "111 ",
            "2 devices do not answer ping so far (checking; 1: A, B; 1 other "
            "answers)",
        ),
    ],
)
def test_check_soon_says_what_the_silent_devices_share(answered, groups, says):
    problems = check_lines(_pinged(answered, groups), *_plain())[1:]
    first = [line for line in problems if not re.match(r"\? [A-Z] \(", line)]
    assert first == ([f"? {says}"] if says else [])
    assert problems[: len(first)] == first


def test_check_says_what_to_check_only_once_every_device_is_diagnosed():
    p = _pinged([(0, 10), (0, 10), (10, 0)])
    _diagnosed(p, 0, "reach.no_arp", Status.FAIL)
    _diagnosed(p, 2, "reach.ok", Status.OK)
    # A is off for sure, but B may only ignore ping.
    assert "check the switch" not in "\n".join(check_lines(p, *_plain()))
    _diagnosed(p, 1, "reach.no_arp", Status.FAIL)
    assert check_lines(p, *_plain())[1] == (
        "✘ 2 devices do not answer: check the switch, cabling or power they "
        "share (A, B; 1 other answers)"
    )


def test_check_shows_problems_while_it_runs_and_only_the_report_after(
    terminal, monkeypatch
):
    t = terminal()
    screens = []

    def run_check(devices, watch, **kw):
        progress = CheckProgress(devices)
        progress.probe = "gateway"
        watch(progress)
        screens.append(t.text)
        progress.host.append(CheckResult.fail("link", "the cable is out"))
        watch(progress)
        screens.append(t.text)
        host = Diagnosis(results=progress.host, hypotheses=[], healthy=False)
        return CheckReport(host=host, devices=[])

    monkeypatch.setattr("netdiag.runner.run_check", run_check)
    with pytest.raises(SystemExit):
        main(["check"])
    assert screens[0] == "… checking gateway"
    assert screens[1].startswith("… checking gateway\n✘ This PC — ")
    assert "the cable is out" in screens[1]
    assert t.text == ""


def test_a_scenario_keeps_its_problems_on_the_screen_until_the_end(monkeypatch):
    results = iter(["the cable is out", "no answer from ntp", "too slow"])

    @register
    class _Thrice(Probe):
        name = "thrice"

        def check(self, ctx):
            return CheckResult.fail(self.name, next(results))

    screens = []
    checks = [ScenarioCheck("thrice")] * 3
    monkeypatch.setattr(netinfo, "snapshot", lambda max_age=5.0: HostNetwork())
    try:
        run_scenario(
            Scenario("line 1", "", checks),
            {},
            watch=lambda p: screens.append("\n".join(check_lines(p, *_plain()))),
        )
    finally:
        _REGISTRY.pop("thrice")
    before_the_third = screens[-1]
    assert "checking thrice" in before_the_third
    assert "the cable is out" in before_the_third
    assert "no answer from ntp" in before_the_third


# ------------------------------------------------------------------------ soak


def _soak(devices, now, interval=0.5, pauses={}, min_lost=2):
    """A soak at *now* seconds, knowing what a real one would know by then.

    *devices* maps a name to its drops, ``[(from, to), ...]``. A reply is known
    at once and a loss a second after the request. *pauses* maps a name to a
    stretch without requests, such as the one after a system ``ping`` has lost
    its last.
    """
    tracks = [
        DeviceTrack(Device(name=n, host=h, group=n[:3]), h, 60.0)
        for n, h in ((n, f"192.0.2.{i + 1}") for i, n in enumerate(devices))
    ]
    places = []

    def on_event(kind, data):
        if kind == "outage_start":
            live.drop(data["track"], data["outage"])

    rec = SoakRecorder(tracks, 1.0, min_lost, on_event, interval=interval)
    live = SoakLive(tracks, rec.heard, interval, T0, T0 + 3600)
    news = []  # (when it is known, address, sent at, RTT)
    for t, (name, drops) in zip(tracks, devices.items()):
        quiet = pauses.get(name, (0, 0))
        for k in range(int(now / interval) + 1):
            at = k * interval
            if quiet[0] <= at < quiet[1]:
                continue
            lost = any(a <= at < b for a, b in drops)
            news.append((at + lost, t.address, at, None if lost else 0.4))
    news.sort(key=lambda n: n[0])
    for tick in range(int(now * 4) + 1):
        live.now = T0 + tick / 4
        while news and news[0][0] <= tick / 4:
            _known, address, at, rtt = news.pop(0)
            rec.feed(address, T0 + at, rtt)
        rec.drain(live.now - rec.window)
        places += live.locate(live.now - rec.window)
    return live, places


def _screen(live, rows=24):
    return "\n".join(soak_lines(live, *_plain(rows)))


def test_soak_shows_a_drop_within_seconds_and_then_where_to_look():
    line = {"PLC-1": [(10, 60)], "PLC-2": [], "HMI": []}
    healthy = _screen(_soak(line, 9.5)[0])
    assert "Measuring 9.5s / 1h00m  3 of 3 answering" in healthy
    assert re.search(r"✔  PLC-1  192.0.2.1  0.40ms +0% +—", healthy)

    silent = _screen(_soak(line, 11.5)[0])
    assert re.search(r"\?  PLC-1 .* waiting 2.0s", silent)

    down = _screen(_soak(line, 12.25)[0])
    assert re.search(r"✘  PLC-1 .* down 2.2s .* 1 \(last \d\d:\d\d:\d\d\)", down)
    assert "2 of 3 answering, 1 not answering" in down
    assert "check its cable" not in down  # others may still turn out to be down

    placed = _screen(_soak(line, 13.5)[0])
    assert "✘ only PLC-1 dropped: check its cable, switch port and power" in placed


def test_soak_shows_a_device_as_back_with_its_first_reply():
    line = {"PLC-1": [(10, 20)], "PLC-2": []}
    assert "only PLC-1 dropped" in _screen(_soak(line, 19.75)[0])
    back = _screen(_soak(line, 20.0)[0])
    assert "2 of 2 answering" in back and "dropped" not in back


def test_a_slow_device_that_answers_every_request_is_answering():
    live, _places = _soak({"FAR": [], "PLC": []}, 9.0)
    live.heard["192.0.2.1"] = (T0 + 7.1, 1900.0)  # its reply has just arrived
    assert "2 of 2 answering" in _screen(live)
    live.heard["192.0.2.1"] = (T0 + 7.1, 100.0)
    assert "1 of 2 answering" in _screen(live)


@pytest.mark.parametrize(
    "devices, says",
    [
        (
            {"PLC-1": [(10, 60)], "PLC-2": [(10, 60)], "HMI": [(10, 60)]},
            "all devices dropped together: check this PC's cable and port",
        ),
        (
            {"HMI": [], "PLC-2": [(10.5, 60)], "PLC-1": [(10, 60)], "CAM": []},
            "2 devices dropped together: check the switch, cabling or power "
            "they share (PLC: PLC-2, PLC-1)",
        ),
        (
            {"PLC-1": [(10, 60)]},
            "PLC-1 dropped, and no other device was answering",
        ),
        (
            {"PLC-1": [(0, 60)], "HMI": []},
            "no reply since the start: PLC-1; netdiag check 192.0.2.1 tells why",
        ),
        (
            {"PLC-1": [(0, 60)], "HMI": [(0, 60)]},
            "no device answers: check this PC's cable and IP settings",
        ),
        (
            {**{f"PLC-{i}": [(0, 60)] for i in range(1, 5)}, "HMI": []},
            "no reply since the start: PLC-1, PLC-2, PLC-3, PLC-4; "
            "netdiag check <address> tells why",
        ),
    ],
)
def test_where_to_look_follows_which_devices_dropped(devices, says):
    live, places = _soak(devices, 16.0)
    assert len(places) == 1
    assert where_to_look(places[0], live).startswith(says)
    assert says in _screen(live)


def test_devices_silent_from_the_start_are_listed_until_they_answer():
    line = {"PLC-1": [], "HMI": [(0, 60)], "CAM": [(0, 12)]}
    assert "no reply since the start: HMI, CAM;" in _screen(_soak(line, 10.0)[0])
    assert "no reply since the start: HMI;" in _screen(_soak(line, 15.0)[0])


def test_a_silent_device_does_not_hide_the_drop_of_another():
    line = {"CAM": [(0, 60)], "PLC": [(0.5, 60)], "HMI": []}
    screen = _screen(_soak(line, 10.0)[0])
    assert "no reply since the start: CAM; netdiag check 192.0.2.1" in screen
    assert "only PLC dropped: check its cable, switch port and power" in screen


@pytest.mark.parametrize(
    "drops, says",
    [
        (
            {"PLC-1": 60, "PLC-2": 20, "HMI": 20},
            "PLC-1 has not come back: check its cable, switch port and power",
        ),
        (
            {"PLC-1": 60, "PLC-2": 60, "HMI": 20},
            "2 devices have not come back: check the switch, cabling or power "
            "they share (PLC: PLC-1, PLC-2)",
        ),
    ],
)
def test_once_some_devices_are_back_it_is_about_the_others(drops, says):
    line = {name: [(10, end)] for name, end in drops.items()}
    together = "all devices dropped together"
    assert together in _screen(_soak(line, 19.75)[0])
    screen = _screen(_soak(line, 21.0)[0])
    assert f"✘ {says}\n" in screen and together not in screen

    line["HMI"] += [(30, 60)]  # a drop of its own, much later
    screen = _screen(_soak(line, 40.0)[0])
    assert f"✘ {says}\n" in screen and "HMI dropped" in screen


def test_a_reply_may_arrive_at_any_moment_while_the_screen_is_made():
    class Heard(dict):  # filled by the pinging thread
        looks = 0

        def get(self, address):
            self.looks += 1
            back = self.looks > replied_after
            return (T0 + 19.9, 0.4) if back else super().get(address)

    for replied_after in range(8):
        live, _places = _soak({"A": [(10, 60)], "B": [(10, 60)], "C": []}, 20.0)
        live.heard = Heard(live.heard)
        assert "of 3 answering" in _screen(live)


def test_the_place_is_known_at_once_when_every_device_is_down():
    live, places = _soak({"A": [(10, 60)], "B": [(10, 60)]}, 12.0)
    assert [len(t.outages) for t in live.tracks] == [1, 1]
    assert [p.kind for p in places] == ["all"]


@pytest.mark.parametrize(
    "drops, min_lost",
    [([(10, 10.5), (10.75, 60)], 2), ([(10, 10.75), (11, 60)], 3)],
)
@pytest.mark.parametrize("others, kind", [({}, "unlocated"), ({"B": []}, "single")])
def test_a_device_that_is_back_for_a_moment_is_named_once(
    drops, min_lost, others, kind
):
    live, places = _soak({"A": drops, **others}, 16.0, 0.25, min_lost=min_lost)
    assert len(live.tracks[0].outages) == 2
    assert [(p.kind, p.devices) for p in places] == [(kind, ["A"])]
    assert "A dropped" in _screen(live)


def test_the_place_waits_for_a_device_whose_pinger_paused():
    line = {"A": [(10, 60)], "B": [(10, 60)], "C": []}
    paused = {"B": (10.5, 14)}  # one request lost, and the next 4 s later
    assert _soak(line, 15.0, pauses=paused)[1] == []
    (place,) = _soak(line, 16.0, pauses=paused)[1]
    assert (place.kind, place.devices) == ("some", ["A", "B"])


def test_the_place_waits_until_every_loss_is_a_drop_or_is_not():
    line = {"A": [(10, 60)], "B": [(10.75, 60)], "C": [(10.75, 11.75)], "D": []}
    _live, (place,) = _soak(line, 16.0, interval=0.25, min_lost=6)
    assert (place.kind, place.devices) == ("some", ["A", "B"])


def test_the_place_does_not_wait_for_a_device_that_is_not_measured():
    line = {"A": [(10, 60)], "B": [], "C": []}
    (place,) = _soak(line, 18.0, pauses={"C": (9, 60)})[1]
    assert (place.kind, place.devices) == ("single", ["A"])


def test_the_place_is_known_as_fast_after_the_pc_has_slept():
    line = {"A": [(630, 700)], "B": [(631.5, 700)], "C": []}
    asleep = {name: (20, 620) for name in line}
    live, places = _soak(line, 636.0, pauses=asleep)
    tolerance = start_tolerance(request_spacing(live.tracks, live.interval))
    report = group_incidents(live.tracks, live.now, tolerance)
    for found in (places, report):
        assert [(i.kind, i.devices) for i in found] == [
            ("single", ["A"]),
            ("single", ["B"]),
        ]


def test_the_place_named_while_measuring_is_the_one_in_the_report():
    rng = random.Random(7)
    for _ in range(40):
        line = {f"PLC-{i}": [] for i in range(rng.randint(1, 6))}
        for at in range(5, 100, 12):
            for name in rng.sample(list(line), rng.randint(0, len(line))):
                start = at + rng.choice([0, 0, 0.5, 3])
                if rng.random() < 0.3:  # back for a moment
                    line[name].append((start, start + 0.5))
                    start += 0.75
                line[name].append((start, start + rng.choice([0.5, 1, 4, 6])))
        pauses = {name: (p := rng.uniform(5, 100), p + 3) for name in line}
        live, places = _soak(line, 115.0, interval=0.25, pauses=pauses)
        report = group_incidents(live.tracks, live.now, start_tolerance(0.25))
        assert len(report) > 1
        assert [(i.start, i.kind, sorted(i.devices)) for i in places] == [
            (i.start, i.kind, sorted(i.devices)) for i in report
        ]


@pytest.mark.parametrize("rows", [6, 10, 15])
def test_a_small_screen_shows_the_devices_with_problems(rows):
    line = {f"DEV-{i:02d}": [] for i in range(30)}
    line["DEV-27"] = [(10, 60)]
    line["DEV-29"] = [(4, 8)]
    lines = soak_lines(_soak(line, 20.0)[0], *_plain(rows))
    assert len(lines) == rows
    devices = [s.split()[1] for s in lines if re.match(r".  DEV-", s)]
    assert devices[:2] == ["DEV-27", "DEV-29"] and len(devices) == rows - 4
    assert lines[-1].strip() == f"and {30 - len(devices)} more"


def test_many_drops_leave_room_for_the_devices():
    line = {f"PLC-{i}": [(10 + 3 * i, 200)] for i in range(12)}
    live, places = _soak({**line, "HMI": []}, 60.0)
    assert len(places) == 12
    lines = soak_lines(live, *_plain(rows=18))
    assert len(lines) == 18
    assert [s.split()[1] for s in lines if s.startswith("✘ only")] == ["only"] * 5
    assert "  and 7 more" in lines
    assert sum(s.startswith("✘  PLC-") for s in lines) == 9


def test_soak_screen_in_japanese(ja):
    line = {"PLC-1": [(10, 60)], "PLC-2": []}
    screen = _screen(_soak(line, 16.0)[0])
    assert "2台中 1台が応答・1台が応答なし" in screen
    assert "PLC-1 だけが断。この機器のケーブル・ポート・電源を確認" in screen
    assert re.search(r"✘  PLC-1 .* 断 6.0秒 .* 1回（最後 \d\d:\d\d:\d\d）", screen)


# ------------------------------------------------------- this PC's own link


UP, OUT = True, False
GONE = None  # a USB adapter that is not plugged in


def _looks(first, *looks):
    """(link drops, is it down) after each look at a NIC's (link, times lost)."""
    links = [
        {"eth0": Link(*at), "lo": Link(UP, 0)} if at else {"lo": Link(UP, 0)}
        for at in (first, *looks)
    ]
    watch = NicWatch(["eth0"], links[0], {})
    out = []
    for link in links[1:]:
        drops = sum(e.link_drops for e in watch.link_drops(link, T0))
        out.append((drops, watch.down == {"eth0"}))
    return out


def test_a_link_drop_counts_once_however_long_it_lasts():
    assert _looks((UP, 34), (UP, 34), (OUT, 35), (OUT, 35), (UP, 35), (OUT, 36)) == [
        (0, False),
        (1, True),  # the cable is out
        (0, True),
        (0, False),  # and back in
        (1, True),
    ]


def test_link_drops_that_are_over_by_the_next_look_count():
    assert _looks((UP, 34), (UP, 35), (OUT, 38)) == [(1, False), (3, True)]


def test_plugging_a_cable_in_is_not_a_link_drop():
    assert _looks((OUT, 1), (OUT, 1), (UP, 1), (OUT, 2)) == [
        (0, False),
        (0, False),
        (1, True),
    ]


def test_a_usb_adapter_that_is_pulled_out_lost_its_link_until_it_is_back():
    assert _looks((UP, 1), GONE, GONE, (OUT, 1), (UP, 1), (OUT, 2)) == [
        (1, True),
        (0, True),
        (0, True),  # plugged in again, no link yet
        (0, False),
        (1, True),
    ]
    assert _looks((UP, 5), (OUT, 1), (UP, 1)) == [(1, True), (0, False)]


def test_a_look_that_could_not_be_taken_says_nothing():
    watch = NicWatch(["eth0"], {"eth0": Link(UP, 1)}, {})
    assert watch.link_drops({}, T0) == []
    assert [e.link_drops for e in watch.link_drops({"eth0": Link(UP, 2)}, T0)] == [1]


def test_errors_in_the_minute_of_a_link_drop_belong_to_the_drop():
    def errors(n):
        return {"eth0": LinkStats(rx_errors=n)}

    watch = NicWatch(["eth0"], {"eth0": Link(UP, 0)}, errors(0))
    (drop,) = watch.link_drops({"eth0": Link(OUT, 1)}, T0 + 10)
    assert watch.errors(errors(5), T0 + 60) == []
    assert (drop.link_drops, drop.errors) == (1, 5)
    (noise,) = watch.errors(errors(7), T0 + 120)
    assert (noise.link_drops, noise.errors) == (0, 2)


@pytest.mark.parametrize(
    "files, link",
    [
        ({"carrier": "1", "carrier_down_count": "3"}, Link(UP, 3)),
        ({"carrier": "0", "carrier_down_count": "4"}, Link(OUT, 4)),
        ({"carrier_down_count": "4"}, Link(OUT, 4)),  # switched off
        ({"carrier": "0", "carrier_changes": "5"}, Link(OUT, 3)),  # Linux 3.x
        ({"carrier": "1", "carrier_changes": "6"}, Link(UP, 3)),
    ],
)
def test_links_are_read_from_sysfs(tmp_path, monkeypatch, files, link):
    (tmp_path / "eth0").mkdir()
    for name, text in files.items():
        (tmp_path / "eth0" / name).write_text(text)
    monkeypatch.setattr(linux, "SYS_NET", tmp_path)
    assert linux.links() == {"eth0": link}


# ----------------------------------------------------------------- whole runs


@pytest.fixture
def pulled_cable(monkeypatch):
    """This PC's cable is out from 0.3 s to 1.3 s after the first request."""
    began = []

    def out():
        return bool(began) and 0.3 <= time.time() - began[0] < 1.3

    def stream(targets, on_sample, stop, interval, timeout, **kw):
        began.append(time.time())
        while not stop.wait(0.01):
            for t in targets:
                on_sample(t, time.time(), None if out() else 0.4, None)
        return {t: PingStats(target=t) for t in targets}

    def links():
        pulled = bool(began) and time.time() - began[0] >= 0.3
        return {"eth0": Link(not out(), int(pulled)), "wlan0": Link(not out(), 9)}

    nics = [Interface("eth0", kind=KIND_ETHERNET), Interface("wlan0", kind=KIND_WIFI)]
    monkeypatch.setattr("netdiag.measure.ping_stream", stream)
    monkeypatch.setattr(netinfo, "snapshot", lambda max_age=5.0: HostNetwork(nics))
    monkeypatch.setattr(netinfo, "link_stats", lambda: {})
    monkeypatch.setattr(netinfo, "links", links)
    monkeypatch.setattr("netdiag.soak.LINK_CHECK_S", 0.2)


def test_a_soak_reports_as_it_goes(pulled_cable):
    events = []
    devices = [
        Device(name=n, host=h) for n, h in (("A", "192.0.2.1"), ("B", "192.0.2.2"))
    ]
    rep = run_soak(
        devices,
        duration=3.6,
        bucket=1.0,
        on_event=lambda kind, data: events.append((kind, data)),
    )
    kinds = [kind for kind, _data in events]
    (place,) = [data["incident"] for kind, data in events if kind == "incident"]
    assert (place.kind, place.devices) == ("all", ["A", "B"])
    assert kinds.index("incident") < kinds.index("stopping")
    assert kinds.index("nic") < kinds.index("outage_start")  # known at once
    link_drops = [e.link_drops for e in rep.nic_events]
    assert link_drops == [1]  # it began in one cell and ended in the next
    assert kinds.count("now") >= 5


def test_the_soak_screen_goes_away_and_the_news_stays(
    terminal, pulled_cable, monkeypatch
):
    t = terminal(cols=120)
    screens = []
    show = Progress.show

    def spy(self, lines):
        show(self, lines)
        screens.append(t.text)

    monkeypatch.setattr(Progress, "show", spy)
    with pytest.raises(SystemExit) as exc:
        main(["soak", "A=192.0.2.1", "B=192.0.2.2", "--duration", "3.6"])
    assert exc.value.code == 1
    assert any("2 of 2 answering" in s for s in screens)
    assert any("this PC's LAN link is down (eth0)" in s for s in screens)
    news = [re.sub(r"\d\d:\d\d:\d\d", "TIME", line) for line in t.text.splitlines()]
    back = [line for line in news if "back (down" in line]
    assert [line[:8] for line in back] == ["TIME ✔ A", "TIME ✔ B"]
    assert [line for line in news[1:-1] if line not in back] == [
        "TIME ✘ this PC's link dropped: eth0",
        "TIME ✘ A (192.0.2.1) dropped",
        "TIME ✘ B (192.0.2.2) dropped",
        "TIME → all devices dropped together: check this PC's cable and port, or the "
        "switch they all share",
    ]
