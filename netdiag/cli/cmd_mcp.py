"""``netdiag mcp``: let an AI agent run netdiag."""

from __future__ import annotations

import sys

from ..i18n import Text, tr
from ._app import cli, echo

_HELP_JA = """AIエージェントから netdiag を使うためのMCPサーバー。

標準入出力で通信します。人が端末で実行するものではなく、AIエージェントが起動します。

\b
登録の例（Claude Code）:
  claude mcp add netdiag -- netdiag mcp

点検・Webの応答時間・機器の一覧・ping・連続測定・保存した設定との比較ができます。
ファイルは書き込みません。
結果のIPアドレス・MACアドレス・ホスト名は、エージェントが使うAIサービスに送られます。
"""

_HELP_EN = """MCP server that lets an AI agent use netdiag.

It talks on stdin and stdout. The agent starts it, not a person in a terminal.

\b
To register it, for example in Claude Code:
  claude mcp add netdiag -- netdiag mcp

The agent can check, time a URL, scan, ping, soak and compare with a saved
snapshot. The server writes no files. The IP addresses, MAC addresses and host
names in the results go to the AI service that the agent uses.
"""


@cli.command(help=Text(_HELP_JA, _HELP_EN))
def mcp():
    from ..mcp import serve

    if sys.stdin is not None and sys.stdin.isatty():
        echo(
            tr(
                "これはAIエージェントが起動するコマンドです。登録の例: "
                "claude mcp add netdiag -- netdiag mcp\n"
                "入力を待っています。Ctrl-C で終了します。",
                "An AI agent starts this command. To register it, for example: "
                "claude mcp add netdiag -- netdiag mcp\n"
                "Waiting for messages on stdin. Ctrl-C ends it.",
            ),
            err=True,
        )
    serve()
