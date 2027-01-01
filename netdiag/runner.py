"""One complete check: this PC's network plus every listed device.

``run_check`` is what ``netdiag check`` executes. It is organised for speed
*and* measurement quality on a line with dozens of devices. After a snapshot
of the NIC error counters, two things run side by side:

* the host sweep (this PC), and
* the devices: resolve every one and decide its route once (a local
  computation), ping all routable ones in **one** paced sweep (see
  :mod:`netdiag.measure.icmp`), reading the ARP table before and after so the
  evidence about each device is fresh, then diagnose each with the
  ``route → reach → ports`` probes (in parallel; port checks only run for
  devices that are actually present).

Then the NIC counters are read again: errors that *increased during the test*
are strong evidence of a physical-layer problem on this PC's link, and are
folded into the host diagnosis.

What is known so far is kept in a :class:`CheckProgress`, so a live view can
name a problem as soon as it is found.
"""

from __future__ import annotations

import platform
import threading
import time
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set

from . import netinfo
from . import probes as _probes  # noqa: F401  -- registers built-in probes
from .core import CheckResult, Context, Probe, Status, get_probe, register
from .diagnosis import Diagnosis, Engine
from .diagnosis.rules import only_late_replies
from .diagnosis.scope import ANSWERS, Scope, Seen, Sighting, scopes
from .i18n import Text, get_language, tr
from .inventory import Device
from .measure import PortCheck, ping_many
from .measure.icmp import addresses_for, ping_spacing, run_together
from .netinfo import model as nm
from .probes._common import default_ping_count, ping_settings
from .probes.device import DeviceEvidence, check_ports
from .probes.tcp import format_target, parse_tcp_targets

DEVICE_PROBES = ["route", "reach", "ports"]
DEVICE_WORKERS = 16
SILENT_WORKERS = 64  # port checks of silent devices: they mostly wait


@dataclass(frozen=True)
class DeviceMeasurement:
    address: Optional[str]
    sent: Optional[int]
    received: Optional[int]
    loss_pct: Optional[float]
    loss_upper_pct: Optional[float]
    rtt_median_ms: Optional[float]
    rtt_p95_ms: Optional[float]
    rtt_max_ms: Optional[float]
    jitter_ms: Optional[float]
    mac: str
    vendor: str


@dataclass
class DeviceReport:
    device: Device
    diagnosis: Optional[Diagnosis] = None
    skipped_reason: Optional[str] = None

    @property
    def status(self) -> Status:
        return self.diagnosis.status if self.diagnosis else Status.SKIP

    def result(self, name: str) -> Optional[CheckResult]:
        if self.diagnosis is None:
            return None
        return self.diagnosis.results_by_name().get(name)

    @property
    def measurement(self) -> DeviceMeasurement:
        route, reach = self.result("route"), self.result("reach")
        detail = reach.detail if reach is not None else {}
        ping = detail.get("ping") or {}
        rtt = ping.get("rtt") or {}
        return DeviceMeasurement(
            address=route.detail.get("address") if route is not None else None,
            sent=ping.get("sent"),
            received=ping.get("received"),
            loss_pct=ping.get("loss_pct"),
            loss_upper_pct=ping.get("loss_upper_pct"),
            rtt_median_ms=rtt.get("median"),
            rtt_p95_ms=rtt.get("p95"),
            rtt_max_ms=rtt.get("max"),
            jitter_ms=rtt.get("jitter"),
            mac=detail.get("mac") or "",
            vendor=detail.get("vendor") or "",
        )

    @property
    def sighting(self) -> Sighting:
        """What came back from the device, to compare it with the others."""
        route, reach, ports = map(self.result, ("route", "reach", "ports"))
        path = route.code if route is not None else ""
        way = route.detail if route is not None else {}
        seen: Optional[Seen] = None
        if path == "route.link_down":
            seen = Seen.LINK_DOWN
        elif path in ("route.no_route", "route.default_only"):
            seen = Seen.OTHER_SUBNET
        elif path in ("route.self", "route.loopback") or reach is None:
            pass  # nothing went over the network
        elif _no_sign_of_life(reach, ports):
            seen = Seen.LOSS if only_late_replies(reach) else Seen.SILENT
        elif reach.code == "reach.loss":
            seen = Seen.LOSS
        elif reach.status not in (Status.SKIP, Status.UNKNOWN):
            seen = _answer(reach)
        return Sighting(
            self.device,
            seen,
            address=way.get("address"),
            nic=way.get("interface") if path != "route.ambiguous" else None,
            router=way.get("gateway"),
            unplugged=way.get("unplugged", ()),
        )

    def to_dict(self) -> Dict[str, Any]:
        from .report import diagnosis_to_dict

        return {
            "device": self.device.to_dict(),
            "status": self.status.value,
            "skipped_reason": self.skipped_reason,
            "diagnosis": diagnosis_to_dict(self.diagnosis) if self.diagnosis else None,
        }


