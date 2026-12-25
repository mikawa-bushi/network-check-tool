"""What a running ``check`` or ``soak`` shows on the terminal while it measures.

The report comes at the end; these few lines say meanwhile what is known: which
devices answer, which do not, and where to look first. Problems come first when
the screen is too small for everything.
"""

from __future__ import annotations

from typing import List, NamedTuple, Optional, Tuple

from ..core import CheckResult, Status
from ..diagnosis.scope import Scope, Seen, Sighting, scopes
from ..i18n import tr
from ..probes._common import fmt_ms
from ..runner import CheckProgress, DeviceReport, gateway_sighting
from ..soak import DeviceTrack, Incident, SoakLive, fmt_secs, hhmmss
from .common import Style
from .text import _fmt_pct, _table, device_cells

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
    found: List[Optional[_Problem]] = [*_in_common(p)]
    found += [_host_problem(r) for r in list(p.host)]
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


def _in_common(p: CheckProgress) -> List[_Problem]:
    """What several devices share, once each had its chance to answer."""
    reports = list(p.reports)
    if all(r is not None for r in reports):
        found = scopes([r.sighting for r in reports], gateway_sighting(list(p.host)))
        return [_Problem(s.status, s.summary) for s in found]
    sightings = []
    for device, report, address in zip(p.devices, reports, p.addresses):
        if report is not None:
            seen = report.sighting.seen
        elif address not in p.answered:  # not pinged
            seen = None
        elif p.answered[address]:
            seen = Seen.PRESENT
        elif _quiet(p, address):
            seen = Seen.SILENT
        else:
            return []
        sightings.append(Sighting(device, seen, address))
    return [
        _Problem(Status.UNKNOWN, _silent_so_far(s))
        for s in scopes(sightings)
        if s.problem is Seen.SILENT and len(s.having) > 1
    ]


def _silent_so_far(s: Scope) -> str:
    n = len(s.having)
    if not s.others:
        return tr(
            f"どの機器も ping に応答しません（{n}台、確認中）",
            f"none of the {n} devices answers ping so far (checking)",
        )
    return tr(
        f"{n}台が ping に応答なし（確認中。{s.who()}。{s.witness()}）",
        f"{n} devices do not answer ping so far (checking; {s.who()}; {s.witness()})",
    )


def _quiet(p: CheckProgress, address: str) -> bool:
    """It has had its chance to answer a ping, and has not."""
    return not p.answered.get(address) and p.lost.get(address, 0) >= 2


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
    if address and _quiet(p, address):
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


# ------------------------------------------------------------------------ soak


