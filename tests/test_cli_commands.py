"""Tests for issue #31 (M10 phase 4): CLI command coverage.

Covers the ``netdiag`` CLI's deterministic, no-network commands, run through
``netdiag.cli.main`` like a user types them.
"""

import re

import pytest

from netdiag.cli import main


def test_netdiag_version(run_cli):
    result = run_cli(["--version"])
    assert result.exit_code == 0, result.output
    # Don't pin the number (installed dist vs in-tree __version__ differ); just
    # require a semver-like token.
    assert re.search(r"\d+\.\d+\.\d+", result.output)


def test_netdiag_help_lists_commands(run_cli):
    result = run_cli(["--help"])
    assert result.exit_code == 0
    assert "explain" in result.output


def test_netdiag_monitor_and_list_probes_are_gone(run_cli):
    for args in (["monitor"], ["list-probes"]):
        result = run_cli(args)
        assert result.exit_code == 4
        assert "No such command" in result.output


def test_netdiag_explain_no_arg_lists(run_cli):
    result = run_cli(["explain"])
    assert result.exit_code == 0, result.output
    assert "Available checks" in result.output


def test_netdiag_explain_known_probe(run_cli):
    result = run_cli(["explain", "gateway"])
    assert result.exit_code == 0, result.output
    assert "What:" in result.output
    assert "Why:" in result.output


def test_netdiag_explain_unknown_probe(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["explain", "no_such_probe"], prog_name="netdiag")
    assert exc.value.code == 4
    assert "unknown check name: no_such_probe" in capsys.readouterr().err