@dataclass
class CheckReport:
    host: Diagnosis
    devices: List[DeviceReport] = field(default_factory=list)
    started_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    hostname: str = field(default_factory=platform.node)
    platform: str = field(default_factory=platform.platform)
    settings: Dict[str, Any] = field(default_factory=dict)
    #: False for ``check --no-host``: ``host`` is then empty and its status SKIP.
    host_checked: bool = True

    @property
    def host_status(self) -> Status:
        return self.host.status if self.host_checked else Status.SKIP

    @property
    def status(self) -> Status:
        return Status.worst([self.host_status] + [d.status for d in self.devices])

    @property
    def exit_code(self) -> int:
        """The verdict's exit code (see :class:`~netdiag.core.ExitCode`)."""
        return self.status.exit_code

    @property
    def where_to_look(self) -> List[Scope]:
        """What the devices have in common, and so what to check first."""
        return scopes(
            [d.sighting for d in self.devices], gateway_sighting(self.host.results)
        )

    def to_dict(self) -> Dict[str, Any]:
        from .report import diagnosis_to_dict

        counts = {s.value: 0 for s in Status}
        for d in self.devices:
            counts[d.status.value] += 1
        return {
            "status": self.status.value,
            "exit_code": self.exit_code,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "hostname": self.hostname,
            "platform": self.platform,
            "language": get_language(),
            "settings": self.settings,
            "host_status": self.host_status.value,
            "host": diagnosis_to_dict(self.host) if self.host_checked else None,
            "device_counts": counts,
            "where_to_look": [s.to_dict() for s in self.where_to_look],
            "devices": [d.to_dict() for d in self.devices],
        }


def gateway_sighting(host: Iterable[CheckResult]) -> Optional[Sighting]:
    """What came back from this PC's default gateway, if it answered."""
    for r in host:
        if r.code in ("gateway.ok", "gateway.degraded", "gateway.icmp_blocked"):
            ip, nic = r.detail["gateway"], r.detail["interface"]
            return Sighting(Device("gateway", ip), _answer(r), ip, nic)
    return None


def _answer(r: CheckResult) -> Seen:
    """What *r* says about something that did answer: were all pings answered?"""
    return Seen.OK if r.metrics.get("loss_pct") == 0 else Seen.PRESENT


class CheckProgress:
    """What a running check knows so far, for a live view.

    The measuring threads fill it in while the thread that called
    :func:`run_check` reads it. Every entry has a single writer and none is
    taken back, so no lock is needed.
    """

    def __init__(self, devices: Sequence[Device]) -> None:
        self.devices = list(devices)
        self.probe: Optional[str] = None  # the host check running now
        self.host: List[CheckResult] = []  # the host checks that have finished
        self.addresses: List[Optional[str]] = [None] * len(self.devices)
        self.answered: Dict[str, int] = {}  # pings per address so far
        self.lost: Dict[str, int] = {}
        self.reports: List[Optional[DeviceReport]] = [None] * len(self.devices)

    def pinging(self, addresses: List[Optional[str]], targets: Sequence[str]) -> None:
        self.answered, self.lost = dict.fromkeys(targets, 0), dict.fromkeys(targets, 0)
        self.addresses = addresses

    def outcome(self, target: str, answered: bool) -> None:
        """One ping's fate; called from the pinging thread."""
        (self.answered if answered else self.lost)[target] += 1


WatchFn = Callable[[CheckProgress], None]


# ------------------------------------------------------------- live NIC errors


