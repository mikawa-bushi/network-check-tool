"""``netdiag snapshot``: real changes, and only real changes."""

import importlib
import json

import pytest

from netdiag import netinfo
from netdiag.cli import main
from netdiag.core.util import CommandResult
from netdiag.netinfo.model import (
    KIND_ETHERNET,
    KIND_VIRTUAL,
    Address,
    HostNetwork,
    Interface,
    Neighbor,
    Route,
)

cap = importlib.import_module("netdiag.snapshot.capture")


def _run(capsys, *args, lang="en"):
    with pytest.raises(SystemExit) as exc:
        main(["--lang", lang, "snapshot", *args], prog_name="netdiag")
    out = capsys.readouterr()
    return exc.value.code, out.out, out.err


def test_unsupported_os_refuses_instead_of_saving_an_empty_snapshot(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(cap, "os_name", lambda: "other")
    monkeypatch.setattr(cap, "DEFAULT_DIR", tmp_path)
    code, _, err = _run(capsys, "save", "x")
    assert code == 4 and "not supported" in err
    assert not (tmp_path / "x.json").exists()


def _linux_host(gateway="192.0.2.1"):
    return HostNetwork(
        source="linux:ip-json",
        interfaces=[
            Interface(
                name="eth0",
                kind=KIND_ETHERNET,
                up=True,
                mtu=1500,
                speed_mbps=1000.0,
                mac="00:26:92:aa:bb:cc",
                addresses=[
                    Address("192.0.2.10", 24, flags=["dhcp"]),
                    Address("2001:db8:1::abcd", 64, family=6),
                ],
            )
        ],
        routes=[Route("0.0.0.0/0", gateway=gateway, interface="eth0", metric=100)],
        resolvers=["192.0.2.53"],
    )


@pytest.fixture
def linux_pc(monkeypatch, tmp_path):
    state = {
        "hn": _linux_host(),
        "neigh": [Neighbor("192.0.2.1", "cc:1a:fa:c0:a0:6e", "reachable")],
        "ip -6 route show": "2001:db8:1::/64 dev eth0 proto ra metric 100 "
        "expires 1795sec pref medium\n",
        "ss -Htln": "LISTEN 0 4096 127.0.0.53%lo:53 0.0.0.0:*\n"
        "LISTEN 0 128 0.0.0.0:22 0.0.0.0:*\n",
    }
    monkeypatch.setattr(cap, "os_name", lambda: "linux")
    monkeypatch.setattr(netinfo, "collect", lambda: state["hn"])
    monkeypatch.setattr(netinfo, "neighbors", lambda: state["neigh"])

    def fake_run(args, timeout=10.0):
        key = " ".join(a for a in args if not a.startswith("net.ipv4"))
        text = state.get(key, "net.ipv4.ip_forward = 0\n")
        return CommandResult(True, 0, text, "", True)

    monkeypatch.setattr(cap, "run", fake_run)
    monkeypatch.setattr(cap, "_read", lambda path: None)
    monkeypatch.setattr(cap, "DEFAULT_DIR", tmp_path)
    return state


def test_linux_lifetimes_states_and_column_widths_are_not_changes(linux_pc, capsys):
    assert _run(capsys, "save", "ok")[0] == 0
    linux_pc["hn"].interfaces[0].addresses[1] = Address(
        "2001:db8:1::9999", 64, family=6
    )
    linux_pc["neigh"] = [Neighbor("192.0.2.1", "cc:1a:fa:c0:a0:6e", "stale")]
    linux_pc["ip -6 route show"] = linux_pc["ip -6 route show"].replace("1795", "1790")
    linux_pc["ss -Htln"] = (
        "LISTEN 0   128   0.0.0.0:22                 0.0.0.0:*\n"
        "LISTEN 3   4096  127.0.0.53%lo:53           0.0.0.0:*\n"
    )
    code, out, _ = _run(capsys, "diff", "ok")
    assert code == 0, out


def test_linux_gateway_and_dns_changes_are_reported(linux_pc, capsys):
    assert _run(capsys, "save", "ok")[0] == 0
    linux_pc["hn"] = _linux_host(gateway="192.0.2.254")
    linux_pc["hn"].resolvers = ["198.51.100.53"]
    code, out, _ = _run(capsys, "diff", "ok", "--format", "json")
    assert code == 2
    changed = {c["key"] for c in json.loads(out)["changed"]}
    assert changed == {"routes", "dns_resolvers"}


def test_a_source_unreadable_at_one_end_is_not_compared(linux_pc, capsys, monkeypatch):
    real = cap.run
    monkeypatch.setattr(
        cap,
        "run",
        lambda args, timeout=10.0: (
            CommandResult(False, 127, "", "", False) if args[0] == "ss" else real(args)
        ),
    )
    assert _run(capsys, "save", "ok")[0] == 0
    monkeypatch.setattr(cap, "run", real)
    linux_pc["ss -Htln"] = "LISTEN 0 128 0.0.0.0:22 0.0.0.0:*\n"
    code, out, _ = _run(capsys, "diff", "ok")
    assert code == 3
    assert "no configuration changes" in out
    assert "? Listening sockets: not compared (it could not be read when saved)" in out


@pytest.mark.parametrize("name", ["2026/11/13", "a\\b", "..", "x:y"])
def test_bad_snapshot_names_are_usage_errors(linux_pc, capsys, name):
    code, _, err = _run(capsys, "save", name)
    assert code == 4 and "cannot be a snapshot name" in err


@pytest.mark.parametrize(
    "content, problem",
    [
        ('{"version": 2, "sources": {"routes": "defa', "is damaged"),
        ('{"version": 1, "sources": {"routes": "default via x"}}', "older netdiag"),
    ],
)
def test_damaged_or_old_snapshots_are_usage_errors(
    linux_pc, capsys, tmp_path, content, problem
):
    (tmp_path / "s.json").write_text(content, encoding="utf-8")
    code, _, err = _run(capsys, "diff", "s")
    assert code == 4 and problem in err and "Traceback" not in err


def test_missing_snapshot_is_a_usage_error(linux_pc, capsys):
    code, _, err = _run(capsys, "diff", "nope")
    assert code == 4 and "no snapshot named 'nope'" in err
    assert "saved:" not in err


def test_a_missing_snapshot_names_the_saved_ones(linux_pc, capsys):
    for name in ("monday", "ok"):
        assert _run(capsys, "save", name)[0] == 0
    code, _, err = _run(capsys, "diff")
    assert code == 4 and "no snapshot named 'default' (saved: monday, ok)" in err


def test_a_device_answering_with_another_mac_is_a_change(linux_pc, capsys):
    assert _run(capsys, "save", "ok")[0] == 0
    linux_pc["neigh"] = [Neighbor("192.0.2.1", "00:0e:c6:01:02:03", "reachable")]
    code, out, _ = _run(capsys, "diff", "ok")
    assert code == 2
    assert "+ 192.0.2.1 00:0e:c6:01:02:03" in out


def test_japanese_headings(linux_pc, capsys):
    assert _run(capsys, "save", "ok")[0] == 0
    linux_pc["hn"] = _linux_host(gateway="192.0.2.254")
    code, out, _ = _run(capsys, "diff", "ok", lang="ja")
    assert code == 2
    assert "■ ルーティング表（IPv4）" in out


def test_save_refuses_and_exits_3_when_nothing_could_be_read(
    linux_pc, capsys, tmp_path
):
    linux_pc["hn"] = HostNetwork(source="linux", errors=["ip: command failed"])
    code, out, err = _run(capsys, "save", "empty")
    assert code == 3
    assert "nothing was saved" in err and "Traceback" not in err
    assert not (tmp_path / "empty.json").exists()


class _DockerPc:
    """A PC with Docker, as iproute2 and ``/sys/class/net`` show it."""

    def __init__(self, state, sys_net):
        self.state, self.sys_net = state, sys_net
        self.idle_routes6 = state["ip -6 route show"]
        self.run_containers()

    def _sysfs(self, name, *folders, uevent=""):
        for folder in folders:
            (self.sys_net / name / folder).mkdir(parents=True, exist_ok=True)
        (self.sys_net / name / "uevent").write_text(f"{uevent}INTERFACE={name}\n")

    def _bridge(self, name, ports):
        self._sysfs(name, "bridge", "brif", uevent="DEVTYPE=bridge\n")
        for port in (self.sys_net / name / "brif").iterdir():
            port.rmdir()
        for port in ports:
            self._sysfs(name, f"brif/{port}")

    def run_containers(self, *veths, mtu=1500, subnet="172.17.0.1"):
        hn = _linux_host()
        hn.interfaces.append(
            Interface(
                name="docker0",
                kind=KIND_VIRTUAL,
                up=bool(veths),
                mtu=mtu,
                speed_mbps=10000.0 if veths else None,
                mac="02:42:00:00:00:01",
                addresses=[
                    Address(subnet, 16),
                    Address("fe80::42:ff:fe00:1", 64, family=6),
                ],
            )
        )
        linkdown = "" if veths else " linkdown"
        routes6 = f"fe80::/64 dev docker0 proto kernel metric 256{linkdown}\n"
        for n, veth in enumerate(veths):
            hn.interfaces.append(
                Interface(
                    name=veth,
                    kind=KIND_VIRTUAL,
                    up=True,
                    mtu=mtu,
                    mac=f"4e:00:00:00:00:{n:02x}",
                    addresses=[Address(f"fe80::{n + 1}", 64, family=6)],
                )
            )
            routes6 += f"fe80::/64 dev {veth} proto kernel metric 256\n"
            self._sysfs(veth, "brport")
        self._bridge("docker0", veths)
        self.state["hn"] = hn
        self.state["ip -6 route show"] = self.idle_routes6 + routes6
        self.state["neigh"] = [
            Neighbor("192.0.2.1", "cc:1a:fa:c0:a0:6e", "reachable", "eth0"),
            *(
                Neighbor(
                    f"172.17.0.{n + 2}",
                    f"de:{n:02x}:00:00:00:{len(veths):02x}",
                    "reachable",
                    "docker0",
                )
                for n in range(len(veths))
            ),
        ]


@pytest.fixture
def docker_pc(linux_pc, monkeypatch, tmp_path):
    sys_net = tmp_path / "sys"
    monkeypatch.setattr(cap, "SYS_NET", sys_net)
    monkeypatch.setattr(
        cap, "_read", lambda p: p.read_text() if sys_net in p.parents else None
    )
    return _DockerPc(linux_pc, sys_net)


@pytest.mark.parametrize(
    "before, after",
    [
        ([], ["veth5a9008f"]),
        (["veth5a9008f"], []),
        (["veth5a9008f"], ["vethb01c2d3", "vethe4f5a6b"]),
    ],
    ids=["start", "stop", "replace"],
)
def test_containers_that_come_and_go_are_not_changes(docker_pc, capsys, before, after):
    docker_pc.run_containers(*before)
    assert _run(capsys, "save", "ok")[0] == 0
    docker_pc.run_containers(*after)
    code, out, _ = _run(capsys, "diff", "ok")
    assert code == 0, out


def test_a_snapshot_from_0_7_1_taken_with_a_container_still_compares(
    docker_pc, capsys, tmp_path
):
    docker_pc.run_containers("veth5a9008f")
    assert _run(capsys, "save", "ok")[0] == 0
    saved = tmp_path / "ok.json"
    snap = json.loads(saved.read_text(encoding="utf-8"))
    for key in ("container_ports", "container_bridges"):
        del snap[key]
    saved.write_text(json.dumps(snap), encoding="utf-8")
    docker_pc.run_containers()
    code, out, _ = _run(capsys, "diff", "ok")
    assert code == 0, out


def test_a_new_subnet_on_the_container_bridge_is_a_change(docker_pc, capsys):
    assert _run(capsys, "save", "ok")[0] == 0
    docker_pc.run_containers("veth5a9008f", subnet="192.0.2.1", mtu=1400)
    code, out, _ = _run(capsys, "diff", "ok", "--format", "json")
    assert code == 2
    changed = {c["key"]: c for c in json.loads(out)["changed"]}
    assert set(changed) == {"interfaces", "addresses"}
    assert changed["addresses"]["added"] == ["docker0 192.0.2.1/16"]
    assert changed["interfaces"]["added"] == [
        "docker0: up 10000 Mb/s mtu 1400 mac 02:42:00:00:00:01"
    ]


def test_a_bridge_with_a_network_card_still_reports_its_link(docker_pc, capsys):
    docker_pc._bridge("docker0", ["eth0"])
    assert _run(capsys, "save", "ok")[0] == 0
    docker_pc.state["hn"].interfaces[1].up = True
    code, out, _ = _run(capsys, "diff", "ok", "--format", "json")
    assert code == 2
    assert [c["key"] for c in json.loads(out)["changed"]] == ["interfaces"]


def test_a_virtual_adapter_with_an_address_of_its_own_is_configuration(
    docker_pc, capsys
):
    assert _run(capsys, "save", "ok")[0] == 0
    docker_pc.run_containers("veth5a9008f")
    docker_pc.state["hn"].interfaces[2].addresses = [Address("198.51.100.1", 24)]
    code, out, _ = _run(capsys, "diff", "ok")
    assert code == 2 and "veth5a9008f 198.51.100.1/24" in out


def test_a_vlan_added_to_the_container_bridge_is_a_change(docker_pc, capsys):
    assert _run(capsys, "save", "ok")[0] == 0
    docker_pc.run_containers("eth0.10")
    docker_pc._sysfs("eth0.10", "brport", uevent="DEVTYPE=vlan\n")
    code, out, _ = _run(capsys, "diff", "ok")
    assert code == 2 and "+ eth0.10: up" in out
