"""``netdiag check`` (this PC + devices) and ``netdiag ping``."""

from __future__ import annotations

import sys
from typing import List

from ..core import InputError
from ..i18n import Text, tr
from ..inventory import (
    Device,
    InventoryError,
    load_devices,
    normalize_host,
    parse_ports,
    parse_target_spec,
)
from ._app import (
    HttpUrl,
    Progress,
    _build_config,
    _split_csv,
    check_view,
    cli,
    color_wanted,
    echo,
    format_from_path,
    log_file_apart_from,
    output_path,
    write_check_report,
)
from ._parser import (
    BadParameter,
    Choice,
    File,
    FloatRange,
    IntRange,
    UsageError,
    argument,
    option,
)


def effective_interval(interval) -> float:
    """Seconds between pings as actually sent on this PC.

    Without a precise pinger the OS ``ping`` sets the pace, so a ``--duration``
    must be converted with that cadence.
    """
    from ..measure import precise_ping_available
    from ..measure.icmp import SYSTEM_PING_CADENCE

    wanted = interval or 0.2
    if precise_ping_available():
        return wanted
    return max(wanted, SYSTEM_PING_CADENCE)


def _collect_devices(targets, device_files, ports) -> List[Device]:
    log_file_apart_from(device_files)
    devices: List[Device] = []
    try:
        extra = parse_ports(list(ports)) if ports else []
        for path in device_files:
            devices.extend(load_devices(path))
        for spec in targets:
            devices.append(parse_target_spec(spec))
    except InventoryError as e:
        raise UsageError(str(e)) from e
    for d in devices:
        for p in extra:
            if p not in d.ports:
                d.ports.append(p)
    return devices


def _host(value):
    """A host from the command line, read like a ledger cell: ``192.168.001.010``
    is ``192.168.1.10``, not the octal address the OS resolver would make of it."""
    if value is None:
        return None
    try:
        return normalize_host(value)
    except InventoryError as e:
        raise BadParameter(str(e)) from e


#: The checks of this PC that an option is for. Without them it does nothing.
_USED_BY = {
    "--external-ip": ("external", "gateway", "traceroute"),
    "--dns-name": ("dns", "dualstack"),
    "--tcp": ("tcp",),
    "--http-url": ("http", "tls"),
}


def _refuse_unused(given: List[str], selected: List[str], no_host: bool) -> None:
    """Refuse an option of *given* that would measure nothing. A report without
    the test that was asked for reads as if the test had passed."""
    for name in given:
        if no_host:
            raise UsageError(
                tr(
                    f"{name} はこのPCからの確認に使うため、--no-host とは一緒に使えません。",
                    f"{name} is for the checks of this PC, which --no-host leaves out.",
                )
            )
        checks = _USED_BY.get(name)
        if checks and not set(checks) & set(selected):
            raise UsageError(
                tr(
                    f"{name} を使うチェック（{', '.join(checks)}）が "
                    "--only か --skip で対象外になっています。",
                    f"{name} is for the checks {', '.join(checks)}, which --only or "
                    "--skip leaves out.",
                )
            )


_COUNT = IntRange(min=1)
_SECONDS = FloatRange(min=0, min_open=True)

_CHECK_HELP_JA = """このPCと機器のネットワークを診断します。

\b
TARGET の書き方:  192.168.3.39  /  192.168.3.39:502  /  PLC1=192.168.3.39:modbus,4840

\b
終了コード:
  0    正常
  1    異常あり
  2    注意のみ（すべて測定できた）
  3    測定できなかった項目あり（異常はなし）
  4    指定の誤り（オプション・チェック名・入力ファイル・保存先）
  5    内部エラー
  130  Ctrl-C で中断
"""

_CHECK_HELP_EN = """Diagnose this PC and devices.

\b
TARGET:  192.168.3.39  /  192.168.3.39:502  /  PLC1=192.168.3.39:modbus,4840

\b
Exit codes:
  0    healthy
  1    a problem was found
  2    warnings only, and everything wanted was measured
  3    incomplete: no problem found, but something could not be measured
  4    usage error (option, check name, input file, output path)
  5    internal error
  130  interrupted with Ctrl-C
"""


