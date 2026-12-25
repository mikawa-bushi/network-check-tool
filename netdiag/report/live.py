"""What a running ``check`` shows on the terminal while it measures.

The report comes at the end; these few lines say meanwhile what is known: which
devices answer, which do not, and where to look first. Problems come first when
the screen is too small for everything.
"""

from __future__ import annotations

from typing import List, NamedTuple, Optional

from ..core import CheckResult, Status
from ..i18n import tr
from ..runner import CheckProgress, DeviceReport
from .common import Style
from .text import device_cells

_NEWS = (Status.FAIL, Status.WARN, Status.UNKNOWN)

# ----------------------------------------------------------------------- check


def check_lines(p: CheckProgress, st: Style, rows: int) -> List[str]:
    """What is being checked now, then every problem found so far."""
    n = len(p.devices)
    stage = []
    if p.probe:
        stage.append(tr(f"確認中: {p.probe}", f"checking {p.probe}"))
    diagnosed = sum(1 for r in p.reports if r is not None)
    if n and diagnosed:
        stage.append(
            tr(
                f"機器 {n}台中 {diagnosed}台を診断済み",
                f"{diagnosed} of {n} devices diagnosed",
            )
        )
    elif any(p.answered.values()) or any(p.lost.values()):
        up = sum(1 for a in p.addresses if a and p.answered.get(a))
        stage.append(tr(f"機器 {n}台中 {up}台が応答", f"{up} of {n} devices answer"))
    elif n:
        stage.append(tr(f"機器 {n}台を確認中", f"checking {n} device(s)"))
    found = [_host_problem(r) for r in list(p.host)]
    found += [_device_problem(p, i) for i in range(n)]
    problems = sorted(
        (f for f in found if f is not None), key=lambda f: _NEWS.index(f.status)
    )
    lines = ["… " + tr("・", ", ").join(stage)] if stage else []
    lines += [f"{st.status(f.status)} {f.text}" for f in problems]
    return _cut(lines, rows)


class _Problem(NamedTuple):
    status: Status
    text: str


def _host_problem(r: CheckResult) -> Optional[_Problem]:
    if r.status not in _NEWS:
        return None
    this_pc = tr("このPC", "This PC")
    return _Problem(r.status, f"{this_pc} — {r.title}: {r.summary}")


def _device_problem(p: CheckProgress, i: int) -> Optional[_Problem]:
    label, report, address = p.devices[i].label, p.reports[i], p.addresses[i]
    if report is not None:
        if report.status not in _NEWS:
            return None
        return _Problem(report.status, f"{label} — {_finding(report)}")
    if address and not p.answered.get(address) and p.lost.get(address, 0) >= 2:
        # Some devices never answer ping, so this is not a verdict yet.
        text = tr("pingに応答なし（確認中）", "no ping reply so far (checking)")
        return _Problem(Status.UNKNOWN, f"{label} — {text}")
    return None


def _finding(report: DeviceReport) -> str:
    cells = device_cells(report)
    primary = report.diagnosis.primary if report.diagnosis is not None else None
    if primary is not None and primary.cause == "ports":
        return f"{cells.finding} ({cells.ports})"
    return cells.finding


def _cut(lines: List[str], rows: int) -> List[str]:
    if len(lines) <= rows or rows < 2:
        return lines
    hidden = len(lines) - rows + 1
    return [*lines[: rows - 1], tr(f"  ほか {hidden}件", f"  and {hidden} more")]
