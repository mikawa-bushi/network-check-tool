"""What `check` shows on the terminal while it measures.

A small terminal stands in for stderr, so these tests see the screen a person
would see, not the escape codes that draw it.
"""

import io
import logging
import os
import re
import unicodedata

import pytest

from netdiag import netinfo
from netdiag.cli import main
from netdiag.cli._app import Progress
from netdiag.core import CheckResult, Probe, register
from netdiag.core.probe import _REGISTRY
from netdiag.diagnosis import Diagnosis
from netdiag.inventory import Device
from netdiag.netinfo.model import (
    HostNetwork,
)
from netdiag.report.common import Style
from netdiag.report.live import check_lines
from netdiag.runner import CheckProgress, CheckReport
from netdiag.scenario.loader import Scenario, ScenarioCheck
from netdiag.scenario.run import run_scenario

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