@register
class LinkErrorsProbe(Probe):
    """Errors that increased on a wired NIC *while netdiag was measuring*.

    Not part of any sweep on its own (it needs a "before" snapshot); the runner
    evaluates it after the device measurements.
    """

    name = "link_errors"
    title = Text("測定中のNICエラー", "NIC errors during the test")
    layer = "L1"
    default = False
    what = Text(
        "測定の前後でNICのエラーカウンタが増えたかを確認します。",
        "Compares NIC error counters before and after the measurement.",
    )
    why = Text(
        "測定中に増えたCRC/受信エラーは、いま起きている物理層（ケーブル・コネクタ・ノイズ・ポート）の問題の直接の証拠です。",
        "CRC/receive errors that grow during the test are direct evidence of a "
        "current physical-layer problem (cable, connector, noise, port).",
    )

    def check(self, ctx: Context) -> CheckResult:
        before: Dict[str, netinfo.LinkStats] = ctx.get("_counters_before") or {}
        after: Dict[str, netinfo.LinkStats] = ctx.get("_counters_after") or {}
        hn = ctx.network()
        wired = {i.name for i in hn.interfaces if i.kind == netinfo.KIND_ETHERNET}
        grew = []
        flapped = []
        for name in sorted(wired & set(before) & set(after)):
            d = after[name].delta(before[name])
            errs = d.errors_total()
            if errs > 0:
                grew.append((name, errs, d))
            if d.link_drops() > 0:
                flapped.append((name, d.link_drops(), d))
        if not before or not after:
            return CheckResult.skip(
                self.name,
                tr("NICカウンタを取得できません", "NIC counters unavailable"),
                code="link_errors.unavailable",
            )
        if flapped:
            text = ", ".join(f"{n} {c}" for n, c, _d in flapped)
            return CheckResult.fail(
                self.name,
                tr(
                    f"測定中にこのPCのリンクが切断されました（{text} 回）— ケーブル/コネクタ/スイッチのポート",
                    f"this PC's link went down during the test ({text} time(s)) — cable/connector/switch port",
                ),
                metrics={f"link_drops.{n}": float(c) for n, c, _d in flapped},
                detail={n: d.to_dict() for n, _c, d in flapped},
                code="link_errors.link_flap",
            )
        if grew:
            text = ", ".join(f"{n} +{e}" for n, e, _d in grew)
            return CheckResult.warn(
                self.name,
                tr(
                    f"測定中にNICエラーが増加: {text}（ケーブル/コネクタ/ノイズ/ポートの疑い）",
                    f"NIC errors increased during the test: {text} (cable/connector/noise/port)",
                ),
                metrics={f"errors_delta.{n}": float(e) for n, e, _d in grew},
                detail={n: d.to_dict() for n, _e, d in grew},
                code="link_errors.increased",
            )
        return CheckResult.ok(
            self.name,
            tr("測定中のNICエラー増加なし", "no NIC errors during the test"),
            code="link_errors.ok",
        )

    def advice(self, result, results=None):
        return (
            tr(
                "このPCの有線リンクで、測定中にエラーが発生しています（物理層の問題）。",
                "This PC's wired link produced errors during the test (physical layer).",
            ),
            [
                tr(
                    "PC〜スイッチ間のLANケーブルを交換して再測定する",
                    "Replace the PC-to-switch cable and re-test",
                ),
                tr(
                    "スイッチの別ポートに挿し替えて再測定する",
                    "Try another switch port",
                ),
                tr(
                    "動力線・インバータからケーブルを離す、シールドケーブルにする",
                    "Route the cable away from power lines/inverters; use shielded cable",
                ),
                "ip -s link show <iface>",
            ],
        )


# -------------------------------------------------------------------- the run


