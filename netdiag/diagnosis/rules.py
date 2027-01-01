"""Per-cause explanations and next steps.

The engine decides *which* probe is the root cause; the probe itself supplies
the human-facing "what this means and what to do next" through
:meth:`netdiag.core.Probe.advice`. Keeping the narrative next to the check that
produces the evidence lets it quote the actual values (the gateway's address,
the device's name, the NIC that is half-duplex) in the user's language, and
plugin probes get the same treatment for free.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from ..core import CheckResult, Status, get_probe
from ..i18n import tr
from ..measure.icmp import LATE_REPLY


def advice_for(
    result: Optional[CheckResult],
    by_name: Optional[Dict[str, CheckResult]] = None,
    cause: Optional[str] = None,
) -> Tuple[str, List[str]]:
    """``(means, steps)`` for a result (or, statically, for a probe name)."""
    name = cause or (result.name if result is not None else None)
    cls = get_probe(name) if name else None
    if cls is None:
        return (result.summary if result is not None else ""), []
    if result is not None and only_late_replies(result):
        return (
            tr(
                "相手はpingに応答していますが、待ち時間（--timeout）より遅れて届いています。",
                "It does answer ping, but later than the --timeout.",
            ),
            [
                tr(
                    "--timeout を長くして（既定は1秒）測り直す",
                    "Measure again with a longer --timeout (the default is 1 s)",
                )
            ],
        )
    try:
        means, steps = cls().advice(result, by_name or {})
    except Exception:  # a buggy advice() must not hide the diagnosis itself
        means, steps = "", []
    return means, list(steps)


def only_late_replies(result: CheckResult) -> bool:
    """It answered the ping of *result*, but never within the timeout."""
    ping = result.detail.get("ping") or {}
    return not ping.get("received") and LATE_REPLY in (ping.get("errors") or {})


def explain_failure(
    root: CheckResult, by_name: Dict[str, CheckResult]
) -> Tuple[str, List[str]]:
    """Build a one-line cause summary plus supporting evidence bullets."""
    means = advice_for(root, by_name)[0] or root.summary
    evidence = [root.summary]
    # Cite the OK dependency that makes this the root (e.g. gateway OK -> dns is cause).
    for dep in root.depends_on:
        d = by_name.get(dep)
        if d and d.status == Status.OK:
            evidence.append(
                tr(
                    f"前提の『{d.title}』は正常（{d.summary}）— 原因はその先にあります",
                    f"{d.title} is OK ({d.summary}), so the fault is above it.",
                )
            )
    return means, evidence


def runbook_steps(cause: str) -> List[str]:
    """Generic next steps for a probe name (no run result available)."""
    return advice_for(None, cause=cause)[1]
