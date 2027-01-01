# network-check-tool — 生産技術者のためのネットワーク点検ツール

![Python Version](https://img.shields.io/badge/Python-3.11%2B-blue)
![License](https://img.shields.io/badge/License-MIT-yellow)
![PyPI](https://img.shields.io/pypi/v/network-check-tool)

ノートPCをラインのスイッチにつないで、機器の一覧（台帳）を渡すだけ。
**このPCのネットワーク**と**ラインの全機器（PLC・HMI・ロボット・センサ）**を数秒で点検し、
異常があれば「どこが・なぜ・次に何を確認するか」を日本語で示します。

```bash
pip install network-check-tool     # エラーになる場合は「インストール」を参照
netdiag                            # このPCを点検し、次に試すコマンドも表示（まずはこれ）
netdiag check -f 台帳.csv          # このPC + 台帳の全機器を点検
```

- **気軽に** — 管理者権限不要・設定ファイル不要・オフラインで動作。Excelで作ったCSVの台帳をそのまま読めます。
  Linux / macOS 対応。Windows では 0.5.0 を使ってください（`pip install "network-check-tool==0.5.0"`）。
- **高精度** — 応答時間はマイクロ秒精度、損失率は「95%上限」付きで表示（10回中0件のロスでも
  「28%以下」としか言えない、という事実を正直に示します）。遅延は中央値・p95・最大・ジッタで評価。
- **網羅的** — LANリンク品質（速度・全二重/半二重・CRCエラー）、IP設定の矛盾、ゲートウェイ、ARP、
  機器ごとの経路・応答・ARP・サービスポート、ネットワーク上の機器発見、数時間の瞬断記録まで1つのコマンドで。

コマンドは `netdiag` ひとつで、Python の標準ライブラリだけで動きます。

> 定期pingのWebダッシュボード `network-checker` は削除しました。最後に含んでいた版は 0.5.0 です
> （`pip install "network-check-tool==0.5.0"`）。

---

## インストール

netdiag 0.6.0 以降は Linux と macOS で動きます。Windows では 0.5.0 を使ってください。

```bash
pip install network-check-tool
# netdiag にパスが通っていない場合:
python3 -m netdiag
```

> パッケージ名は `network-check-tool` です（コマンド名は `netdiag`）。PyPI の `netdiag` は
> 無関係の別プロジェクトで、`pip install netdiag` ではこのツールは入りません。

**`externally-managed-environment` と出て入らない場合**（最近の Ubuntu・Debian や、Homebrew の Python）は、
OSが使う Python への直接のインストールが止められています。`pipx` を使うと、専用の場所に入ります。

```bash
sudo apt install pipx              # macOS（Homebrew）では brew install pipx
pipx install network-check-tool
pipx ensurepath                    # netdiag が見つからない場合。実行後に端末を開き直す
pipx upgrade network-check-tool    # 新しい版にするとき
```

`pipx` を使わない場合は、専用の環境（venv）を作って入れます。

```bash
python3 -m venv ~/netdiag-env      # Ubuntu / Debian では先に sudo apt install python3-venv
~/netdiag-env/bin/pip install network-check-tool
~/netdiag-env/bin/netdiag
```

インターネットに出られない工場PCには、別のPCで部品をダウンロードして持ち込みます。
部品はすべてOS・Pythonのバージョンを問わないファイルなので、ダウンロードするPCのOSや
Pythonのバージョンが工場PCと違ってもかまいません。ただし、どちらのPCも Python 3.11 以上にしてください。
ダウンロードするPCが 3.10 だと、古い 0.5.0 がダウンロードされます。

```bash
pip download network-check-tool -d wheels                       # ネットにつながるPCで
pip install --no-index --find-links wheels network-check-tool   # 工場PCで
```

工場PCでも `externally-managed-environment` と出る場合は、上の venv を作り、その中の `pip` で同じコマンドを実行します。

YAML形式の台帳・シナリオを使う場合のみ `pip install "network-check-tool[yaml]"`（CSV/JSON/TOMLは不要）。

## 使い方

### 1. このPCのネットワークを点検

```bash
netdiag            # netdiag check と同じ点検のあと、次に試すコマンドを表示
netdiag check      # 点検だけ
```

LANケーブルのリンク速度・全二重/半二重・エラー、IPアドレス（169.254.x.x になっていないか、
同じネットワークが2つのNICにないか、ゲートウェイが複数ないか、マスクの誤り）、
ゲートウェイ、ARP表、PCのリソースを確認します。

> 設備ネットワークはインターネットにつながっていないのが普通なので、**インターネット接続の確認は既定では行いません**。
> 必要なときは `--internet` を付けてください（外部到達・DNS・IPv6を確認）。

### 2. 機器を点検

```bash
netdiag check 192.168.3.39                 # ping・ARP・経路
netdiag check 192.168.3.39:502             # + Modbus/TCP のポート
netdiag check PLC1=192.168.3.39:melsoft    # 名前付き・プロトコル名で指定
netdiag ping 192.168.3.39                  # pingの精密統計だけ
```

### 3. 台帳で一括点検（おすすめ）

```bash
netdiag scan --save 台帳.csv      # 同じネットワーク上の機器を一覧して台帳の下書きを作る
#   → Excelで開いて名前・ポートを書き足す
netdiag check -f 台帳.csv          # 全機器を一括点検
netdiag check -f 台帳.csv -o 点検結果.html   # 保存用レポート（.csv / .json も可）
```

点検中は、見つかった問題をその場で画面に出します。応答しない機器の名前は約2秒で分かります。
最後に、原因と次の確認をまとめた結果を表示します。

複数の機器をまとめて点検すると、応答しない機器を応答する機器と比べて、
**まず確認する場所**を結論のすぐ下に示します。

```text
✘ 結論: 異常 — 機器 6台中 3台に異常（PLC-1, HMI-1, ロボット-1）
  → 3台が応答なし。共有するスイッチ・ケーブル・電源を確認（1ライン の全3台。ほか3台は応答）
```

台帳はExcelで「CSV（コンマ区切り）」保存したファイルがそのまま使えます（Shift_JIS / UTF-8 / UTF-16 対応）。
例: [`examples/devices.csv`](https://github.com/mikawa-bushi/network-check-tool/blob/main/examples/devices.csv)

```csv
名前,IPアドレス,ポート,グループ,MACアドレス,備考
PLC-1,192.168.3.39,melsoft,1ライン,,メインPLC
HMI-1,192.168.3.40,vnc,1ライン,,
ロボット-1,192.168.3.41,,1ライン,,pingのみ確認
IoTゲートウェイ,192.168.3.50,modbus;opcua,共通,,
```

| 列（見出しは日本語・英語どちらでも） | 内容 |
|---|---|
| 名前 / 機器名 / name | 表示名 |
| IPアドレス / ホスト / host | IPアドレス（推奨）またはホスト名。`192.168.3.39:502` の形も可 |
| ポート / port | 確認するTCPポート。番号か名前を `;` 区切りで：`modbus`(502) `enip`(44818) `opcua`(4840) `s7`(102) `melsoft`(5007) `fins`(9600) `http` `https` `ssh` `telnet` `ftp` `vnc` `rdp` `smb` `mqtt` `iec104` `dnp3` |
| グループ / ライン | ラインやスイッチの名前。問題の範囲を「1ライン の全3台」のように示すときに使う |
| MACアドレス / mac | 書いておくと、別の機器が応答したとき（機器交換・IP重複）に検出 |
| 遅延上限 / rtt_warn_ms、ロス上限 / loss_warn_pct | 機器ごとの判定しきい値 |
| 備考 / note | メモ |

見出し行が無い単純なIPの一覧も読めます。YAML/JSON/TOML（`devices:` のリスト）も使えます。

### 4. 断続的な不調（ときどき通信エラーが出る）を調べる

```bash
netdiag check -f 台帳.csv --count 300        # 1台あたり300回（約1分）
netdiag check 192.168.3.39 --duration 600    # 10分間測り続ける
```

回数を増やすほど損失率の「95%上限」が下がり、「本当にロスが無い」と言える精度が上がります
（例: ロス0件で 1% 未満と言うには約380回）。測定中にPCのNICエラー（CRC等）が増えた場合は、
ケーブル・コネクタ・ノイズの問題として報告します。

### 5. 瞬断を捕まえる（長時間の連続監視）

```bash
netdiag soak -f 台帳.csv --duration 2h -o 結果.html   # 2時間、全機器を 0.2 秒間隔で監視
netdiag soak 192.168.3.39 --duration 8h --format csv -o log.csv
```

「ときどき通信が切れる」を、**いつ・何秒・どの機器が**切れたかの時系列にします。
全機器が同時に切れたら「このPC側（ケーブル・NIC・PC直近のスイッチ）」、一部の機器だけなら
「その機器群が共有するスイッチ・配線」、1台だけなら「その機器・ケーブル」と切り分けます。
PCのNICエラーの増加（Linux ではリンク断の回数も）を同じ時間軸に並べて表示します。
HTMLレポートでは機器×時間のヒートマップで、途切れた時刻がひと目で分かります。
Ctrl+C で止めても、途中で端末を閉じても、そこまでの結果を `-o` のファイルに保存します。

監視中は、全機器のいまの状態を画面に出し続けます。機器が切れると約2秒で「断」と表示し、
それから約1秒以内に、まず確認する場所を示します。

```text
14:03:21 ✘ PLC-1 (192.168.3.39) 通信断 開始
14:03:21 ✘ HMI-1 (192.168.3.40) 通信断 開始
14:03:21 → 2台が同時に断。共有するスイッチ・ケーブル・電源を確認（1ライン: PLC-1, HMI-1）
測定中 12分38秒 / 2時間00分  4台中 2台が応答・2台が応答なし
✘ 2台が同時に断。共有するスイッチ・ケーブル・電源を確認（1ライン: PLC-1, HMI-1）
   名前             アドレス      いま      ロス  断
✘  PLC-1            192.168.3.39  断 5.2秒  0.5%  1回（最後 14:03:21）
✘  HMI-1            192.168.3.40  断 5.2秒  0.5%  1回（最後 14:03:21）
✔  ロボット-1       192.168.3.41  0.41ms    0%    —
✔  IoTゲートウェイ  192.168.3.50  0.38ms    0%    —
```

### 6. 不具合を報告する（生データの収集）

```bash
netdiag collect --target 192.168.3.39     # → netdiag-collect-日時.zip
```

netdiag が使うOSコマンド（ping・ip・arp・route など）の**生の出力**と netdiag の解釈結果を
zip にまとめます。IPアドレス・MAC・PC名・ユーザー名・SSID・ドメインは既定で伏せます
（サブネット構造とMACのメーカー部分は残すので解析に使えます）。送る前に中身を確認してください。

### 表示例

```text
━━━ netdiag ネットワーク診断 ━━━  2026-10-21 14:03:12  PC: LINE1-ENG01
✘ 結論: 異常 — 機器 4台中 1台に異常（ロボット-1）
  → ロボット-1 が応答なし。この機器の電源・ケーブル・ポートを確認（ほか3台は応答）

■ このPCのネットワーク
  ✔ [L2]     ネットワークアダプタ  イーサネット 192.168.3.100/24 (1 Gbps 全二重)
  …

■ 機器 4台
     名前             アドレス      応答   損失  95%上限  RTT中央/p95/最大(ms)  ポート           所見
  ✔  PLC-1            192.168.3.39  10/10  0%    ≤27.8%   0.40/1.06/1.20        5007 開
  ✔  HMI-1            192.168.3.40  0/10   100%           —                     5900 開          ping無応答・ポート正常
  ✘  ロボット-1       192.168.3.41  0/10   100%           —                     —                ARP応答なし
  ✔  IoTゲートウェイ  192.168.3.50  10/10  0%    ≤27.8%   0.35/0.56/0.61        502 開, 4840 開

■ 診断と次の確認
  ✘ ロボット-1 (192.168.3.41) — 192.168.3.41 の機器がネットワーク上に見つかりません（ARP応答なし）。  [確信度: 高]
      根拠: ping・ARPとも応答なし（応答 0/10・損失 100%）— 電源・ケーブル・機器のIP設定を確認
      1. 機器の電源とLANポートのリンクランプ、スイッチ側のランプを確認する
      2. LANケーブル・コネクタを挿し直す／交換する
      3. 機器側のIP設定が本当に 192.168.3.41 か確認する（機器のパネル/設定ツール）
      4. 同じスイッチにつながる他の機器に届くか確認し、スイッチ/VLANの問題を切り分ける
```

終了コードは `0` = 正常、`1` = 異常あり、`2` = 注意のみ、`3` = 測定できなかった項目あり（`?` 測定不可）、
`4` = 指定の誤り（オプション・チェック名・入力ファイル・出力先）、`5` = 内部エラー、`130` = Ctrl-C で中断。
バッチやタスクスケジューラからも使えます。
表示の言語はPCの言語設定に合わせます。英語の設定なら英語、それ以外は日本語です。
変えるには `--lang ja` か `--lang en` を付けます（または環境変数 `NETDIAG_LANG=ja`）。

## 診断の考え方

- **下の層から順に**確認し、最も下で失敗した項目を「原因」、それより上で連動して失敗した項目を
  「結果」としてまとめます。機器ごとには **経路 → 応答（ping/ARP）→ ポート** の順です。
- **機器どうしを比べて、まず確認する場所を示します。** 応答しない機器が1台ならその機器、何台かあるなら
  それらが共有するスイッチ・ケーブル・電源です。このPCの1つのLANポートの先で何も応答しないときは、
  このPCのケーブルとIP設定を示します。別のLANポートやWi-Fiの先にある機器とは比べません。
- **PCと機器のサブネット不一致**（例: PCが 192.168.1.x、PLCが 192.168.3.x）は、ケーブルや機器の
  故障ではなく設定の問題としてはっきり示し、設定すべきアドレスの例を出します。リンクもアドレスも無い
  有線LANポートがあれば、先にそのケーブルの確認を案内します（抜けるとアドレスも外れるPCが多いため）。
- **ARP（同じLAN内で機器が必ず応答する仕組み）**で、「電源断・配線不良・IP誤り（ARP応答なし）」と
  「機器は存在するがpingに応答しない設定（ARP応答あり）」を区別します。判定には**測定中に得た新しい
  ARP情報だけ**を使い、PCに残っている古い記録で「存在する」と誤判定しないようにしています。
- **IP重複**は、1回のpingに複数の応答が返る・台帳のMACと違う機器が応答する・ARP表で1つのIPに
  複数のMACがある、のいずれかで報告します。
- ポートは「開」「閉（機器は生きているが待ち受けていない）」「無応答（ファイアウォール/機器停止）」を区別します。
  pingにもTCPにも全く応答が無い場合は、ポートの問題ではなく機器・経路の問題として報告します。

## 設備への配慮

- pingの送信は全体で毎秒200回までに制限しています。このため41台以上では、1台あたりの間隔が0.2秒より延びます（100台で0.5秒）。
- TCPポートは、台帳や `-p` で**指定したものだけ**に接続し、すぐ切断します（接続数に上限のあるPLCを考慮）。
  `netdiag scan` は ping と ARP だけを使い、指定しない限りポートには触れません。
- 管理者権限は不要です。ping は権限不要のICMPソケットで送信し、高分解能タイマーで 1ms 未満まで
  測ります。使えない環境では OS の `ping` コマンドで測定します。

## netdiag コマンド一覧

| コマンド | 内容 |
|---|---|
| `netdiag` | このPCを点検（`netdiag check` と同じ）し、次に試すコマンドを表示 |
| `netdiag check [機器...] [-f 台帳] [-p ポート]` | このPCと機器を点検（`--count` `--duration` `--internet` `-o` `--format text/json/html/csv` `--all`） |
| `netdiag scan [ネットワーク]` | 同じネットワーク上の機器を一覧（`--save 台帳.csv`、`-p` でポートも確認） |
| `netdiag ping <host>` | pingの精密統計（損失の95%上限・中央値/p95/最大・ジッタ） |
| `netdiag soak [機器...] [-f 台帳] --duration 2h` | 長時間の連続監視。瞬断の時刻・長さ・範囲（全機器/一部/1台）とPC側のリンク断を時系列で（`--format text/json/html/csv` `-o`） |
| `netdiag collect [--target IP]` | 不具合報告用に、OSコマンドの生出力と解釈結果をzipに収集（既定でIP・MAC等を伏せる） |
| `netdiag explain [項目]` | チェックの一覧。項目を指定すると、その内容と同じことを手で確かめるコマンド |
| `netdiag scenario <file>` | YAML/JSONのシナリオ（このPCの確認項目 + 機器）で点検。例: [`examples/line1.yaml`](https://github.com/mikawa-bushi/network-check-tool/blob/main/examples/line1.yaml) |
| `netdiag snapshot save/diff` | 正常時のネットワーク設定を保存し、「何が変わったか」を比較 |
| `netdiag peer serve/test` | 2台のPC間でLAN品質（ロス・ジッタ・スループット）を測定 |
| `netdiag mcp` | AIエージェントから点検・機器一覧・ping・連続監視・設定の比較を使うためのMCPサーバー |

AIエージェントから使うには、MCPサーバーとして登録します。Claude Code では `claude mcp add netdiag -- netdiag mcp` です。
ファイルは書き込みません。結果のIPアドレス・MACアドレス・ホスト名は、エージェントが使うAIサービスに送られます。
ほかのエージェントでの登録と、使える機能は [docs/netdiag.md](https://github.com/mikawa-bushi/network-check-tool/blob/main/docs/netdiag.md#ai-agents-netdiag-mcp) にあります。

詳しい設計と全オプションは [docs/netdiag.md](https://github.com/mikawa-bushi/network-check-tool/blob/main/docs/netdiag.md) を参照してください。

---

## English summary

**network-check-tool** helps production engineers check plant networks quickly and precisely:

- `netdiag` alone checks this PC and then suggests the next commands to try.
- `netdiag check -f devices.csv` checks **this PC** (link speed/duplex/errors, IP-setting conflicts,
  gateway, ARP) and **every device on the line** (subnet/route, ping statistics with a 95 % upper
  bound on loss, median/p95/max latency and jitter, fresh ARP evidence that separates "device off"
  from "device ignores ping", IP conflicts, and service ports: open / closed / silent), then names
  the root cause and the next steps. It compares the devices to say where to look first: at one
  device, at what several silent devices share, at a router, or at this PC.
- Device lists are plain CSV saved from Excel (Japanese or English headers, Shift_JIS/UTF-8/UTF-16),
  YAML, JSON or TOML; ports can be numbers or protocol names (`modbus`, `enip`, `opcua`, `s7` …).
- Works offline and unprivileged on Linux and macOS. On Windows, use 0.5.0
  (`pip install "network-check-tool==0.5.0"`);
  `netdiag` needs only the Python standard library. Closed networks are the default — add
  `--internet` to also check external reachability and DNS. Output is in English on a PC with
  an English locale and in Japanese on any other; `--lang en` or `NETDIAG_LANG=en` sets it. Reports: text, JSON, self-contained HTML, CSV.
- `netdiag soak` watches devices for hours and turns "it drops sometimes" into a timeline: when,
  for how long, and whether all devices, some or one dropped together — next to this PC's NIC
  errors (and link drops on Linux) (HTML heatmap, CSV, JSON). While it runs, the terminal shows
  the state of every device, and what to check first within seconds of a drop.
- `netdiag collect` zips the raw output of every OS command netdiag relies on, with IPs, MACs,
  host/user names, SSIDs and domains masked, for bug reports.
- `netdiag scan` discovers devices on a subnet (ICMP + ARP only).
- `netdiag mcp` is an MCP server that lets an AI agent check, scan, ping, soak and compare snapshots. Register it with
  `claude mcp add netdiag -- netdiag mcp`. The IP addresses, MAC addresses and host names in the
  results go to the AI service that the agent uses.
- Install with `pip install network-check-tool`. The command is `netdiag`, but the
  `netdiag` package on PyPI is an unrelated project.
- If pip stops with `externally-managed-environment` (recent Ubuntu and Debian, Homebrew Python),
  run `pipx install network-check-tool`, or install into a virtual environment
  (`python3 -m venv ~/netdiag-env`, then `~/netdiag-env/bin/pip install network-check-tool`).
- Offline install: run `pip download network-check-tool -d wheels` on any PC with
  internet access, then `pip install --no-index --find-links wheels network-check-tool` on the
  plant PC. Every wheel is pure Python, so the two PCs' OS and Python version need not match,
  but both need Python 3.11 or newer (pip on 3.10 downloads 0.5.0).
- The `network-checker` ping dashboard is removed. The last release with it is 0.5.0
  (`pip install "network-check-tool==0.5.0"`).

Exit codes: `0` healthy, `1` problem found, `2` warnings only, `3` incomplete (something could not
be measured), `4` usage error, `5` internal error, `130` interrupted. See [docs/netdiag.md](https://github.com/mikawa-bushi/network-check-tool/blob/main/docs/netdiag.md).

## 開発 / Development

```bash
git clone https://github.com/mikawa-bushi/network-check-tool.git
cd network-check-tool
poetry install --all-extras
poetry run pytest
```

貢献の手順は [CONTRIBUTING.md](https://github.com/mikawa-bushi/network-check-tool/blob/main/CONTRIBUTING.md) を参照してください。

## License

MIT — see [LICENSE](https://github.com/mikawa-bushi/network-check-tool/blob/main/LICENSE).

## Support

- 🐛 [Issue Tracker](https://github.com/mikawa-bushi/network-check-tool/issues)
- 💬 [Discussions](https://github.com/mikawa-bushi/network-check-tool/discussions)