def run_check(
    devices: Optional[List[Device]] = None,
    config: Optional[Dict[str, Any]] = None,
    only: Optional[List[str]] = None,
    skip: Optional[List[str]] = None,
    jobs: int = 1,
    include_host: bool = True,
    watch: Optional[WatchFn] = None,
) -> CheckReport:
    """Run the host sweep and (optionally) check every device.

    ``watch(progress)`` is called about ten times a second, in the calling
    thread, with what is known so far.

    Raises :class:`~netdiag.core.InputError` for an unknown check name and for
    a ``tcp_targets`` entry that is not ``host:port``, before anything is
    measured.
    """
    devices = list(devices or [])
    cfg = dict(config or {})
    if cfg.get("tcp_targets"):
        cfg["tcp_targets"] = [
            format_target(h, p) for h, p in parse_tcp_targets(cfg["tcp_targets"])
        ]
    started = time.time()
    stop = cfg["_stop"] = threading.Event()
    progress = CheckProgress(devices)

    netinfo.clear_cache()
    hn = netinfo.snapshot()
    cfg["_netinfo"] = hn
    # The snapshot already carries counters (sysfs / netstat -ibn),
    # so the "before" side costs nothing extra.
    counters_before = {i.name: i.stats for i in hn.interfaces if i.stats is not None}
    if not counters_before:
        counters_before = netinfo.link_stats()

    # The reasoning costs a few strings; the report shows it on --reasoning.
    engine = Engine(config=cfg, verbose=True)
    checks = engine.select(only=only, skip=skip) if include_host else []

    def next_check(name: str) -> None:
        if stop.is_set():
            raise _Interrupted
        progress.probe = name

    def host() -> Diagnosis:
        if not include_host:
            return Diagnosis(results=[], hypotheses=[], healthy=True)
        try:
            return engine.run(
                only=only,
                skip=skip,
                jobs=jobs,
                on_probe=next_check,
                on_result=progress.host.append,
            )
        finally:
            progress.probe = None

    def each_device() -> List[DeviceReport]:
        if not devices:
            return []
        if "interface" in checks and _pc_is_offline(cfg):
            reason = tr(
                "このPCのネットワークアダプタに問題があるため未評価",
                "not evaluated: this PC's network interface is down",
            )
            return [DeviceReport(device=d, skipped_reason=reason) for d in devices]
        return _check_devices(devices, cfg, hn, progress, stop)

    host_diag, reports = run_together(
        [host, each_device],
        stop,
        meanwhile=(lambda: watch(progress)) if watch is not None else lambda: None,
    )

    # Errors that grew during the whole measurement (host + devices). They
    # describe this PC and follow --only/--skip like every other check.
    wanted = "link_errors" in (only or ["link_errors"]) and "link_errors" not in (
        skip or []
    )
    if include_host and wanted:
        host_diag = _with_link_errors(engine, host_diag, cfg, counters_before)

    settings = {
        k: cfg.get(k)
        for k in ("interval", "ping_timeout", "tcp_attempts", "tcp_timeout", "internet")
        if k in cfg
    }
    return CheckReport(
        host=host_diag,
        devices=reports,
        started_at=started,
        finished_at=time.time(),
        settings={"count": cfg.get("count") or default_ping_count(), **settings},
        host_checked=include_host,
    )


def _with_link_errors(
    engine: Engine,
    host_diag: Diagnosis,
    cfg: Dict[str, Any],
    counters_before: Dict[str, netinfo.LinkStats],
) -> Diagnosis:
    """The host diagnosis with the NIC error check measured over the whole run.

    It replaces the placeholder an ``--only link_errors`` sweep produced,
    which had no counters to compare.
    """
    lk = Engine(
        config={
            **cfg,
            "_counters_before": counters_before,
            "_counters_after": netinfo.link_stats(),
        }
    ).run(only=["link_errors"])
    extra = [r for r in lk.results if r.status != Status.SKIP]
    if not extra:
        return host_diag
    kept = [r for r in host_diag.results if r.name != "link_errors"]
    return engine.diagnose(kept + extra, host_diag.reasoning)


class _Interrupted(Exception):
    """Ctrl-C ended the run: start nothing more. The caller sees the Ctrl-C."""


def _pc_is_offline(cfg: Dict[str, Any]) -> bool:
    """This PC has no working network, so nothing about a device can be told."""
    return get_probe("interface")().run(Context(dict(cfg))).status == Status.FAIL


