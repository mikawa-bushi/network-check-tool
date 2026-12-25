"""Shared test setup.

* Pin the display language to English; tests that check Japanese output set it
  explicitly.
* Reset process-wide caches (language, network snapshot, OUI table) between
  tests so fakes installed by one test never leak into another.
* ``run_cli`` runs a netdiag command line in this process.
"""

import os
from dataclasses import dataclass
from typing import List

os.environ["NETDIAG_LANG"] = "en"

import pytest  # noqa: E402

from netdiag import i18n, netinfo, oui  # noqa: E402
from netdiag.cli import main  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_process_state(monkeypatch):
    monkeypatch.setenv("NETDIAG_LANG", "en")
    i18n.set_language("en")
    netinfo.clear_cache()
    oui.reset()
    yield
    i18n.set_language("en")
    netinfo.clear_cache()
    oui.reset()


@pytest.fixture
def ja():
    """Render in Japanese for the duration of a test."""
    i18n.set_language("ja")
    yield
    i18n.set_language("en")


@dataclass
class CliResult:
    """What a netdiag command line printed, and its exit code."""

    exit_code: int
    stdout: str
    stderr: str

    @property
    def output(self) -> str:
        return self.stdout + self.stderr


@pytest.fixture
def run_cli(capsys):
    """Run ``netdiag ARGS`` through ``netdiag.cli.main``, as a user types it."""

    def run(args: List[str]) -> CliResult:
        capsys.readouterr()
        with pytest.raises(SystemExit) as exc:
            main(list(args), prog_name="netdiag")
        out, err = capsys.readouterr()
        return CliResult(int(exc.value.code), out, err)

    return run