@cli.command(help=Text(_CHECK_HELP_JA, _CHECK_HELP_EN))
@argument("targets", nargs=-1, metavar="[TARGET]...")
@option(
    "-f",
    "--file",
    "device_files",
    type=File(exists=True),
    multiple=True,
    help=Text(
        "機器台帳（CSV・YAML・JSON・TOML）。Excelで保存したCSVもそのまま読めます",
        "Device list (CSV/YAML/JSON/TOML); Excel-saved CSV works as-is.",
    ),
)
@option(
    "-p",
    "--port",
    "ports",
    multiple=True,
    help=Text(
        "全機器で確認するTCPポート（番号 または modbus/enip/opcua/s7/melsoft/fins など）",
        "TCP port to check on every device (number or modbus/enip/opcua/s7/melsoft/fins ...).",
    ),
)
@option(
    "--count",
    type=_COUNT,
    default=None,
    help=Text(
        "1台あたりのping回数（既定 10。OSのpingコマンドで測るときは 5）。断続的な不調は 100〜300 で測ると確実です",
        "Pings per target (default 10, or 5 when the system ping command is used). Use 100-300 to catch intermittent loss.",
    ),
)
@option(
    "--interval",
    type=_SECONDS,
    default=None,
    help=Text("ping間隔[秒]（既定 0.2）", "Seconds between pings (default 0.2)."),
)
@option(
    "--duration",
    type=_SECONDS,
    default=None,
    help=Text(
        "測定時間[秒]。指定すると回数 = 時間 ÷ 間隔",
        "Measure for this many seconds (count = duration / interval).",
    ),
)
@option(
    "--timeout",
    "ping_timeout",
    type=_SECONDS,
    default=None,
    help=Text(
        "1回のping応答待ち[秒]（既定 1.0）",
        "Seconds to wait for each reply (default 1.0).",
    ),
)
@option(
    "--internet",
    is_flag=True,
    help=Text(
        "インターネット接続（外部到達・DNS・IPv6）も確認する。閉じた設備ネットワークでは不要",
        "Also check internet access (external, DNS, IPv6). Not needed on closed equipment networks.",
    ),
)
@option(
    "--external-ip",
    callback=_host,
    help=Text(
        "外部到達確認に使うIP（指定すると --internet）",
        "Off-LAN IP for the reachability check (implies --internet).",
    ),
)
@option(
    "--dns-name",
    help=Text(
        "名前解決確認に使うホスト名（指定すると --internet）",
        "Hostname for the DNS check (implies --internet).",
    ),
)
@option(
    "--tcp",
    multiple=True,
    metavar="HOST:PORT",
    help=Text(
        "このPCから確認するTCPサービス（複数可）",
        "TCP service(s) to test from this PC. Repeatable.",
    ),
)
@option(
    "--http-url",
    type=HttpUrl(),
    help=Text(
        "HTTP/TLSの段階別タイミングを測るURL",
        "URL for the HTTP/TLS phase-timing check.",
    ),
)
@option(
    "--only",
    help=Text(
        "実行するチェックをカンマ区切りで限定",
        "Comma-separated probe names to run exclusively.",
    ),
)
@option(
    "--skip",
    help=Text(
        "省略するチェック（カンマ区切り）", "Comma-separated probe names to skip."
    ),
)
@option(
    "--format",
    "fmt",
    type=Choice(["text", "json", "html", "csv"]),
    default=None,
    help=Text(
        "出力形式（-o の拡張子からも判定）",
        "Output format (also inferred from -o's extension).",
    ),
)
@option(
    "-o",
    "--output",
    type=File(allow_dash=True),
    help=Text(
        "レポートをファイルに保存（- は標準出力）",
        "Write the report to a file (- for stdout).",
    ),
)
@option(
    "--all",
    "show_all",
    is_flag=True,
    help=Text("対象外の項目も表示", "Also show not-applicable checks."),
)
@option(
    "--reasoning",
    is_flag=True,
    help=Text(
        "診断エンジンの推論過程を表示（-v はログ用で別物）",
        "Show the engine's step-by-step reasoning in the report. "
        "(Distinct from the global -v/--verbose, which controls logging.)",
    ),
)
@option("--no-color", is_flag=True, help=Text("色を付けない", "Disable ANSI colour."))
@option(
    "--jobs",
    type=_COUNT,
    default=1,
    help=Text(
        "このPCのチェックを並列実行（1=直列。3〜4推奨）",
        "Run independent probes concurrently (1=serial default; 3-4 recommended).",
    ),
)
@option(
    "--no-host",
    is_flag=True,
    help=Text(
        "このPCの確認を省き、機器だけ確認",
        "Skip this PC's checks; check the devices only.",
    ),
)
def check(
    targets,
    device_files,
    ports,
    count,
    interval,
    duration,
    ping_timeout,
    internet,
    external_ip,
    dns_name,
    tcp,
    http_url,
    only,
    skip,
    fmt,
    output,
    show_all,
    reasoning,
    no_color,
    jobs,
    no_host,
):
    from ..diagnosis import Engine
    from ..runner import run_check

    fmt = format_from_path(output, fmt)
    output = output_path(output, inputs=device_files)
    devices = _collect_devices(targets, device_files, ports)
    if no_host and not devices:
        raise InputError(
            tr(
                "確認するものがありません。--no-host のときは TARGET か -f で機器を指定してください。",
                "nothing to check: with --no-host, give devices as TARGET or with -f.",
            )
        )
    cfg = _build_config(external_ip, dns_name, tcp, http_url, count, internet=internet)
    only, skip = _split_csv(only), _split_csv(skip)
    of_this_pc = {
        "--internet": internet,
        "--external-ip": external_ip,
        "--dns-name": dns_name,
        "--tcp": tcp,
        "--http-url": http_url,
        "--only": only,
        "--skip": skip,
    }
    _refuse_unused(
        [name for name, value in of_this_pc.items() if value],
        Engine(config=cfg).select(only=only, skip=skip),
        no_host,
    )
    if interval:
        cfg["interval"] = interval
    if ping_timeout:
        cfg["ping_timeout"] = ping_timeout
    if duration:
        cfg["duration"] = duration
        cfg["count"] = max(1, int(duration / effective_interval(interval)))

    progress = Progress()
    try:
        rep = run_check(
            devices,
            config=cfg,
            only=only,
            skip=skip,
            jobs=jobs,
            include_host=not no_host,
            watch=check_view(progress, no_color),
        )
    finally:
        progress.done()
    rep.settings["devices"] = len(devices)
    write_check_report(
        rep, fmt, output, show_all=show_all, reasoning=reasoning, no_color=no_color
    )
    sys.exit(rep.exit_code)


