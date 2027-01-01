# netdiag — design and command reference

`netdiag` is a **diagnosis** tool for production engineers. Where a monitor
answers *"is it reachable?"*, netdiag answers **"what is broken, why, and what
should I check next?"** — for this PC and for every device on the line (PLCs,
HMIs, robot controllers, sensors, gateways). It runs offline, unprivileged, on
Linux and macOS, with the Python standard library only. From 0.6.0 it does
not run on Windows: it prints one sentence and exits 4. On Windows, use 0.5.0
(`pip install "network-check-tool==0.5.0"`).

It is installed with `pip install network-check-tool`, or with
`pipx install network-check-tool` where the system's Python refuses pip
(`externally-managed-environment`). For a task-oriented
introduction (in Japanese) see the [README](../README.md).

## Design in one picture

```
 collect facts                  measure precisely               interpret                    present
 netinfo/ (per OS)              measure/                        diagnosis/                   report/
  NICs, speed/duplex,  ─┐        ICMP socket / system ping ─┐    dependency-graph engine:     conclusion-first text (ja/en)
  error counters,       │        TCP ports (open/closed/     │    lowest failing layer =  ──▶ JSON (stable codes)
  IPs + flags, routes,  ├──▶     silent), DNS client,        ├──▶ root cause; the rest are    self-contained HTML
  ARP, DNS servers      │        loss CI, percentiles, jitter│    consequences                 CSV for Excel
 inventory.py (devices) ┘                                    ┘    probes give contextual advice
```

- **`netinfo/`** collects this host's network configuration once per run into
  one OS-neutral model (`HostNetwork`: interfaces, addresses with flags such as
  *duplicate*, routes, ARP, resolvers). Linux uses `ip -j` + sysfs, macOS
  `ifconfig`/`netstat`/`arp`/`scutil`.
- **`measure/`** holds the measurement primitives every probe shares:
  - `icmp.py` — an fping-style pinger on an unprivileged ICMP datagram socket
    (one thread, many targets, paced at ≤200 packets/s, microsecond timing,
    duplicate-reply detection), falling back to the system `ping`, whose output
    is parsed per reply line (iputils, BusyBox, macOS).
  - `tcp.py` — TCP connect checks with an honest three-way verdict.
  - `dns.py` — a minimal UDP DNS client to query each resolver directly.
  - `stats.py` — Wilson 95 % interval for loss, percentiles, jitter.
- **`probes/`** each answer one question about one layer and only record *what*
  they saw (plus a stable `code` such as `reach.no_arp`). Every probe degrades to
  `SKIP` with a reason when a tool or permission is missing — "could not
  measure" never reads as "device down".
- **`diagnosis/`** runs probes in dependency order. A probe whose dependency
  failed — directly or transitively — is recorded as a consequence instead of
  being measured as a competing failure; the lowest failing probe is the root
  cause. The cause probe's `advice()` turns the evidence into a plain-language
  explanation and numbered next steps (with the real addresses and names).
  `scope.py` compares the devices and says where to look first.
- **`runner.py`** runs one complete check. The host sweep and the devices run at
  the same time: one ping sweep for all devices with ARP read before and after,
  then a `route → reach → ports` diagnosis per device (in parallel). A final look
  at the NIC error counters shows which grew during the measurement.
- **`report/`** renders conclusion-first; all human text is Japanese or English
  (`i18n.py`), machine output stays English. `live.py` writes what `check` and
  `soak` show on the terminal while they measure.

## Checks

### This PC (default sweep of `netdiag check`)

| Probe | Layer | What it finds |
|---|---|---|
| `interface` | L2 | No link, no IPv4, only 169.254.x.x (no DHCP on an equipment network) |
| `link` | L1 | Half duplex (auto-negotiation mismatch), 10 Mbps links, NIC error ratio (CRC/collisions) |
| `link_errors` | L1 | NIC errors that **increased during the test** (cable/connector/noise/port) |
| `ipconfig` | L3 | Duplicate IP flagged by the OS, the same subnet on two NICs, default gateways on several NICs, masks broader than the private block |
| `gateway` | L3 | Default gateway reachability with full ping statistics; "no gateway" is *not applicable* on a closed network |
| `neighbor` | L2 | ARP table: duplicate IPs, unresolved/failed gateway MAC |
| `firewall` | L4 | Local drop/reject rules (nftables/iptables, Linux) |
| `system`, `clock` | SYSTEM | Memory/CPU/conntrack exhaustion; NTP synchronisation |
| `wifi` | L1 | Signal, SSID, rate (`iw`, Linux) |
| `tcp`, `http`, `tls` | L4/L7 | Only when `--tcp` / `--http-url` are given |
| `external`, `dns`, `dualstack` | L3/L7 | Only with `--internet` (or `--external-ip` / `--dns-name`) |
| `traceroute`, `icmp` | L3 | Opt-in (`--only traceroute`); `icmp` backs ad-hoc pings |

