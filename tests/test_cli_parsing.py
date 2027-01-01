"""The command line as users see it: help layout, usage errors, parsing rules.

netdiag reads its own command line (``netdiag/cli/_parser.py``). These tests
pin the output that click used to produce, so a change to the parser cannot
change it unnoticed.
"""

import pytest

import netdiag.measure as measure
from netdiag.measure import PingStats


@pytest.fixture(autouse=True)
def _terminal_80_columns(monkeypatch):
    monkeypatch.setenv("COLUMNS", "80")


@pytest.fixture
def nothing_runs(monkeypatch):
    """A value that gets past the command line fails the test at once."""
    import netdiag.runner as runner
    import netdiag.scan as scan
    import netdiag.soak as soak

    def ran(*args, **kwargs):
        raise AssertionError("the command started to measure")

    monkeypatch.setattr(measure, "ping", ran)
    monkeypatch.setattr(runner, "run_check", ran)
    monkeypatch.setattr(scan, "scan", ran)
    monkeypatch.setattr(soak, "run_soak", ran)


def test_help_page_layout(run_cli):
    res = run_cli(["peer", "test", "--help"])
    assert res.exit_code == 0
    assert res.stdout == (
        "Usage: netdiag peer test [OPTIONS] ADDRESS\n"
        "\n"
        "  ADDRESS の応答役に対してロス・ジッタ・スループットを測定 / Measure against a peer.\n"
        "\n"
        "  終了コード: 0 = 正常, 1 = ロス 5% 以上・経路なし, 3 = 測定できなかった\n"
        "\n"
        "Options:\n"
        "  --port INTEGER RANGE            [1<=x<=65535]\n"
        "  --count INTEGER RANGE           UDP probes for loss/jitter.  [x>=1]\n"
        "  --throughput / --no-throughput\n"
        "  -h, --help                      Show this message and exit.\n"
    )


def test_command_list_cuts_a_long_description(run_cli):
    res = run_cli(["--help"])
    assert res.exit_code == 0
    assert (
        "\n  scenario  シナリオファイル（YAML/JSON/TOML）どおりに診断"
        " / Run a declarative diagnosis...\n" in res.stdout
    )


def test_usage_error_layout(run_cli):
    res = run_cli(["check", "--bogus"])
    assert res.exit_code == 4
    assert res.stdout == ""
    assert res.stderr == (
        "Usage: netdiag check [OPTIONS] [TARGET]...\n"
        "Try 'netdiag check --help' for help.\n"
        "\n"
        "Error: No such option '--bogus'. Did you mean '--jobs'?\n"
    )


def test_a_group_alone_shows_its_help_on_stderr(run_cli):
    res = run_cli(["snapshot"])
    assert res.exit_code == 4
    assert res.stdout == ""
    assert res.stderr == (
        "Usage: netdiag snapshot [OPTIONS] COMMAND [ARGS]...\n"
        "\n"
        "  設定のスナップショット保存と差分 / Save and diff configuration snapshots.\n"
        "\n"
        "Options:\n"
        "  -h, --help  Show this message and exit.\n"
        "\n"
        "Commands:\n"
        "  diff  保存時と現在の設定の差分 / Diff against now.\n"
        "  list  保存済みスナップショットの一覧 / List saved snapshots.\n"
        "  save  現在のネットワーク設定を保存（正常なときに）/ Save the current configuration.\n"
    )


@pytest.fixture
def pings(monkeypatch):
    """The arguments ``netdiag ping`` measured with."""
    calls = []

    def fake_ping(host, **kw):
        calls.append((host, kw))
        return PingStats(
            target=host, sent=3, received=3, rtts_ms=[0.5] * 3, method="icmp-socket"
        )

    monkeypatch.setattr(measure, "ping", fake_ping)
    return calls


@pytest.mark.parametrize(
    "args",
    [
        ["ping", "-c3", "-i0.5", "192.168.001.010"],
        ["ping", "192.168.1.10", "--count=3", "--interval", "0.5"],
        ["ping", "--count", "9", "--count", "3", "-i", "0.5", "192.168.1.10"],
        ["--lang", "en", "ping", "-i", "0.5", "-c", "3", "--", "192.168.1.10"],
    ],
)
def test_options_attach_repeat_and_mix_with_arguments(run_cli, pings, args):
    assert run_cli(args).exit_code == 0
    assert pings == [("192.168.1.10", {"count": 3, "interval": 0.5, "timeout": 1.0})]


@pytest.mark.parametrize(
    "args, last_line, shows_usage",
    [
        (["ping", "-c"], "Error: Option '-c' requires an argument.", False),
        (
            ["ping", "--json=1", "h"],
            "Error: Option '--json' does not take a value.",
            False,
        ),
        (["ping", "h", "x"], "Error: Got unexpected extra argument (x)", True),
        (
            ["ping", "-c", "0", "h"],
            "Error: Invalid value for '--count' / '-c': 0 is not in the range x>=1.",
            True,
        ),
        (["ping"], "Error: Missing argument 'HOST'.", True),
    ],
)
def test_parse_errors(run_cli, pings, args, last_line, shows_usage):
    res = run_cli(args)
    assert res.exit_code == 4 and pings == []
    lines = res.stderr.splitlines()
    assert lines[-1] == last_line
    assert lines[0].startswith("Usage: netdiag ping ") == shows_usage


def test_help_is_answered_before_values_are_checked(run_cli, pings):
    res = run_cli(["ping", "-c", "abc", "-h"])
    assert res.exit_code == 0 and res.stdout.startswith("Usage: netdiag ping ")
    res = run_cli(["-vh"])
    assert res.exit_code == 0 and res.stdout.startswith("Usage: netdiag [OPTIONS]")
    assert pings == []


def test_a_leftover_completion_hook_gets_nothing(run_cli, monkeypatch):
    monkeypatch.setenv("_NETDIAG_COMPLETE", "bash_source")
    ran = []
    monkeypatch.setattr("netdiag.runner.run_check", lambda *a, **kw: ran.append(a))
    res = run_cli([])
    assert (res.exit_code, res.stdout, res.stderr, ran) == (0, "", "", [])


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "1e999"])
@pytest.mark.parametrize(
    "args",
    [
        ["ping", "192.0.2.1", "--interval"],
        ["ping", "192.0.2.1", "--timeout"],
        ["check", "192.0.2.1", "--no-host", "--interval"],
        ["check", "192.0.2.1", "--no-host", "--timeout"],
        ["check", "192.0.2.1", "--no-host", "--duration"],
        ["scan", "192.0.2.1", "--timeout"],
        ["soak", "192.0.2.1", "--interval"],
    ],
    ids=lambda args: args[0] + args[-1],
)
def test_a_number_of_seconds_has_to_be_finite(run_cli, nothing_runs, args, value):
    res = run_cli([*args[:-1], f"{args[-1]}={value}"])
    assert res.exit_code == 4, res.stderr
    assert args[-1] in res.stderr.splitlines()[-1]


@pytest.mark.parametrize(
    "option",
    ["--count=0", "--count=-5", "--timeout=0", "--timeout=-1", "--max-hosts=0"],
)
def test_scan_refuses_numbers_it_cannot_sweep_with(run_cli, nothing_runs, option):
    res = run_cli(["scan", "192.0.2.1", option])
    assert res.exit_code == 4, res.stderr
    assert "is not in the range" in res.stderr.splitlines()[-1]
