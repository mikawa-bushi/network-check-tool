"""Linux collector: iproute2 JSON output (``ip -j``) plus sysfs link details.

``ip -j`` gives structured data that does not depend on column layout or
locale; sysfs adds what ``ip`` does not show (negotiated speed/duplex, error
counters, whether a NIC is physical, Wi-Fi or virtual). A plain-text fallback
covers old/BusyBox ``ip`` builds without ``-j``, and ``/sys`` plus ``/proc``
cover systems without iproute2 at all (slim containers).
"""

from __future__ import annotations

import fcntl
import ipaddress
import json
import re
import socket
import struct
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ..core.util import have, run
from .model import (
    KIND_ETHERNET,
    KIND_LOOPBACK,
    KIND_OTHER,
    KIND_VIRTUAL,
    KIND_WIFI,
    NEIGH_DELAY,
    NEIGH_FAILED,
    NEIGH_INCOMPLETE,
    NEIGH_PERMANENT,
    NEIGH_PROBE,
    NEIGH_REACHABLE,
    NEIGH_STALE,
    NEIGH_UNKNOWN,
    NO_ARP_FLAGS,
    Address,
    HostNetwork,
    Interface,
    Link,
    LinkStats,
    Neighbor,
    Route,
    RouteRule,
    normalize_mac,
)

SYS_NET = Path("/sys/class/net")
PROC_NET = Path("/proc/net")
RESOLV_CONF = Path("/etc/resolv.conf")
RESOLVED_CONF = Path("/run/systemd/resolve/resolv.conf")

_NEIGH_STATES = {
    "REACHABLE": NEIGH_REACHABLE,
    "PERMANENT": NEIGH_PERMANENT,
    "NOARP": NEIGH_PERMANENT,
    "STALE": NEIGH_STALE,
    "DELAY": NEIGH_DELAY,
    "PROBE": NEIGH_PROBE,
    "INCOMPLETE": NEIGH_INCOMPLETE,
    "FAILED": NEIGH_FAILED,
}


def _ip_json(*args: str) -> Optional[list]:
    res = run(["ip", "-j", *args], timeout=8)
    if not res.ok or not res.stdout.strip().startswith("["):
        return None
    try:
        data = json.loads(res.stdout)
    except ValueError:
        return None
    return data if isinstance(data, list) else None


# --------------------------------------------------------------------------- sysfs