Closed equipment networks are the default: without `--internet`, no internet
reachability or DNS is expected, and a missing default gateway is normal.

### Each device (`route → reach → ports`)

| Probe | What it decides |
|---|---|
| `route` | Is the device in one of this PC's subnets (which NIC), behind a gateway, or unreachable by design (**subnet mismatch** — with the address range to configure)? Also: link-down NIC for that subnet, a wired NIC with neither a link nor an address, the PC's own address, network/broadcast addresses, overlapping NICs, unresolvable names |
| `reach` | Ping statistics (loss with a 95 % upper bound, median/p95/max, jitter) plus **fresh ARP evidence**: no ARP answer = powered off / miswired / wrong IP; ARP answer without ping = alive but ICMP disabled. Duplicate replies or a MAC different from the device list = IP conflict or replaced device. Per-device `rtt_warn_ms` / `loss_warn_pct` |
| `ports` | Each listed TCP port: open, closed (alive, nothing listening) or no answer; flaky ports. With no sign of life at all (no ping, no ARP, no TCP answer) the verdict is "no response", not "port blocked". Open ports settle a device that merely ignores ping |

ARP evidence counts only if it is fresh: an entry that appeared during the test,
or one Linux reports as confirmed within the test window. A cache entry left over
from before proves nothing — the device may have died seconds ago.

### Where to look first

One device that does not answer has a problem of its own. Several that do not,
while others do, point at what these share. So `check` compares the devices and
puts the result right under its verdict, one line for each problem:

```text
✘ Result: Problem — 3 of 6 devices failing (PLC-1, HMI-1, ROBOT-1)
  → 3 devices do not answer: check the switch, cabling or power they share (all 3 of Line 1; 3 others answer)
```

The way to a device starts at a NIC of this PC and may lead through a router. An
answer clears the part of the way it came along, and no other: a server that
answers over Wi-Fi says nothing about the cable to the line. The line names the
first part that no answer clears.

| What does not answer | What to check first |
|---|---|
| One device | That device: its power, cable and switch port |
| Several devices | The switch, cabling or power they share |
| Everything behind one router | That router and what is behind it |
| Everything on one NIC, and its gateway | This PC's cable and IP settings, or the switch or router they all share |
| Devices behind a NIC that has no link | The cable of that NIC and the switch port |
| Devices in another subnet than this PC | This PC's IP settings, the gateway and the path past it. If the gateway does lead to something that answers, that path comes first |

Many PCs drop the address of a NIC that loses its link. The devices behind it
then seem to be in another subnet. So for these devices the line also names every
wired NIC that has neither a link nor an address, and puts its cable first. On
macOS it does so only if no wired NIC has a link, because a Mac lists its
Thunderbolt ports as wired NICs too.

Packet loss is compared in the same way, but only a device or gateway that
answered every ping clears the way. A device that could not be measured counts
for neither side. When a single device is silent and nothing else on its NIC
answers, there is no such line: the device and this PC are equally suspect.

Under "Diagnosis and next steps", devices with the same cause and the same next
steps are listed together, with the steps once.

## Command reference