@cli.command()
@argument("host", callback=_host)
@option("--count", "-c", type=_COUNT, default=10, help=Text("回数", "Number of pings."))
@option(
    "--interval",
    "-i",
    type=_SECONDS,
    default=0.2,
    help=Text("間隔[秒]", "Seconds between pings."),
)
@option(
    "--timeout",
    type=_SECONDS,
    default=1.0,
    help=Text("1回の応答待ち[秒]", "Seconds to wait for each reply."),
)
@option("--json", "as_json", is_flag=True, help=Text("JSONで出力", "Output JSON."))
def ping(host, count, interval, timeout, as_json):
    """pingの精密統計（損失の95%上限・中央値/p95/最大・ジッタ）/ Precise ping statistics.

    root権限不要。結果は保存しません。
    """
    import json

    from ..core import Status
    from ..measure import ping as measure_ping
    from ..probes._common import ping_summary
    from ..report.common import Style

    st = measure_ping(host, count=count, interval=interval, timeout=timeout)
    if st.any_reply:
        status = Status.WARN if st.lost else Status.OK
    else:
        status = Status.UNKNOWN if st.error else Status.FAIL
    if as_json:
        echo(json.dumps(st.to_dict(), ensure_ascii=False, indent=2))
        sys.exit(status.exit_code)
    style = Style(color=color_wanted(False))
    if status == Status.UNKNOWN:
        echo(f"{style.status(status)} {host}: {st.error}", err=True)
        sys.exit(status.exit_code)
    echo(f"{style.status(status)} {host}: {ping_summary(st)}")
    if st.errors:
        for msg, n in list(st.errors.items())[:3]:
            echo(style.dim(f"    {msg} ×{n}"))
    sys.exit(status.exit_code)