def _check_devices(
    devices: List[Device],
    cfg: Dict[str, Any],
    hn: netinfo.HostNetwork,
    progress: CheckProgress,
    stop: threading.Event,
) -> List[DeviceReport]:
    resolved = addresses_for(
        (d.host for d in devices), timeout=float(cfg.get("dns_timeout", 3.0))
    )
    addr = [resolved[d.host] for d in devices]

    # Ping every device whose route does not already fail, so its probes
    # decide from this sweep and never measure again on their own.
    targets = list(
        dict.fromkeys(ip for ip in addr if ip and _pingable(hn.decide_route(ip)))
    )

    neigh_before = {n.ip: n for n in netinfo.neighbors()}
    stats = {}
    window = 0.0
    progress.pinging(addr, targets)
    if targets:
        settings = ping_settings(cfg.get)
        if cfg.get("duration"):
            spacing = ping_spacing(targets, settings["interval"])
            settings["count"] = max(1, int(cfg["duration"] / spacing))
        t0 = time.monotonic()
        stats = ping_many(targets, on_outcome=progress.outcome, **settings)
        window = time.monotonic() - t0
    neigh_after = {n.ip: n for n in netinfo.neighbors()} if targets else {}

    tried: Dict[str, Dict[int, PortCheck]] = {}  # ports checked ahead of the probes

    def one(i: int) -> None:
        if stop.is_set():
            raise _Interrupted
        d = devices[i]
        ip = addr[i]
        dcfg = dict(cfg)
        dcfg["target"] = d.to_dict()
        dcfg["evidence"] = DeviceEvidence(
            address=ip,
            ping=stats.get(ip) if ip else None,
            ping_window=window,
            neighbor_before=neigh_before.get(ip) if ip else None,
            neighbor_after=(
                neigh_after.get(ip) or _absent_or_none(ip, hn, neigh_after)
                if ip
                else None
            ),
            ports=tried.get(ip, {}) if ip else {},
        )
        engine = Engine(config=dcfg, verbose=True)
        # No ports listed -> no port check (and no misleading "ports skipped").
        probes = (
            DEVICE_PROBES if d.ports else [p for p in DEVICE_PROBES if p != "ports"]
        )
        diag = reconcile_device(engine, engine.run(only=probes))
        progress.reports[i] = DeviceReport(device=d, diagnosis=diag)

    def diagnose(which: Iterable[int]) -> None:
        run_together([partial(one, i) for i in which], stop, DEVICE_WORKERS)

    def listed_as(ips: Set[str]) -> List[int]:
        return [i for i, ip in enumerate(addr) if ip in ips]

    def silent(ip: Optional[str]) -> bool:
        return ip in stats and not stats[ip].any_reply

    # The OS is still asking for some silent devices. Their entries are followed
    # from now on, not when their turn comes: a device is present only if it
    # answered ARP during the sweep, and that gets harder to tell with time.
    asked = {
        ip
        for ip in targets
        if silent(ip)
        and _being_verified(neigh_after.get(ip))
        and hn.decide_route(ip).arp
    }

    settled: Dict[str, nm.Neighbor] = {}
    present: Set[str] = set()

    def try_ports(ip: str) -> None:
        """A listed port that answers shows the device is there, before ARP does."""
        rows = listed_as({ip})
        ports = {p for i in rows for p in devices[i].ports}

        def pointless() -> bool:
            return stop.is_set() or (ip in settled and settled[ip].absent)

        if not ports or pointless():
            return
        tried[ip] = check_ports(cfg.get, ip, sorted(ports), pointless)
        if any(r.answered for r in tried[ip].values()):
            # A replaced device answers from another MAC than the one pinged.
            neigh_after[ip] = netinfo.neighbor(ip) or neigh_after[ip]
            present.add(ip)
            for i in rows:
                one(i)

    def settle() -> None:
        follow = partial(_follow_arp, asked, settled, present, stop)
        ports = [partial(try_ports, ip) for ip in asked]
        run_together([follow, *ports], stop, 1 + SILENT_WORKERS)
        neigh_after.update(settled)
        diagnose(listed_as(asked - present))

    others = [i for i, ip in enumerate(addr) if ip not in asked]
    others.sort(key=lambda i: silent(addr[i]))
    run_together([partial(diagnose, others), settle], stop)
    reports = [r for r in progress.reports if r is not None]
    settle_routes(Engine(config=cfg, verbose=True), reports)
    return reports


def _pingable(dec: nm.RouteDecision) -> bool:
    """The route probe will not fail for this decision, so reach runs."""
    if dec.special is None:
        return not dec.no_link and (dec.on_link or bool(dec.gateway))
    return dec.special in ("ipv6", "loopback", "self")


# Linux answers a silent neighbour with DELAY, then PROBE: up to 5 s before the
# first unicast ARP and 3 x 1 s for the answers. Waiting that long for those
# devices turns an "unknown" into a definite present or absent.
ARP_SETTLE_S = 8.0


