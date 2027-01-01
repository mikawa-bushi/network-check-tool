"""Third-party probe discovery via entry points.

Keeps the core stdlib-only while letting heavier or site-specific probes ship as
separate packages. A plugin package declares, in its own pyproject:

    [project.entry-points."netdiag.probes"]
    my_probe = "mypkg.module"

Importing the named module is enough — its ``@register`` decorators add the
probes to the global registry, exactly like the built-ins.
"""

from __future__ import annotations

import contextlib
import sys
from importlib.metadata import entry_points

ENTRY_POINT_GROUP = "netdiag.probes"


def load_plugins() -> None:
    """Import every registered plugin module, skipping any that fails to load.

    What one prints goes to stderr: stdout is for the report or, in ``netdiag
    mcp``, for messages, and a stray line makes either unreadable for a program.
    """
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        try:
            with contextlib.redirect_stdout(sys.stderr):
                target = ep.load()
                # If the entry point is a module, importing already ran @register.
                if callable(target):
                    target()
        except Exception:  # never let a plugin break the tool
            pass
