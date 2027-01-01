"""An MCP server on stdin and stdout, so AI agents can call netdiag as tools.

``tools`` holds the tools and turns their arguments into netdiag command lines;
``server`` speaks the protocol and runs those command lines.
"""

from .server import serve

__all__ = ["serve"]
