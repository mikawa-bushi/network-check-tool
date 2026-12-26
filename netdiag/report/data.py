"""Machine-readable renderings: JSON (stable English keys) and CSV (for Excel)."""

from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from ..diagnosis import Diagnosis, Hypothesis
from ..diagnosis.rules import runbook_steps
from ..i18n import tr
from ..inventory import excel_safe


def hypothesis_runbook(h) -> List[str]:
    """A hypothesis' contextual steps, falling back to the probe's generic ones."""
    return list(getattr(h, "runbook", None) or runbook_steps(h.cause))


@dataclass
class Cause:
    """One cause and all it was found on, with the next steps they share."""

    found: List[Tuple[str, Hypothesis]]  # (this PC or a device, its diagnosis)
    steps: List[str]

    @property
    def consequences(self) -> List[str]:
        return list(dict.fromkeys(c for _s, h in self.found for c in h.consequences))


def causes(report) -> List[Cause]:
    """What was found on this PC, then on the devices, in the order of the list.

    Devices with the same cause and the same next steps are one entry: twenty
    devices without power need the steps once.
    """
    out = [
        Cause([(tr("このPC", "This PC"), h)], hypothesis_runbook(h))
        for h in report.host.hypotheses
    ]
    same: Dict[Tuple[str, ...], Cause] = {}
    for dr in report.devices:
        for h in dr.diagnosis.hypotheses if dr.diagnosis is not None else []:
            steps = hypothesis_runbook(h)
            shared = [_for_any_device(s, dr.measurement.address) for s in steps]
            key = (h.code or h.cause, h.confidence, *shared)
            if key in same:
                same[key].steps = shared
            else:
                same[key] = Cause([], steps)
                out.append(same[key])
            same[key].found.append((dr.device.label, h))
    return out


def _for_any_device(step: str, address: Optional[str]) -> str:
    """*step* with a placeholder for the address of the device it was made for."""
    if not address:
        return step
    whole = rf"(?<![0-9A-Za-z.:]){re.escape(address)}(?![0-9A-Za-z:]|\.[0-9])"
    return re.sub(whole, tr("<機器IP>", "<device-ip>"), step)


def diagnosis_to_dict(diag: Diagnosis) -> Dict[str, Any]:
    return {
        "status": diag.status.value,
        "healthy": diag.healthy,
        "results": [r.to_dict() for r in diag.results],
        "hypotheses": [
            {
                "cause": h.cause,
                "code": getattr(h, "code", ""),
                "title": getattr(h, "title", ""),
                "confidence": h.confidence,
                "summary": h.summary,
                "evidence": h.evidence,
                "consequences": h.consequences,
                "runbook": hypothesis_runbook(h),
            }
            for h in diag.hypotheses
        ],
    }


def _json_default(o: Any) -> Any:
    if hasattr(o, "to_dict"):
        return o.to_dict()
    if hasattr(o, "__dict__"):
        return {k: v for k, v in vars(o).items() if not k.startswith("_")}
    return str(o)


def render_check_json(report) -> str:
    return json.dumps(
        report.to_dict(), indent=2, ensure_ascii=False, default=_json_default
    )


# -------------------------------------------------------------------------- CSV


def device_row(dr) -> Dict[str, Any]:
    """Flatten one device's outcome into spreadsheet columns."""
    from .text import port_cell

    m = dr.measurement
    primary = dr.diagnosis.primary if dr.diagnosis else None
    d = dr.device
    return {
        "status": dr.status.value,
        "name": d.name,
        "host": d.host,
        "group": d.group,
        "address": m.address or "",
        "received": m.received,
        "sent": m.sent,
        "loss_pct": m.loss_pct,
        "loss_upper_pct": m.loss_upper_pct,
        "rtt_median_ms": m.rtt_median_ms,
        "rtt_p95_ms": m.rtt_p95_ms,
        "rtt_max_ms": m.rtt_max_ms,
        "jitter_ms": m.jitter_ms,
        "mac": m.mac,
        "vendor": m.vendor,
        "ports": port_cell(dr, plain=True),
        "cause": primary.summary if primary else (dr.skipped_reason or ""),
        "next_step": (
            hypothesis_runbook(primary)[0]
            if primary and hypothesis_runbook(primary)
            else ""
        ),
        "note": d.note,
    }


_CSV_HEADERS = [
    ("status", ("状態", "status")),
    ("name", ("名前", "name")),
    ("host", ("ホスト", "host")),
    ("group", ("グループ", "group")),
    ("address", ("IPアドレス", "address")),
    ("received", ("応答数", "received")),
    ("sent", ("送信数", "sent")),
    ("loss_pct", ("損失率%", "loss_pct")),
    ("loss_upper_pct", ("損失率95%上限%", "loss_upper_pct")),
    ("rtt_median_ms", ("RTT中央値ms", "rtt_median_ms")),
    ("rtt_p95_ms", ("RTT_p95_ms", "rtt_p95_ms")),
    ("rtt_max_ms", ("RTT最大ms", "rtt_max_ms")),
    ("jitter_ms", ("ジッタms", "jitter_ms")),
    ("mac", ("MACアドレス", "mac")),
    ("vendor", ("ベンダー", "vendor")),
    ("ports", ("ポート", "ports")),
    ("cause", ("診断", "diagnosis")),
    ("next_step", ("次の確認", "next_step")),
    ("note", ("備考", "note")),
]


def render_check_csv(report) -> str:
    """One row per device; without devices, one row per host check.

    Write it with a UTF-8 BOM (``utf-8-sig``) so Excel shows Japanese correctly.
    """
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    if report.devices:
        w.writerow([tr(ja, en) for _key, (ja, en) in _CSV_HEADERS])
        for dr in report.devices:
            row = device_row(dr)
            w.writerow([excel_safe(row.get(key, "")) for key, _labels in _CSV_HEADERS])
        return buf.getvalue()
    w.writerow(
        [
            tr("状態", "status"),
            tr("層", "layer"),
            tr("項目", "check"),
            tr("名称", "title"),
            tr("結果", "result"),
            "code",
        ]
    )
    for r in report.host.results:
        w.writerow(
            [
                excel_safe(c)
                for c in (r.status.value, r.layer, r.name, r.title, r.summary, r.code)
            ]
        )
    return buf.getvalue()
