"""L7: HTTP reachability with per-phase timing.

'The web is slow' decomposes into DNS / TCP connect / TLS handshake / first
byte. Splitting the time tells you whether the network or the server is slow.
Implemented with stdlib only (socket + ssl + http.client).
"""

from __future__ import annotations

import http.client
import io
import socket
import ssl
import time
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote, urljoin, urlparse

from ..core import CheckResult, Context, InputError, Probe, register
from ..core.util import getaddrinfo_within
from ..i18n import Text, tr
from ..measure.icmp import _literal_family
from .tcp import parse_tcp_targets

MAX_REDIRECTS = 5
_REDIRECTS = (301, 302, 303, 307, 308)


def _addresses(host: str, port: int, timeout: float) -> Optional[List[tuple]]:
    """``getaddrinfo`` results in the OS's preferred order, bounded by *timeout*."""
    return getaddrinfo_within(timeout, host, port, type=socket.SOCK_STREAM)


def _connect(infos: List[tuple], timeout: float) -> Tuple[socket.socket, str]:
    """Connect to the first address that accepts, in order, as browsers do."""
    errors: List[str] = []
    for family, kind, proto, _name, sockaddr in infos:
        sock = socket.socket(family, kind, proto)
        sock.settimeout(timeout)
        try:
            sock.connect(sockaddr)
            return sock, sockaddr[0]
        except OSError as e:
            sock.close()
            errors.append(f"{sockaddr[0]}: {e}")
    raise OSError("; ".join(errors))


def _request_target(parsed) -> str:
    """Path and query as sent on the wire: non-ASCII text percent-encoded."""
    path = quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
    if parsed.query:
        path += "?" + quote(parsed.query, safe="/%:@!$&'()*+,;=-._~?")
    return path


class _AnswerWithin(io.RawIOBase):
    """What arrives on *sock* in the next *timeout* seconds.

    A socket's own timeout starts again with every byte, so a server that
    sends them one at a time would hold the check for hours.
    """

    def __init__(self, sock: socket.socket, timeout: float) -> None:
        self._sock = sock
        self._deadline = time.monotonic() + timeout

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("timed out")
        self._sock.settimeout(left)
        return self._sock.recv_into(buffer)

    def makefile(self, _mode: str) -> io.BufferedReader:
        """Called by HTTPResponse, which takes a socket."""
        return io.BufferedReader(self)