| Command | Purpose |
|---|---|
| `netdiag` | Same as `netdiag check` (this PC only), then the next commands to try |
| `netdiag check [TARGET...] [-f FILE] [-p PORT]` | Check this PC and devices. `TARGET` = `192.168.3.39`, `192.168.3.39:502`, `PLC1=192.168.3.39:modbus,4840` |
| `netdiag scan [NETWORK...] [--save FILE]` | Discover devices (ICMP + ARP; ports only with `-p`). `NETWORK` = CIDR, `a.b.c.d-e`, or the PC's own subnets |
| `netdiag ping HOST [-c N] [-i S] [--json]` | Precise ping statistics |
| `netdiag soak [TARGET...] [-f FILE] [--duration 2h]` | Hours-long continuous measurement: outage timeline, correlation across devices, this PC's link drops/NIC errors |
| `netdiag collect [--target IP] [--no-mask] [--no-ping]` | Zip the raw output of the OS commands netdiag parses (masked) for bug reports |
| `netdiag explain [PROBE]` | With no `PROBE`, every check with its layer; with one, what it does, the manual commands, and the next steps |
| `netdiag scenario FILE` | A YAML/JSON/TOML scenario: `checks` (host probes), `devices` (device list), `config`; runs and exits like `check` |
| `netdiag snapshot save/list/diff [NAME]` | Save the network configuration while it works; diff later ("what changed?"). macOS and Linux |
| `netdiag mcp` | An MCP server, so that an AI agent can run `check`, `scan`, `ping`, `soak` and `snapshot diff` |
| `netdiag peer serve` / `peer test ADDR` | Two-host LAN quality (loss/jitter/throughput) for closed networks; the `test` end must be 0.6.0 or later |

Global options: `--lang ja|en` (default: `NETDIAG_LANG`, then the locale, else
Japanese), `-v/--verbose`, `--log-file`. `python -m netdiag` works where the
`netdiag` script is not on `PATH`.

### Useful `check` options

- `-f/--file` (repeatable): device list — CSV saved from Excel (Shift_JIS,
  UTF-8 with/without BOM, UTF-16; comma/tab/semicolon), YAML, JSON or TOML.
  Japanese or English headers; header-less IP lists work too.
- `-p/--port` (repeatable): port added to every device; numbers or names
  (`modbus` 502, `enip` 44818, `opcua` 4840, `s7` 102, `melsoft` 5007,
  `fins` 9600, `iec104` 2404, `dnp3` 20000, `mqtt`, `http`, `https`, `ssh`,
  `telnet`, `ftp`, `vnc`, `rdp`, `smb`).
- `--count N` / `--interval S` / `--timeout S` / `--duration S`: sampling.
  With more than 40 devices each gets a ping less often than `--interval`
  (≤200 pps overall), and `--duration` allows for that.
  Loss-free samples needed for a 95 % bound below 5 % / 1 % / 0.1 %:
  ~73 / ~380 / ~3,800.
- `--format text|json|html|csv` and `-o/--output FILE` (format inferred from
  the extension; CSV is written with a BOM for Excel).
- `--all` shows not-applicable checks; `--reasoning` shows the engine's steps;
  `--no-host` checks devices only; `--jobs N` parallelises the host sweep.
- An option that would measure nothing is a usage error: `--tcp` with
  `--no-host`, or `--tcp` with an `--only` that leaves out the check `tcp`.

While `check` runs, the terminal shows what it is doing and each problem as soon
as it is found. With the default settings, a device that has not answered a ping
is named within about two seconds. If there are several, one more line says which
are silent together. These lines are not a verdict yet: some devices never answer
ping. The report at the end replaces them. On Linux, a silent device can take 8 s
more, until the system has finished asking for it by ARP. Its listed ports are
tried meanwhile. One that accepts or refuses a connection shows that the device
is there and ends the wait. The other devices do not wait for it.

Exit codes. 3, 4, 5 and 130 mean the same for every command. `ping` follows
the table (2: some replies lost). `snapshot diff` uses 2 for "changed", `soak`
defines its own 1 and 2, and `peer test` its own 1; their sections say how:

| code | meaning |
| --- | --- |
| 0 | healthy |
| 1 | a problem was found |
| 2 | warnings only, and everything wanted was measured |
| 3 | incomplete: no problem found, but something wanted could not be measured (shown as `?`) |
| 4 | usage error: a bad option, an unknown check name, an unreadable or invalid input file, an output path that cannot be used |
| 5 | internal error: one sentence, then the traceback on stderr |
| 130 | interrupted with Ctrl-C before a verdict existed |

### Machine-readable output

`--format json` returns `status`, `exit_code`, `host` (results + hypotheses),
`devices[]` (device, status, diagnosis), `device_counts` and `where_to_look[]`.
Every result has a stable English `code` (`route.no_route`, `reach.no_arp`,
`ports.closed`, `ipconfig.overlap`, `link.half_duplex`, …); match on codes, not
on the localised `summary`. An entry of `where_to_look[]` has the `code`
`devices.silent`, `devices.loss`, `devices.other_subnet` or `devices.link_down`,
the `place` to look at (`device`, `shared`, `router` or `this_pc`) and the
`devices` that have the problem.