def _being_verified(n: Optional[nm.Neighbor]) -> bool:
    return n is not None and n.state in (nm.NEIGH_DELAY, nm.NEIGH_PROBE)


def _follow_arp(
    ips: Set[str],
    settled: Dict[str, nm.Neighbor],
    present: Set[str],
    stop: threading.Event,
) -> None:
    """Put the ARP entry of each of *ips* into *settled*, as the OS left it once
    it had verified it. One that turned out to be *present* needs none."""
    for tick in range(1, round(ARP_SETTLE_S / 0.1) + 1):
        if not ips - present - settled.keys() or stop.wait(0.1):
            return
        if tick % 5:
            continue  # reading the table costs a process
        for n in netinfo.neighbors():
            if n.ip in ips and n.ip not in settled and not _being_verified(n):
                settled[n.ip] = n


def reconcile_device(engine: Engine, diag: Diagnosis) -> Diagnosis:
    """Let an open port settle the verdict on a device that ignores ping.

    It is working: the application traffic is what matters on the line. ICMP
    silence is then reported as a note (OK), not a warning that sends someone
    hunting.
    """
    by = diag.results_by_name()
    reach, ports = by.get("reach"), by.get("ports")
    if (
        reach is not None
        and ports is not None
        and reach.code in ("reach.icmp_blocked", "reach.no_icmp")
        and ports.status == Status.OK
    ):
        reach.status = Status.OK
        reach.code = "reach.icmp_silent_ports_ok"
        reach.summary = tr(
            "pingには応答しない設定ですが、サービスポートで動作を確認しました",
            "does not answer ping, but its service ports work",
        )
        return engine.diagnose(diag.results, diag.reasoning)
    return diag


def settle_routes(engine: Engine, reports: Sequence[DeviceReport]) -> None:
    """Decide on the silent devices that only the default gateway leads to.

    Such a device is most likely in another subnet on this line: the route is
    then the cause, not the device's power. Not so when another device of its
    network answers, because then the gateway does lead there.
    """
    networks: Dict[str, List[DeviceReport]] = {}
    for r in reports:
        route = r.result("route")
        if route is not None and route.code == "route.via_default":
            # Its /24: how large a network behind a router is, is not known.
            network = route.detail["address"].rpartition(".")[0]
            networks.setdefault(network, []).append(r)
    for devices in networks.values():
        if any(r.sighting.seen in ANSWERS for r in devices):
            continue
        for r in devices:
            if r.diagnosis is not None and r.sighting.seen is Seen.SILENT:
                results = [
                    _unreachable(x) if x.name == "route" else x
                    for x in r.diagnosis.results
                ]
                r.diagnosis = engine.diagnose(results, r.diagnosis.reasoning)


def _unreachable(route: CheckResult) -> CheckResult:
    local, gateway = route.detail.get("local_networks"), route.detail.get("gateway")
    return replace(
        route,
        status=Status.FAIL,
        code="route.default_only",
        summary=tr(
            f"このPCのネットワーク（{local}）に含まれず、デフォルトゲートウェイ {gateway} "
            "経由でも応答がありません — サブネット不一致の疑い",
            f"not in this PC's subnets ({local}); only the default gateway "
            f"{gateway} leads there, and the device did not answer — subnet mismatch?",
        ),
    )


def _no_sign_of_life(
    reach: Optional[CheckResult], ports: Optional[CheckResult]
) -> bool:
    if reach is None:
        return False
    if reach.code in ("reach.no_reply", "reach.no_arp"):
        return True
    return (
        reach.code == "reach.no_icmp"
        and ports is not None
        and ports.detail.get("alive") is False
    )


def _absent_or_none(ip: str, hn: netinfo.HostNetwork, table: Dict[str, Any]):
    """No ARP entry after pinging an address on an ARP link means no answer.

    (macOS lists only resolved entries; Linux keeps a
    FAILED/INCOMPLETE entry, which the table lookup already returns.) A tunnel
    or point-to-point link has no ARP, so a missing entry there says nothing.
    """
    if not hn.decide_route(ip).arp:
        return None
    if not table:  # not readable as a whole
        return netinfo.neighbor(ip)
    return netinfo.Neighbor(ip=ip, state="incomplete")
