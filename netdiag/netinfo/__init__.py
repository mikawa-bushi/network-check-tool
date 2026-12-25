"""This host's network configuration, collected once per run, for any OS.

Probes ask questions of a :class:`HostNetwork` snapshot ("which NIC reaches
192.168.3.39?", "is there a default gateway?") instead of shelling out and
parsing on their own. Collection is OS-specific (``linux``/``macos``
modules); everything above this package is OS-neutral.
"""

from __future__ import annotations

import socket
import threading
import time
from typing import Dict, List, Optional, Tuple

from ..core.util import os_name
from .model import (
    KIND_ETHERNET,
    KIND_LOOPBACK,
    KIND_OTHER,
    KIND_VIRTUAL,
    KIND_WIFI,
    Address,
    HostNetwork,
    Interface,
    Link,
    LinkStats,
    Neighbor,
    Route,
    RouteDecision,
    RouteRule,
    normalize_mac,
)

__all__ = [
    "Address",
    "HostNetwork",
    "Interface",
    "Link",
    "LinkStats",
    "Neighbor",
    "Route",
    "RouteDecision",
    "RouteRule",
    "KIND_ETHERNET",
    "KIND_WIFI",
    "KIND_LOOPBACK",
    "KIND_VIRTUAL",
    "KIND_OTHER",
    "collect",
    "snapshot",
    "neighbors",
    "neighbor",
    "link_stats",
    "links",
    "source_ip_for",
    "normalize_mac",
]


def _backend():
    if os_name() == "macos":
        from . import macos as mod
    else:
        from . import linux as mod
    return mod


def collect() -> HostNetwork:
    """Collect a fresh snapshot (never raises; problems land in ``errors``)."""
    try:
        return _backend().collect()
    except Exception as e:  # a collector bug must not abort a diagnosis
        return HostNetwork(source=os_name(), errors=[f"collection failed: {e}"])


_cache_lock = threading.Lock()
_cached: Optional[Tuple[HostNetwork, float]] = None  # (snapshot, monotonic time)
SNAPSHOT_TTL = 5.0


def snapshot() -> HostNetwork:
    """A recent snapshot shared by all probes of one run (cached briefly).

    Several probes asking within a few seconds share one collection.
    """
    global _cached
    with _cache_lock:
        if _cached is None or time.monotonic() - _cached[1] > SNAPSHOT_TTL:
            _cached = (collect(), time.monotonic())
        return _cached[0]


def clear_cache() -> None:
    global _cached
    with _cache_lock:
        _cached = None


def neighbors() -> List[Neighbor]:
    try:
        return _backend().neighbors()
    except Exception:
        return []


def neighbor(ip: str) -> Optional[Neighbor]:
    """Current ARP/neighbour entry for *ip* (None if it cannot be determined)."""
    try:
        return _backend().neighbor(ip)
    except Exception:
        return None


def link_stats() -> Dict[str, LinkStats]:
    """Current per-interface counters (cheap; used for before/after deltas)."""
    try:
        return _backend().link_stats()
    except Exception:
        return {}


def links() -> Dict[str, Link]:
    """The link of every interface right now (cheap); empty where it is not known."""
    try:
        return _backend().links()
    except Exception:
        return {}


def source_ip_for(target_ip: str) -> Optional[str]:
    """Local address the OS would use to reach *target_ip* (sends no packet)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((target_ip, 9))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()