## Intermittent drops (`netdiag soak`)

`netdiag soak -f devices.csv --duration 2h` pings every device continuously
(default every 0.2 s, 1 s timeout, ≤200 pps overall) and keeps per-device state
with bounded memory, so it can run for a shift. With more than 40 devices the
200 pps make the interval longer: every 0.5 s with 100 devices, every 1.25 s
with 250. `soak` says so when it starts. To catch shorter drops, measure fewer
devices at once:

- **Outages**: two or more consecutive losses (`--min-lost`), with start time
  and length. A device that is down when the soak starts gets an outage from
  its first request to its first reply; one that never replies is reported as
  unreachable. Isolated single losses are counted as sporadic loss instead.
- **Correlation**: outages that *start* together (within two ping intervals,
  at least 1 s) are grouped into incidents. A long outage on one device does not
  pull in drops elsewhere that merely happen while it lasts, and devices are
  told apart by address, not by display name. The scope is judged against the
  devices still answering at that moment: *all* (≥80 % of them) → this PC's
  side (cable, NIC, the switch next to the PC); *some* → a shared switch /
  cable run (the groups of the device list are named); *single* → that device
  or its cable. With no other device answering (a one-device soak, or the
  others down) the incident is *location unknown*
  (`soak.outage_unlocated`): add a reference device on the same switch.
- **Not measured**: a device that could not be pinged at all
  (`soak.not_measured`), a stretch of more than 5 s (more with a long
  `--interval` or `--timeout`) in which a device got no
  request (the PC slept, netdiag was frozen or paused; `soak.unmeasured_time`)
  and a measurement that stopped before the planned end, with the reason
  (`soak.stopped_early`), make the result *not measured* (exit 3) unless an
  outage already gives 1. The heatmap draws such time grey.
- **This PC**: NIC error counters that grew (per `--bucket`), and on Linux
  link drops, are put on the same timeline. Linux counts the drops itself, and
  the count is read every second, so a short one is not missed. A USB adapter
  that is pulled out has dropped its link too. On macOS a drop of the PC's own
  link shows up as an *all devices* incident, which already points at this PC's
  side.
- **Time**: the run is timed on a steady clock that keeps counting while the
  PC sleeps (CLOCK_BOOTTIME on Linux, CLOCK_MONOTONIC on macOS), so a clock
  change (NTP) neither ends nor stretches it, and time asleep is time not
  measured. Times shown
  follow the PC clock at the start; the report notes a clock change. A run
  over midnight shows dates.
- **Live**: the bottom of the terminal shows every device as it is now: its
  latest RTT, or how long it has been down, with its loss and drops so far.
  With the default settings a drop shows about 2 s after it starts. Within
  another second, once it is clear which other devices dropped with it, a line
  says what to check first, by the same rules as the report. On a screen too
  small for every device, the ones with a problem come first. Outage starts and
  ends, what to check, this PC's link drops and NIC errors, and cells
  (`--bucket`) with losses are also lines on stderr that stay. Without a
  terminal, in the background (`&`) and with `-v` there are only these lines,
  and every completed cell gets one, labelled with the cell's start. `--quiet`
  turns all of this off. Ctrl-C stops, says so, and still writes the report; a
  second Ctrl-C does not lose it. `kill` and closing the terminal do the same.
  To keep measuring after the terminal is closed, start it with `nohup`.
- **Output**: text, JSON (`kind: "soak"`), CSV (one row per device and cell,
  written progressively with `-o x.csv` so a crash keeps the data) and a
  self-contained HTML heatmap (device × time). If the CSV cannot be appended
  to (open in Excel), the soak warns and keeps measuring. If the report
  cannot be saved at the end, it is saved next to it under a timestamped name
  (or printed) and the exit code is 4. `-o` naming a device list being read,
  or a path that cannot be written, is refused before measuring starts.

Exit codes: 0 clean, 1 outages, 2 sporadic loss only, 3 a device or a time
window was not measured; 4 a usage error (including an `--interval`,
`--timeout` or `--bucket` that is not a positive number) or a report that
could not be saved where asked; 5 as for `check`. A soak stopped with Ctrl-C
still reports and exits with its verdict.

## Field data (`netdiag collect`)