def _timed_get(url: str, timeout: float = 5.0) -> Dict:
    parsed = urlparse(url if "://" in url else "http://" + url)
    scheme = parsed.scheme or "http"
    host = parsed.hostname or ""
    port = parsed.port or (443 if scheme == "https" else 80)

    phases: Dict[str, Optional[float]] = {
        "dns_ms": None,
        "connect_ms": None,
        "tls_ms": None,
        "ttfb_ms": None,
    }
    info: Dict = {"url": url, "host": host, "port": port, "scheme": scheme}

    # DNS
    t0 = time.perf_counter()
    infos = _addresses(host, port, timeout)
    phases["dns_ms"] = round((time.perf_counter() - t0) * 1000, 1)
    if not infos:
        info["error"] = "dns resolution failed"
        info["stage"] = "dns"
        info["phases"] = phases
        return info

    # TCP connect
    t0 = time.perf_counter()
    try:
        sock, info["address"] = _connect(infos, timeout)
    except OSError as e:
        info["error"] = f"connect failed: {e}"
        info["stage"] = "connect"
        info["phases"] = phases
        return info
    phases["connect_ms"] = round((time.perf_counter() - t0) * 1000, 1)

    # TLS
    if scheme == "https":
        t0 = time.perf_counter()
        try:
            ctx_ssl = ssl.create_default_context()
            sock = ctx_ssl.wrap_socket(sock, server_hostname=host)
        except (OSError, UnicodeError) as e:
            sock.close()
            info["error"] = f"TLS failed: {e}"
            info["stage"] = "tls"
            info["phases"] = phases
            return info
        phases["tls_ms"] = round((time.perf_counter() - t0) * 1000, 1)

    try:
        # Request + first byte
        t0 = time.perf_counter()
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.sock = sock
        conn.request(
            "GET",
            _request_target(parsed),
            headers={
                "Host": parsed.netloc.rsplit("@", 1)[-1].encode("idna").decode(),
                "User-Agent": "netdiag",
                "Connection": "close",
            },
        )
        resp = http.client.HTTPResponse(_AnswerWithin(sock, timeout), method="GET")
        resp.begin()
        phases["ttfb_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        info["status_code"] = resp.status
        info["location"] = resp.getheader("Location")
        resp.read(1)
        conn.close()
    except (OSError, http.client.HTTPException, UnicodeError) as e:
        info["error"] = f"http error: {e}"
        info["stage"] = "http"
    info["phases"] = phases
    return info


def _get_following_redirects(url: str, timeout: float) -> Tuple[Dict, List[str]]:
    """The final response and the chain of URLs that led to it."""
    chain = [url]
    info = _timed_get(url, timeout=timeout)
    while (
        info.get("status_code") in _REDIRECTS
        and info.get("location")
        and len(chain) <= MAX_REDIRECTS
    ):
        url = urljoin(chain[-1], info["location"])
        chain.append(url)
        info = _timed_get(url, timeout=timeout)
    return info, chain


Endpoint = Tuple[str, int]


def endpoint_dependencies(
    probe: Probe, ctx: Context, endpoint: Optional[Endpoint]
) -> List[str]:
    """Drop ``dns`` for an IP address and ``tcp`` unless it tests this endpoint."""
    deps = list(probe.depends_on)
    if endpoint is None:
        return deps
    if _literal_family(endpoint[0]):
        deps = [d for d in deps if d != "dns"]
    try:
        pairs = parse_tcp_targets(ctx.get("tcp_targets") or [])
    except InputError:
        pairs = []
    if endpoint not in pairs:
        deps = [d for d in deps if d != "tcp"]
    return deps


def tls_endpoint(ctx: Context) -> Optional[Endpoint]:
    """The host and port whose certificate the ``tls`` check reads: those of
    ``tls_target``, else of an ``https://`` ``http_url``.

    A plain ``http://`` URL has no TLS to check.
    """
    target = str(ctx.get("tls_target") or "")
    if not target:
        url = str(ctx.get("http_url") or "")
        target = url if url.lower().startswith("https://") else ""
    if not target or urlparse(target).scheme.lower() == "http":
        return None
    parsed = urlparse(target if "://" in target else "https://" + target)
    return parsed.hostname or target, parsed.port or 443


@register
class HttpProbe(Probe):
    name = "http"
    title = Text("HTTPサービス", "HTTP service")
    layer = "L7"
    depends_on = ["dns", "tcp"]
    what = Text(
        "URLを取得し、DNS・TCP接続・TLS・最初の応答までの時間を分けて測ります。",
        "Fetches a URL and times DNS, TCP, TLS and first-byte separately.",
    )
    why = Text(
        "『Webが遅い/つながらない』を段階ごとに分解し、ネットワークの問題かサーバーの問題かを切り分けます。",
        "Turns 'the site is slow/down' into a phase breakdown so you can tell a "
        "network problem from a slow or erroring server.",
    )
    means = Text(
        "サーバーまでは届いていますが、HTTPリクエストが失敗またはエラー(5xx)になりました。",
        "Network reaches the server but the HTTP request failed or 5xx'd.",
    )
    runbook = [
        Text(
            "段階別の時間を見る: connect が速く ttfb が遅いならサーバー側の処理が遅い",
            "Read the phase timing: a slow `ttfb` with fast `connect` is a slow server.",
        ),
        Text(
            "サーバーのログ/ヘルスチェックを確認する",
            "Check the server's own logs / health endpoint.",
        ),
    ]
    manual_commands = [
        "curl -o /dev/null -s -w "
        "'dns:%{time_namelookup} conn:%{time_connect} tls:%{time_appconnect} "
        "ttfb:%{time_starttransfer}\\n' <url>",
    ]

    def path_dependencies(self, ctx: Context) -> List[str]:
        url = str(ctx.get("http_url") or "")
        if not url:
            return endpoint_dependencies(self, ctx, None)
        parsed = urlparse(url if "://" in url else "http://" + url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        return endpoint_dependencies(self, ctx, (parsed.hostname or "", port))

    def advice(self, result, results=None):
        means, steps = super().advice(result, results)
        code = result.code if result is not None else ""
        if code == "http.dns_failed":
            means = tr(
                "URLのサーバー名をIPアドレスに変換できません。",
                "The server name in the URL does not resolve.",
            )
        elif code == "http.connect_failed":
            means = tr(
                "サーバーがTCP接続を受け付けません（停止中か、途中で遮断されています）。",
                "The server does not accept the TCP connection (down, or blocked "
                "on the way).",
            )
        elif code == "http.tls_failed":
            means = tr(
                "サーバーには接続できましたが、TLSの接続を確立できません（証明書、またはTLSの設定）。",
                "The server accepts the connection, but TLS cannot be set up "
                "(its certificate or its TLS settings).",
            )
        else:
            return means, steps
        return means, self._steps(code, result.detail)

    @staticmethod
    def _steps(code: str, detail: Dict) -> List[str]:
        host, port = detail["host"], detail["port"]
        if code == "http.dns_failed":
            return [
                tr(
                    f"サーバー名 {host} のつづりを確認する",
                    f"Check the spelling of the server name {host}.",
                ),
                tr(
                    f"このPCのDNSサーバーに問い合わせる: nslookup {host}",
                    f"Ask the DNS server of this PC: nslookup {host}",
                ),
            ]
        if code == "http.connect_failed":
            return [
                tr(
                    f"サーバー {host} でサービスが動いているか、ポート番号 {port} が正しいか確認する",
                    f"Check that the service runs on {host} and that {port} is its "
                    "port number.",
                ),
                tr(
                    f"途中のファイアウォールが遮断していないか確認する: nc -vz {host} {port}",
                    f"Check for a firewall on the way: nc -vz {host} {port}",
                ),
            ]
        return [
            tr(
                f"証明書を確認する: openssl s_client -connect {host}:{port}",
                f"Look at the certificate: openssl s_client -connect {host}:{port}",
            ),
        ]

    def check(self, ctx: Context) -> CheckResult:
        url = ctx.get("http_url")
        if not url:
            return CheckResult.skip(
                self.name,
                tr("URLが指定されていません", "no http_url configured"),
                code="http.none",
            )
        info, chain = _get_following_redirects(
            url, timeout=float(ctx.get("http_timeout", 5.0))
        )
        info["redirects"] = chain[1:]
        phases = info.get("phases", {})
        metrics = {k: v for k, v in phases.items() if v is not None}
        if "status_code" in info:
            metrics["status_code"] = float(info["status_code"])
        shown = " → ".join(chain)

        if "error" in info:
            stage = info["stage"]
            code = "http.failed" if stage == "http" else f"http.{stage}_failed"
            depends_on = self.path_dependencies(ctx)
            if stage == "tls" and (info["host"], info["port"]) == tls_endpoint(ctx):
                depends_on.append("tls")  # which says what is wrong with it
            return CheckResult.fail(
                self.name,
                f"{shown}: {info['error']}",
                metrics=metrics,
                detail=info,
                code=code,
                depends_on=depends_on,
            )
        code = info.get("status_code", 0)
        phase_str = " ".join(
            f"{k.replace('_ms','')}={v}ms" for k, v in phases.items() if v is not None
        )
        if code >= 500:
            return CheckResult.fail(
                self.name,
                tr(
                    f"{shown}: HTTP {code}（サーバーエラー） [{phase_str}]",
                    f"{shown}: HTTP {code} (server error) [{phase_str}]",
                ),
                metrics=metrics,
                detail=info,
                code="http.server_error",
            )
        if code >= 300:
            return CheckResult.warn(
                self.name,
                f"{shown}: HTTP {code} [{phase_str}]",
                metrics=metrics,
                detail=info,
                code="http.client_error" if code >= 400 else "http.redirect",
            )
        return CheckResult.ok(
            self.name,
            f"{shown}: HTTP {code} [{phase_str}]",
            metrics=metrics,
            detail=info,
            code="http.ok",
        )
