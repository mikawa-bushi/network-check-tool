"""Tests for snapshot diffing and scenario parsing (no network needed)."""

import math

import pytest

from netdiag.core import InputError
from netdiag.scenario.loader import parse_scenario
from netdiag.snapshot.diff import diff_snapshots


def _snap(routes, dns, ts="t"):
    return {"captured_at_iso": ts, "sources": {"routes": routes, "dns_resolvers": dns}}


def test_snapshot_diff_detects_route_change():
    base = _snap("default via 192.168.1.1 dev eth0", "nameserver 192.168.1.1", "t0")
    cur = _snap("default via 10.8.0.1 dev tun0", "nameserver 192.168.1.1", "t1")
    d = diff_snapshots(base, cur)
    assert d.any_change
    changed = {sd.key for sd in d.changed}
    assert changed == {"routes"}
    route_diff = next(sd for sd in d.changed if sd.key == "routes")
    assert any("tun0" in line for line in route_diff.added)
    assert any("eth0" in line for line in route_diff.removed)


def test_snapshot_diff_no_change():
    base = _snap("default via 192.168.1.1 dev eth0", "nameserver 1.1.1.1")
    d = diff_snapshots(base, base)
    assert not d.any_change


def test_scenario_parse_and_config_merge():
    raw = {
        "name": "office",
        "description": "corp checks",
        "checks": [
            {"probe": "gateway"},
            {"probe": "tcp", "target": "proxy.corp.local:8080", "label": "proxy"},
            {"probe": "dns", "resolver": "10.0.0.53", "expect": "intranet.corp.local"},
        ],
    }
    sc = parse_scenario(raw)
    assert sc.name == "office"
    assert sc.probe_names == ["gateway", "tcp", "dns"]
    (one_pass,) = sc.passes()
    cfg = one_pass.config
    assert cfg["tcp_targets"] == ["proxy.corp.local:8080"]
    assert cfg["dns_name"] == "intranet.corp.local"


def test_scenario_string_shorthand():
    sc = parse_scenario({"name": "x", "checks": ["gateway", "dns"]})
    assert sc.probe_names == ["gateway", "dns"]


@pytest.mark.parametrize(
    "check, problem",
    [
        (
            {"probe": "dns", "target": "plc.invalid"},
            "unknown key: target (valid keys: label, resolver, expect, name,",
        ),
        ({"probe": "dns", "query": "plc.invalid"}, "unknown key: query"),
        ({"probe": "tcp", "targt": "192.0.2.1:502"}, "did you mean target?"),
        ({"probe": "gateway", "url": "http://192.0.2.1/"}, "unknown key: url"),
    ],
)
def test_a_check_refuses_a_key_it_would_ignore(check, problem):
    with pytest.raises(InputError) as exc:
        parse_scenario({"checks": ["interface", check]}, "line1.yaml")
    message = str(exc.value)
    assert "line1.yaml" in message and f"check #2 ({check['probe']})" in message
    assert problem in message


def test_config_refuses_a_key_nothing_reads():
    with pytest.raises(InputError) as exc:
        parse_scenario({"checks": ["interface"], "config": {"cuont": 50}}, "s.yaml")
    assert "config: unknown key: cuont (did you mean count?" in str(exc.value)


@pytest.mark.parametrize(
    "key, value",
    [
        ("count", -3),
        ("count", 0),
        ("count", 2.5),
        ("count", True),
        ("count", math.inf),
        ("tcp_attempts", 0),
        ("max_hops", "many"),
        ("interval", 0),
        ("interval", math.inf),
        ("ping_timeout", "abc"),
        ("ping_timeout", math.nan),
        ("duration", "10m"),
        ("dns_timeout", -1),
        ("tls_timeout", [5]),
    ],
)
@pytest.mark.parametrize("place", ["config", "check"])
def test_a_setting_refuses_a_number_it_cannot_use(place, key, value):
    if place == "config":
        raw = {"checks": ["interface"], "config": {key: value}}
    else:
        raw = {"checks": [{"probe": "interface", key: value}]}
    with pytest.raises(InputError) as exc:
        parse_scenario(raw, "s.yaml")
    assert f"{key} must be" in str(exc.value) and repr(value) in str(exc.value)


def test_settings_that_are_numbers_load_however_they_are_written():
    raw = {
        "config": {"count": "50", "interval": 1, "ping_timeout": "0.5"},
        "checks": [{"probe": "traceroute", "max_hops": 5.0, "count": None}],
    }
    sc = parse_scenario(raw)
    config = {**sc.config, **sc.passes()[0].config}
    assert config == {"count": 50, "interval": 1, "ping_timeout": 0.5, "max_hops": 5}


def test_the_address_for_icmp_may_stand_in_config():
    raw = {"checks": ["icmp"], "config": {"target": "192.0.2.1"}}
    assert parse_scenario(raw).config == {"target": "192.0.2.1"}