`netdiag collect` runs the commands netdiag itself parses on this OS (Linux:
`ip -j`, `/sys/class/net`, `iw`, `tracepath`; macOS: `ifconfig`, `netstat`,
`scutil`; both: pings to the gateway, an unused TEST-NET address and an
unknown host) and stores the **raw bytes** (no decoding) next to netdiag's
own interpretation (`netinfo.json`, `check.json`, `ping.json`).

Masking is on by default and preserves structure: IPv4 addresses are mapped
so that /16 and /24 relationships and the last octet survive (each /16 gets
its own /16 in the private ranges, from `10.100.x.x` on, and `.0` and `.255`
stay; netmasks, loopback, link-local and public resolvers are kept). Coarser
prefixes such as a `/8` route are not kept. MACs keep the vendor (OUI) half,
in every form: `aa-bb-…`, `aa:bb:…`, the MAC inside a DHCPv6 DUID or an
interface name (`enx…`,
`wlx…`), and a MAC written without separators once it appears in any other
form. The same adapter gets the same masked MAC in every file.
IPv6 keeps the prefix type. Host names, user names, SSIDs (`iw`, the Wi-Fi
check's results) and internal domains (search domains from `resolv.conf` and
`scutil`, plus
any name with three or more labels) are replaced in every file of the zip.
`--no-mask` keeps everything (internal use only). An output path that cannot
be written exits 4.

## Ping back-ends

`netdiag.measure.icmp` picks, per run: an unprivileged ICMP socket (Linux with
`net.ipv4.ping_group_range`, macOS), else the OS `ping` command (at most one
request per 0.2 s unprivileged; netdiag adjusts `--duration` accordingly).
IPv6 always goes through the OS `ping`. `NETDIAG_PING_METHOD=socket|system`
forces one. With each of them an answer that takes longer than `--timeout`
counts as lost. `ping` and `check` show how many came too late.

## Device lists and scenarios

```csv
名前,IPアドレス,ポート,グループ,MACアドレス,備考
PLC-1,192.168.3.39,melsoft,1ライン,,
```

```yaml
# netdiag scenario line1.yaml
name: 1ライン ネットワーク点検
config: {count: 50}
checks: [interface, link, ipconfig, neighbor]
devices:
  - {name: PLC-1, host: 192.168.3.39, ports: melsoft}
  - {name: IoTゲートウェイ, host: 192.168.3.50, ports: [modbus, opcua], loss_warn_pct: 1}
```

Recognised columns/keys: name, host, ports, group, note, mac, rtt_warn_ms,
loss_warn_pct (Japanese aliases such as 名前・IPアドレス・ポート・使用ポート・
ライン・備考・MACアドレス・遅延上限・ロス上限 are accepted, in full-width
letters too). Without such a host column, a column named for the device's
IP, such as 機器IP, PLC IP or IPアドレス(PLC), is the host when it is the
only one; a gateway, subnet mask or DNS column never is. A `[[host]]` /
`hosts` list whose entries give only `name` loads too, and each name is used
as the host. In YAML/TOML, a device's own keys win over `defaults`, whichever
alias either uses.

How a CSV list is read:

- The header is the first row that names a host column, so a title row or
  blank rows above it are fine. Without a header, the cell that holds an IPv4
  address is the host, the first cell after it that reads as ports holds the
  ports, and a number before the address is a row number.
- A row whose first cell is `#` followed by a space, or a commented-out row
  such as `#192.168.3.38,...`, is a comment. A name such as `#1プレス` is a
  device, and a header row whose first column is a `#` row number is the
  header.
- A zero-padded address such as `192.168.001.010` is read as decimal
  (`192.168.1.10`), and the report shows that form. A cell of digits and dots
  that is not a valid IPv4 address is an error.
- MAC addresses may use colons, hyphens, Cisco dots (`0026.92aa.bbcc`) or no
  separator; the report shows `00:26:92:aa:bb:cc`.
- TCP ports come only from a ports column (ポート, ポート番号, 使用ポート,
  TCPポート, port, ports, Port No. ...). Another column with "port" in its
  header, such as スイッチポート, HUBポート or "switch port", is not read, and
  netdiag says so in one line on stderr.
- Anything netdiag cannot read is an error that names the file and line, and
  `check` exits 4: an unknown port or protocol name, a MAC it cannot read, or a
  row without an address. An Excel workbook (`.xlsx`) must be saved as CSV
  first.