def soak_lines(live: SoakLive, st: Style, rows: int) -> List[str]:
    """The state of every device right now, and where to look for what is down."""
    cells = [_soak_cells(live, t) for t in live.tracks]
    causes = [_where_to_look_now(i, out, live) for i, out in live.in_progress]
    if live.links_down:
        causes.insert(0, _link_down(live.links_down))
    lines = [st.bold(_soak_headline(live, cells))]
    fail = st.status(Status.FAIL)
    lines += _cut([f"{fail} {cause}" for cause in causes], max(2, rows // 3))
    header = [
        "",
        tr("名前", "Name"),
        tr("アドレス", "Address"),
        tr("いま", "Now"),
        tr("ロス", "Loss"),
        tr("断", "Drops"),
    ]
    room = max(1, rows - len(lines) - 1)
    order = list(range(len(cells)))
    if len(order) > room:
        # Too many for the screen: whatever has a problem goes first.
        order.sort(key=lambda i: _urgency(live.tracks[i], cells[i]))
        order = order[: room - 1]
    table = _table(
        [[st.sym(cells[i].status), *cells[i].columns] for i in order],
        header,
        [2, 18, None, None, None, None],
    )
    lines.append(st.dim(table[0]))
    for i, row in zip(order, table[1:]):
        sym = st.sym(cells[i].status)
        lines.append(st.status(cells[i].status, sym) + row[len(sym) :])
    hidden = len(cells) - len(order)
    if hidden:
        lines.append(tr(f"   ほか {hidden}台", f"   and {hidden} more"))
    return lines


class _DeviceNow(NamedTuple):
    status: Status
    columns: List[str]


def _soak_cells(live: SoakLive, t: DeviceTrack) -> _DeviceNow:
    status, now = _state(live, t)
    drops = "—"
    if t.outages:
        last = hhmmss(t.outages[-1].start)
        n = len(t.outages)
        drops = tr(f"{n}回（最後 {last}）", f"{n} (last {last})")
    name = t.name if t.name != t.device.host else ""
    loss = _fmt_pct(t.loss_pct) if t.sent else "—"
    return _DeviceNow(status, [name, t.address or t.device.host, now, loss, drops])


def _state(live: SoakLive, t: DeviceTrack) -> Tuple[Status, str]:
    if not t.address:
        return Status.UNKNOWN, tr("名前解決不可", "name unresolved")
    if live.is_down(t):
        down = fmt_secs(live.now - t.open.start)
        if t.first_reply is None:
            return Status.FAIL, tr(f"応答なし {down}", f"no reply for {down}")
        return Status.FAIL, tr(f"断 {down}", f"down {down}")
    if t.address not in live.heard:
        return Status.UNKNOWN, tr("応答待ち", "waiting")
    sent, rtt = live.heard[t.address]
    silence = live.now - sent - rtt / 1000
    # Until its pace is known: the ping of some systems sends once a second.
    pace = max(live.interval, t.spacing or 1.0)
    if silence > 2 * pace + 0.5:
        waited = fmt_secs(silence)
        return Status.UNKNOWN, tr(f"応答待ち {waited}", f"waiting {waited}")
    return Status.OK, fmt_ms(rtt)


def _urgency(t: DeviceTrack, now: _DeviceNow) -> int:
    if now.status != Status.OK:
        return _NEWS.index(now.status)
    return 3 if t.outages else 4 if t.lost else 5


def _soak_headline(live: SoakLive, cells: List[_DeviceNow]) -> str:
    n = len(cells)
    up = sum(1 for c in cells if c.status == Status.OK)
    down = sum(1 for c in cells if c.status == Status.FAIL)
    elapsed = fmt_secs(live.now - live.started)
    planned = fmt_secs(live.deadline - live.started)
    parts = [tr(f"{n}台中 {up}台が応答", f"{up} of {n} answering")]
    if down:
        parts.append(tr(f"{down}台が応答なし", f"{down} not answering"))
    timing = tr(f"測定中 {elapsed} / {planned}", f"Measuring {elapsed} / {planned}")
    return f"{timing}  {tr('・', ', ').join(parts)}"


def _link_down(names: List[str]) -> str:
    nics = ", ".join(names)
    return tr(
        f"このPCのLANリンクが切れています（{nics}）。PC側のケーブルとポートを確認",
        f"this PC's LAN link is down ({nics}): check the PC's cable and port",
    )


def where_to_look(inc: Incident, live: SoakLive) -> str:
    """One line for a drop: how far it reached, and what to check first."""
    down = {id(t) for t, _o in inc.members}
    devices = [t for t in live.tracks if id(t) in down]
    silent = [t for t in devices if t.first_reply is None]
    if len(silent) > 1 and all(t.first_reply is None for t in live.tracks):
        return tr(
            "どの機器も応答しません。このPCのケーブルとIP設定、共通のスイッチを確認",
            "no device answers: check this PC's cable and IP settings, or the "
            "switch they all share",
        )
    if silent:
        names = _names(silent, live)
        hosts = tr("<アドレス>", "<address>")
        if len(silent) <= 3:
            hosts = " ".join(t.device.host for t in silent)
        return tr(
            f"開始から応答なし: {names}。netdiag check {hosts} で原因を確認",
            f"no reply since the start: {names}; netdiag check {hosts} tells why",
        )
    names, n = _names(devices, live), len(devices)
    if inc.kind == "all":
        return tr(
            "全機器が同時に断。このPCのケーブルとポート、共通のスイッチを確認",
            "all devices dropped together: check this PC's cable and port, or the "
            "switch they all share",
        )
    if inc.kind == "some":
        who = _who(devices, live)
        return tr(
            f"{n}台が同時に断。共有するスイッチ・ケーブル・電源を確認（{who}）",
            f"{n} devices dropped together: check the switch, cabling or power "
            f"they share ({who})",
        )
    if inc.kind == "single":
        return tr(
            f"{names} だけが断。この機器のケーブル・ポート・電源を確認",
            f"only {names} dropped: check its cable, switch port and power",
        )
    return tr(
        f"{names} が断。ほかに応答中の機器がなく、場所は不明。同じスイッチの別の機器も一緒に測定",
        f"{names} dropped, and no other device was answering, so the place is "
        "unknown: measure another device on the same switch too",
    )


def _where_to_look_now(inc: Incident, out: List[DeviceTrack], live: SoakLive) -> str:
    """The same, but once some devices are back it is about *out*, the others."""
    if len(out) == len({id(t) for t, _o in inc.members}) or not out[0].first_reply:
        return where_to_look(inc, live)
    if len(out) == 1:
        name = _names(out, live)
        return tr(
            f"{name} が復旧していません。この機器のケーブル・ポート・電源を確認",
            f"{name} has not come back: check its cable, switch port and power",
        )
    n, who = len(out), _who(out, live)
    return tr(
        f"{n}台が復旧していません。共有するスイッチ・ケーブル・電源を確認（{who}）",
        f"{n} devices have not come back: check the switch, cabling or power "
        f"they share ({who})",
    )


def _who(tracks: List[DeviceTrack], live: SoakLive) -> str:
    """The names, after the group they all belong to."""
    groups = {t.device.group for t in tracks}
    group = groups.pop() if len(groups) == 1 else ""
    return f"{group}: {_names(tracks, live)}" if group else _names(tracks, live)


def _names(tracks: List[DeviceTrack], live: SoakLive) -> str:
    return ", ".join(live.labels[id(t)] for t in tracks)