def _read(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _read_int(path: Path) -> Optional[int]:
    v = _read(path)
    try:
        return int(v) if v is not None else None
    except ValueError:
        return None


def read_link_stats(name: str, base: Path = SYS_NET) -> Optional[LinkStats]:
    st = base / name / "statistics"
    if not st.is_dir():
        return None
    return LinkStats(
        rx_packets=_read_int(st / "rx_packets"),
        tx_packets=_read_int(st / "tx_packets"),
        rx_errors=_read_int(st / "rx_errors"),
        tx_errors=_read_int(st / "tx_errors"),
        rx_dropped=_read_int(st / "rx_dropped"),
        tx_dropped=_read_int(st / "tx_dropped"),
        rx_crc_errors=_read_int(st / "rx_crc_errors"),
        collisions=_read_int(st / "collisions"),
        carrier_changes=_read_int(base / name / "carrier_changes"),
    )


def _kind(name: str, link_type: Optional[str], flags: List[str], base: Path) -> str:
    if "LOOPBACK" in flags or link_type == "loopback" or name == "lo":
        return KIND_LOOPBACK
    d = base / name
    if (d / "wireless").exists() or (d / "phy80211").exists():
        return KIND_WIFI
    if (d / "device").exists():
        return KIND_ETHERNET if link_type in (None, "ether") else KIND_OTHER
    if d.exists() or link_type in ("none", "ether"):
        return KIND_VIRTUAL  # bridge, veth, docker, tun/VPN ...
    return KIND_OTHER


def _apply_sysfs(iface: Interface, base: Path = SYS_NET) -> None:
    d = base / iface.name
    if not d.exists():
        return
    carrier = _read_int(d / "carrier")
    if carrier is not None:
        iface.up = carrier == 1 and iface.up
    speed = _read_int(d / "speed")
    if speed is not None and speed > 0:
        iface.speed_mbps = float(speed)
    duplex = _read(d / "duplex")
    if duplex in ("full", "half"):
        iface.duplex = duplex
    iface.stats = read_link_stats(iface.name, base)


_IFF_FLAGS = ((0x1, "UP"), (0x8, "LOOPBACK"), (0x10, "POINTOPOINT"), (0x80, "NOARP"))
_ARPHRD = {"1": "ether", "512": "ppp", "772": "loopback", "65534": "none"}
SIOCGIFADDR = 0x8915
SIOCGIFNETMASK = 0x891B
IFREQ_SIN_ADDR = slice(20, 24)  # ifr_name[16], then sockaddr_in's family, port
RTF_UP = 0x1
RTF_GATEWAY = 0x2
ATF_COM = 0x2
ATF_PERM = 0x4


def _ioctl_ipv4(name: str) -> Optional[Address]:
    """The first IPv4 address of *name*: the ioctl returns only one."""
    req = struct.pack("256s", name.encode()[:15])
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            ip = fcntl.ioctl(s.fileno(), SIOCGIFADDR, req)[IFREQ_SIN_ADDR]
            mask = fcntl.ioctl(s.fileno(), SIOCGIFNETMASK, req)[IFREQ_SIN_ADDR]
        except OSError:
            return None
    return Address(
        ip=socket.inet_ntoa(ip), prefixlen=bin(int.from_bytes(mask, "big")).count("1")
    )


def read_sys_interfaces(base: Path = SYS_NET) -> List[Interface]:
    """Interfaces from ``/sys/class/net`` when iproute2 is not installed."""
    out: List[Interface] = []
    for d in sorted(base.iterdir()) if base.is_dir() else []:
        try:
            bits = int(_read(d / "flags") or "0", 16)
        except ValueError:
            bits = 0
        flags = [name for bit, name in _IFF_FLAGS if bits & bit]
        iface = Interface(
            name=d.name,
            index=_read_int(d / "ifindex"),
            mac=normalize_mac(_read(d / "address")),
            admin_up="UP" in flags,
            up="UP" in flags and _read(d / "operstate") in ("up", "unknown"),
            mtu=_read_int(d / "mtu"),
            kind=_kind(d.name, _ARPHRD.get(_read(d / "type") or ""), flags, base),
            arp=not NO_ARP_FLAGS & set(flags),
        )
        addr = _ioctl_ipv4(d.name)
        if addr is not None:
            iface.addresses.append(addr)
        _apply_sysfs(iface, base)
        out.append(iface)
    return out


# --------------------------------------------------------------------------- parse


def parse_addr_json(data: list, base: Path = SYS_NET) -> List[Interface]:
    out: List[Interface] = []
    for rec in data:
        name = rec.get("ifname")
        if not name:
            continue
        flags = [str(f) for f in rec.get("flags", [])]
        oper = str(rec.get("operstate", "")).upper()
        iface = Interface(
            name=name,
            index=rec.get("ifindex"),
            mac=normalize_mac(rec.get("address")),
            admin_up="UP" in flags,
            # UNKNOWN is what loopback/tun report while working; trust LOWER_UP.
            up="LOWER_UP" in flags and oper in ("UP", "UNKNOWN"),
            mtu=rec.get("mtu"),
            arp=not NO_ARP_FLAGS & set(flags),
        )
        iface.kind = _kind(name, rec.get("link_type"), flags, base)
        for a in rec.get("addr_info", []):
            fam = a.get("family")
            if fam not in ("inet", "inet6") or not a.get("local"):
                continue
            aflags = []
            if a.get("dynamic"):
                aflags.append("dhcp")
            if a.get("dadfailed"):
                aflags.append("duplicate")
            if a.get("tentative"):
                aflags.append("tentative")
            iface.addresses.append(
                Address(
                    ip=a["local"],
                    prefixlen=int(a.get("prefixlen", 32)),
                    family=4 if fam == "inet" else 6,
                    flags=aflags,
                )
            )
        _apply_sysfs(iface, base)
        out.append(iface)
    return out


# Route types that carry no traffic to a target (the kernel's local table, and
# "throw", which hands the lookup to the next rule).
_NOT_FORWARDING = {"local", "broadcast", "multicast", "anycast", "throw", "nat"}


def parse_route_json(data: list) -> List[Route]:
    routes: List[Route] = []
    for rec in data:
        dst = rec.get("dst")
        if not dst or rec.get("type") in _NOT_FORWARDING:
            continue
        if dst == "default":
            dst = "0.0.0.0/0"
        elif "/" not in dst and ":" not in dst:
            dst = f"{dst}/32"
        if ":" in dst:
            continue  # IPv4 table only
        # A multipath (ECMP) route lists its gateways under "nexthops".
        for hop in rec.get("nexthops") or [rec]:
            routes.append(
                Route(
                    destination=dst,
                    gateway=hop.get("gateway"),
                    interface=hop.get("dev"),
                    metric=rec.get("metric", 0),  # iproute2 omits a metric of 0
                    table=str(rec.get("table", "main")),
                )
            )
    return routes


_SKIPPED_RULE_SELECTORS = (
    "iif",
    "oif",
    "l3mdev",
    "uid",
    "ipproto",
    "sport",
    "dport",
    "tos",
    "dscp",
    "flowlabel",
    "tun_id",
)


def _matches_unmarked(rec: dict) -> bool:
    """Does the rule select packets without a firewall mark, as netdiag sends?"""
    matches = int(str(rec.get("fwmark", "0")), 16) == 0
    return not matches if "not" in rec else matches


def parse_rule_json(data: list) -> List[RouteRule]:
    """``ip -j rule show``: the lookups this PC's own traffic goes through, in order."""
    out: List[RouteRule] = []
    for rec in sorted(data, key=lambda r: r.get("priority", 0)):
        if not rec.get("table") or rec.get("src", "all") != "all":
            continue
        if any(key.startswith(_SKIPPED_RULE_SELECTORS) for key in rec):
            continue
        try:
            if not _matches_unmarked(rec):
                continue
            dst = rec.get("dst", "all")
            destination = (
                None
                if dst == "all"
                else str(ipaddress.ip_network(f"{dst}/{rec.get('dstlen', 32)}", False))
            )
        except ValueError:
            continue
        out.append(
            RouteRule(
                table=str(rec["table"]),
                destination=destination,
                suppress_prefixlength=int(rec.get("suppress_prefixlen", -1)),
            )
        )
    return out


def parse_neigh_json(data: list) -> List[Neighbor]:
    out: List[Neighbor] = []
    for rec in data:
        ip = rec.get("dst")
        if not ip or ":" in ip:
            continue
        states = rec.get("state") or []
        if isinstance(states, str):
            states = [states]
        state = NEIGH_UNKNOWN
        for s in states:
            state = _NEIGH_STATES.get(str(s).upper(), state)
        confirmed = rec.get("confirmed")
        out.append(
            Neighbor(
                ip=ip,
                mac=normalize_mac(rec.get("lladdr")),
                state=state,
                interface=rec.get("dev"),
                confirmed_age=(
                    float(confirmed) if isinstance(confirmed, (int, float)) else None
                ),
            )
        )
    return out


_ADDR_TEXT_RE = re.compile(r"^\d+:\s+(\S+)\s+(inet6?)\s+(\S+)")


def parse_addr_text(
    addr_text: str, link_text: str = "", base: Path = SYS_NET
) -> List[Interface]:
    """Fallback for ``ip -o addr show`` / ``ip -o link show`` text output."""
    by_name: Dict[str, Interface] = {}
    links: Dict[str, Tuple[Optional[str], List[str]]] = {}
    for line in link_text.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        name = parts[1].rstrip(":").split("@")[0]
        iface = by_name.setdefault(name, Interface(name=name))
        iface.up = "LOWER_UP" in line or "state UP" in line
        iface.admin_up = "<" in line and ",UP" in line or "<UP" in line
        m = re.search(r"<([^>]*)>", line)
        flags = m.group(1).split(",") if m else []
        iface.arp = not NO_ARP_FLAGS & set(flags)
        m = re.search(r"link/(\S+)(?:\s+([0-9a-f:]{17}))?", line)
        links[name] = (m.group(1) if m else None, flags)
        if m and m.group(2):
            iface.mac = normalize_mac(m.group(2))
    for line in addr_text.splitlines():
        m = _ADDR_TEXT_RE.match(line)
        if not m:
            continue
        name, fam, cidr = m.groups()
        iface = by_name.setdefault(name, Interface(name=name))
        ip, _, plen = cidr.partition("/")
        iface.addresses.append(
            Address(ip=ip, prefixlen=int(plen or 32), family=6 if fam == "inet6" else 4)
        )
        if not link_text:
            iface.up = True  # no link info: assume an addressed NIC is usable
    for iface in by_name.values():
        iface.kind = _kind(iface.name, *links.get(iface.name, (None, [])), base)
    return list(by_name.values())


def _word_after(parts: List[str], key: str) -> Optional[str]:
    return parts[parts.index(key) + 1] if key in parts[:-1] else None


def parse_route_text(text: str) -> List[Route]:
    routes: List[Route] = []
    head: Optional[Route] = None
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        if parts[0] == "nexthop" and head is not None:
            routes.append(
                Route(
                    destination=head.destination,
                    gateway=_word_after(parts, "via"),
                    interface=_word_after(parts, "dev"),
                    metric=head.metric,
                )
            )
            continue
        dst = parts[0]
        if dst == "default":
            dst = "0.0.0.0/0"
        elif "/" not in dst:
            dst = f"{dst}/32"
        metric = _word_after(parts, "metric")
        head = Route(
            destination=dst,
            gateway=_word_after(parts, "via"),
            interface=_word_after(parts, "dev"),
            metric=int(metric) if metric and metric.isdigit() else 0,
        )
        if head.gateway or head.interface:  # else its nexthop lines follow
            routes.append(head)
    return routes


def _proc_ip(word: str) -> str:
    """``010200C0`` -> ``192.0.2.1`` on x86: /proc prints addresses in host order."""
    return socket.inet_ntoa(struct.pack("=I", int(word, 16)))


def parse_proc_route(text: str) -> List[Route]:
    """``/proc/net/route`` (the main table) when iproute2 is not installed."""
    routes: List[Route] = []
    for line in text.splitlines()[1:]:
        f = line.split()
        try:
            flags, metric, mask = int(f[3], 16), int(f[6]), int(f[7], 16)
            dst, gw = _proc_ip(f[1]), _proc_ip(f[2])
        except (IndexError, ValueError, struct.error):
            continue
        if not flags & RTF_UP:
            continue
        routes.append(
            Route(
                destination=f"{dst}/{bin(mask).count('1')}",
                gateway=gw if flags & RTF_GATEWAY else None,
                interface=None if f[0] == "*" else f[0],
                metric=metric,
            )
        )
    return routes


def parse_proc_arp(text: str) -> List[Neighbor]:
    """``/proc/net/arp`` when iproute2 is not installed (no freshness)."""
    out: List[Neighbor] = []
    for line in text.splitlines()[1:]:
        f = line.split()
        if len(f) < 6:
            continue
        try:
            flags = int(f[2], 16)
        except ValueError:
            continue
        mac = normalize_mac(f[3])
        if not flags & ATF_COM or mac == "00:00:00:00:00:00":
            state, mac = NEIGH_INCOMPLETE, None
        else:
            state = NEIGH_PERMANENT if flags & ATF_PERM else NEIGH_STALE
        out.append(Neighbor(ip=f[0], mac=mac, state=state, interface=f[5]))
    return out


def parse_neigh_text(text: str) -> List[Neighbor]:
    out: List[Neighbor] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2 or ":" in parts[0]:
            continue
        n = Neighbor(
            ip=parts[0], state=_NEIGH_STATES.get(parts[-1].upper(), NEIGH_UNKNOWN)
        )
        if "lladdr" in parts:
            n.mac = normalize_mac(parts[parts.index("lladdr") + 1])
        if "dev" in parts:
            n.interface = parts[parts.index("dev") + 1]
        out.append(n)
    return out


def parse_resolv_conf(text: str) -> List[str]:
    servers: List[str] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "nameserver":
            servers.append(parts[1])
    return servers


# --------------------------------------------------------------------------- collect


def resolvers() -> List[str]:
    servers = parse_resolv_conf(_read(RESOLV_CONF) or "")
    if servers and all(s.startswith("127.0.0.53") for s in servers):
        # systemd-resolved stub: report the real upstream servers it forwards to.
        upstream = parse_resolv_conf(_read(RESOLVED_CONF) or "")
        if upstream:
            return upstream
    return servers


def _interfaces() -> Tuple[List[Interface], str]:
    if have("ip"):
        addr = _ip_json("addr", "show")
        if addr is not None:
            return parse_addr_json(addr, SYS_NET), "linux:ip-json"
        a = run(["ip", "-o", "addr", "show"], timeout=8)
        if a.ok:
            link = run(["ip", "-o", "link", "show"], timeout=8)
            ifaces = parse_addr_text(a.stdout, link.stdout if link.ok else "", SYS_NET)
            for iface in ifaces:
                _apply_sysfs(iface, SYS_NET)
            return ifaces, "linux:ip-text"
    return read_sys_interfaces(SYS_NET), "linux:sysfs"


def _routes() -> Tuple[Optional[List[Route]], List[RouteRule]]:
    if have("ip"):
        rules = _ip_json("-4", "rule", "show")
        if rules is not None:
            data = _ip_json("-4", "route", "show", "table", "all")
            if data is not None:
                return parse_route_json(data), (
                    parse_rule_json(rules) or [RouteRule(table="main")]
                )
        data = _ip_json("route", "show")
        if data is not None:
            return parse_route_json(data), []
        res = run(["ip", "route", "show"], timeout=8)
        if res.ok:
            return parse_route_text(res.stdout), []
    text = _read(PROC_NET / "route")
    return (parse_proc_route(text) if text is not None else None), []


def collect() -> HostNetwork:
    interfaces, source = _interfaces()
    hn = HostNetwork(interfaces=interfaces, source=source, resolvers=resolvers())
    if not interfaces:
        hn.errors.append(
            "could not read the network interfaces ('ip' failed and "
            "/sys/class/net is unreadable)"
        )
    routes, hn.rules = _routes()
    if routes is None:
        hn.errors.append(
            "could not read the routing table ('ip' failed and /proc/net/route "
            "is unreadable)"
        )
    else:
        hn.routes = routes
    return hn


def neighbors() -> List[Neighbor]:
    if have("ip"):
        data = _ip_json("-s", "neigh", "show")
        if data is not None:
            return parse_neigh_json(data)
        res = run(["ip", "neigh", "show"], timeout=8)
        if res.ok:
            return parse_neigh_text(res.stdout)
    return parse_proc_arp(_read(PROC_NET / "arp") or "")


def neighbor(ip: str) -> Optional[Neighbor]:
    if have("ip"):
        data = _ip_json("-s", "neigh", "show", "to", ip)
        found = (
            parse_neigh_json(data)
            if data is not None
            else parse_neigh_text(
                run(["ip", "neigh", "show", "to", ip], timeout=5).stdout
            )
        )
    else:
        found = parse_proc_arp(_read(PROC_NET / "arp") or "")
    return next((n for n in found if n.ip == ip), None)


def link_stats() -> Dict[str, LinkStats]:
    out: Dict[str, LinkStats] = {}
    if not SYS_NET.is_dir():
        return out
    for d in SYS_NET.iterdir():
        st = read_link_stats(d.name)
        if st is not None:
            out[d.name] = st
    return out


def links() -> Dict[str, Link]:
    out: Dict[str, Link] = {}
    if not SYS_NET.is_dir():
        return out
    for d in SYS_NET.iterdir():
        drops = _read_int(d / "carrier_down_count")
        if drops is None:  # Linux before 4.16 counts both ways together
            drops = ((_read_int(d / "carrier_changes") or 0) + 1) // 2
        # An interface that is switched off has no readable carrier, and no link.
        out[d.name] = Link(_read_int(d / "carrier") == 1, drops)
    return out