A scenario file is `.yaml`/`.yml` (needs PyYAML), `.json` or `.toml`, in
UTF-8, Shift_JIS or UTF-16 (what Notepad and Excel save). Top-level keys are
`name`, `description`, `checks`, `devices`, `defaults` and `config`; `checks`
is a list of check names or of mappings with `probe` and the check's own
settings (`target`, `resolver`, `url`, …) and an optional `label`, shown as
the check's title. A check may appear more than once with different
settings; each one runs. Targets in `config.tcp_targets` go to a `tcp`
check that has no `target`; when every `tcp` check has one, they join the
first, and no target is checked twice. In YAML, `0012` stays the text
`0012`. A check and `config` take the same settings: `count`, `interval`,
`ping_timeout`, `duration`, `tcp_attempts`, `max_hops`, `tcp_timeout`,
`dns_timeout`, `http_timeout`, `tls_timeout`, `internet`, `external_ip`,
`dns_name`, `tcp_targets`, `http_url`, `tls_target`, `trace_target` and, for
`icmp`, `target`. Times are in seconds. A file netdiag cannot use (a syntax
error, an unknown key or check name, a count or a time that is not a number
above 0, `checks` that is not a list, a bad device) exits 4 with the file name
and the problem. A check from a plugin may have keys of its own, and with a
plugin installed `config` may too. `--all` shows not-applicable checks, and the exit codes are
those of `check`.

## Snapshots and peer tests

`netdiag snapshot save NAME` records this PC's adapters (state, speed,
duplex, MTU, MAC), IPv4 addresses and IPv6 prefixes, routes, DNS servers
(the real upstream servers under systemd-resolved), ARP entries, the hosts
file; on Linux also IPv6 routes, a few
network sysctls and the listening TCP addresses. `snapshot diff NAME` compares
them as sets of stable lines: counters, lease times, ARP states, IPv6 privacy
addresses, Wi-Fi rates and line order never count as a change. Nor do the
adapters of containers and VMs on a bridge, or the state of a bridge that only
they use (`docker0`); its addresses and routes do. An ARP
entry counts only when the same address answers with another MAC. Exit codes:
0 no change, 2 changed, 3 nothing changed but a part could not be compared
(read on one side only), 4 no such snapshot, a damaged one, one saved before
0.6.0, a bad name, or an unsupported OS. `snapshot save` exits 3 and saves
nothing when it could not read this PC's configuration.

`netdiag peer serve` answers only netdiag's own 16-byte requests. It never
answers a reply, a privileged source port or its own port, so two responders
cannot loop. Each reply is a fixed-format 16 bytes, no larger than the
request: a marker and a digest of the request, none of the request's own
bytes. It sends at most 200 replies in any second. A request with a forged
source address still gets its reply sent to that address, so run
`peer serve` only while you test. It listens on every adapter so that the
other PC can reach it; `--host` limits it to one address. It refuses to start
(exit 4) when it cannot listen. `netdiag peer test ADDR` matches each reply to
its request, so late or duplicated replies do not count as loss. With no reply
at all it says whether nothing listens there or nothing answered, and exits 3
instead of reporting 100 % loss; a throughput test that cannot connect also
exits 3. Otherwise it exits 0 for a loss below 5 % and 1 for 5 % or more, or
when there is no route to the address. A 0.6.0 `peer test` also works against a 0.5 `peer serve`; a 0.5
`peer test` gets no reply from a 0.6.0 `peer serve`, so upgrade the `test`
end too.

## AI agents (`netdiag mcp`)

`netdiag mcp` is an MCP server. With it an AI agent runs netdiag as a tool and
reads the report, with its cause and next steps. The agent starts the server and
talks to it on stdin and stdout. In Claude Code, register it with:

```bash
claude mcp add netdiag -- netdiag mcp
```

Other clients take a JSON file with an entry like this:

```json
{"mcpServers": {"netdiag": {"command": "netdiag", "args": ["mcp"]}}}
```

If the client does not find `netdiag`, give the full path that `which netdiag`
prints. Some clients start the server without the locale of the PC, and the
reports are then in Japanese. For English, use the arguments
`["--lang", "en", "mcp"]`.

| Tool | Command | What the agent can set |
|---|---|---|
| `check_network` | `check` | `targets`, `device_files`, `ports`, `count`, `timeout`, `internet`, `external_ip`, `dns_name` |
| `check_url` | `check --only=http,tls --http-url` | `url` |
| `scan_network` | `scan` | `networks`, `ports`, `names` |
| `ping_host` | `ping` | `host`, `count`, `interval`, `timeout` |
| `soak_devices` | `soak` | `targets`, `device_files`, `duration`, `interval`, `timeout`, `min_lost` |
| `compare_snapshot` | `snapshot diff` | `name` |

- **Results.** The agent gets the text report that a person gets, and any note the
  command gives beside it, such as a column of a device list it did not use. A
  fault found on the network is a normal result. The call is an error (`isError`)
  only if the command could not run, for example because of a wrong argument. For
  JSON, run the command in a terminal.
- **Time.** Every call has a limit: 200 pings in `check_network`, 300 in
  `ping_host`, 600 s in `soak_devices`, 512 addresses in `scan_network`.
  `soak_devices` measures for 30 s unless the agent sets `duration`, because many
  clients give up on a call after 60 s. For hours, run `netdiag soak` in a
  terminal. If the client asks for progress, it gets what the command says while
  it runs, and a sign of life at least every 5 s.
- **Load.** Calls run one at a time, in the order they arrive. The limit of 200
  pings a second therefore holds for all of them together.
- **Stopping.** When the client cancels a call, the command stops as with Ctrl-C,
  and is killed if it has not ended after 5 s. The same happens when the client
  closes the connection, and when the server ends in any way, even by `kill -9`.
- **What it changes.** The server writes no files and opens no network port.
  `check_url` sends a GET request and follows redirects. Because a GET can make a
  device act, this tool is the only one not marked as read-only, and a client may
  ask you before it runs. To use `compare_snapshot`, save a snapshot yourself
  with `netdiag snapshot save` while the network works.
- **Files.** The server reads the device lists that the agent names, with the
  rights of the user who runs the agent. If a file is not a device list, the error
  message can quote a part of it.
- **Privacy.** The results hold IP addresses, MAC addresses and host names, and
  nothing is masked. They go to the AI service that the agent uses. Check that
  this is allowed for your network before you register the server.
- **Text from the network.** A device chooses its own host name and the address it
  redirects to, and both can appear in a report. The server tells the agent to
  treat such text as data. That lowers the risk of a device giving the agent
  orders, but does not remove it.

It serves the protocol versions 2026-07-28, 2025-11-25, 2025-06-18 and 2024-11-05.

## Extending with plugins

A separate package can add probes via an entry point — no fork required:

```toml
[project.entry-points."netdiag.probes"]
my_probe = "mypkg.probes"
```

The module's `@register`-decorated `Probe` subclasses join the registry. Set
`scope = "target"` for a per-device probe, `default = False` for opt-in,
`requires_internet = True` for internet-only checks, and override
`advice(result, results)` (or set `means` / `runbook`) to supply the diagnosis
narrative. Use `netdiag.i18n.Text(ja, en)` / `tr(ja, en)` for bilingual text.

## Architecture map

```
netdiag/
├── core/          CheckResult (+ stable code), Status, Probe (scope/default/advice), registry, safe subprocess
├── netinfo/       model.py + linux.py / macos.py collectors, snapshot cache
├── measure/       icmp.py (socket / system ping, streaming), tcp.py, dns.py, stats.py
├── probes/        interface, link, ipconfig, gateway, neighbor, icmp/external, dns, dualstack,
│                  tcp, firewall, http, tls, system/clock, wifi, traceroute, device (route/reach/ports)
├── diagnosis/     engine (dep-graph, transitive gating), rules (advice)
├── runner.py      run_check(), live NIC-error / link-flap probe
├── soak.py        long-run recorder: outages, incidents, NIC events (report/soak.py renders it)
├── collect.py     raw command capture + structure-preserving masking
├── inventory.py   device lists (CSV/YAML/JSON/TOML), port presets
├── scan.py        subnet discovery
├── oui.py         MAC vendor lookup from an OUI database already on the system
├── report/        text / JSON / HTML / CSV
├── i18n.py        ja / en
├── mcp/           MCP server: tools.py (tool arguments → command line), server.py (protocol, one run at a time), _run.py (the process of a run)
├── cli/           commands (check, scan, ping, soak, collect, explain, scenario, snapshot, peer, mcp)
├── snapshot/ peer/ scenario/ plugins.py
```
