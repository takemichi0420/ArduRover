# Python版 LiDAR安全監視（DISARM試験・車輪を浮かせたARM試験用）

対象構成は Pixhawk 2.4.8 / ArduRover 4.7.3（ユーザーが更新済み）、Pi Zero 2 W / Raspbian 13
（trixie）、TF-Luna。既存Lua版・パラメータファイル・FC本体は変更しない。

## Pi起動時の自動起動

[自動起動の導入・確認手順](lidar_safety_autostart.md)を参照。
既存MAVProxyの自動起動を使い、登録済みの`lidar-safety.service`を更新する。
サービスは`--armed-hold-test`でMANUALのHOLD制御を有効にする。
引数なしの手動実行は従来どおりDry-run。起動時のDISARM必須条件も維持する。

## 動作

- 既定接続先は `udpin:127.0.0.1:14551`。MAVProxy経由でMAVLink 2を受信する。
  backendはUDP 14552、Mission PlannerはUDP 14550を使用する。
  USB直接接続は `--device /dev/ttyACM0` を明示する（115200）。
- 最長10秒待ち、ArduPilot（autopilot=3）、地上Rover（type=10）、
  component=1のHEARTBEATで対象を決定する。以降は同じsystem/componentだけを処理。
  `--target-system N` で期待するsystem IDを指定できる。
  この確認は機種のハードウェアIDやFirmwareバージョンの照合ではない。
- コマンド511でDISTANCE_SENSOR（132）を100000µs間隔で要求する。
  ACKを記録するが、要求だけで実際の10Hz配信は保証しない。
- センサーID=10、orientation=0だけを監視する。100cm以下で停止判断。
- 対象センサーの受信が500ms以上途絶した場合（初回未受信を含む）も停止判断。
  `--timeout-ms` で変更可能。ローカルmonotonic時計を使用し、通常の待機刻みは50ms。
  OSスケジューリングを含めた実際の反応時間は実機で測定すること。
- 距離0、計測範囲外、範囲定義不正、signal_quality=1または範囲外を
  無効データとして即座に停止判断。signal_quality=0は品質不明として許容する。
  covariance=255も「不明」であり、それだけでは停止しない。
  Lua版と違い、最大距離を超えた値も保守的に無効扱いとする。
- MANUAL=0でのみ停止判断を保持し、HOLD=4を要求する。
  停止判断は障害物除去だけでは解除しない。
- STEERING=3では距離受信・異常ログだけを継続し、PythonはHOLDを要求しない。
  障害物停止はArduRover標準機能とFCの設定に任せる。Pythonはその設定を変更しない。
  AUTO/GUIDEDもPythonのHOLD制御対象外。標準の障害物停止はHOLDへの切替ではなく、
  障害物除去後に操縦指令やミッションに従って走行を再開する場合がある。
  標準機能の有効設定・センサー状態は別途FC側で確認する。
- HOLD要求はコマンド176、同じ停止処理内で2秒間隔・最大3回。
  ACK受領だけでは成功とせず、対象HEARTBEATのcustom_mode=4で確認する。
  最後の要求から2秒経っても未確認ならエラー終了する。
- HOLD中はモード変更を送信しない。`--armed-hold-test` では、HOLD確認後に
  対象FCがMANUALへ戻ったことをHEARTBEATで確認すると監視を再開する。
  停止保持と要求回数をリセットし、最新の距離・受信時刻を使って即時再判定する。
  障害物・無効値・途絶が残っていれば、待機猶予を設けず再びHOLDを要求する。
  新しい停止処理の初回要求は直ちに送信し、その再送は2秒間隔・最大3回とする。
  ARM/DISARM変化・障害物除去・MANUAL継続だけでは回数をリセットしない。
  STEERINGへの外部切替は例外として、HOLD確認前・確認後ともエラー終了しない。
  停止保持・送信回数・未確認の再送を解除して待機し、MANUALへ戻れば最新データで
  再判定する（Dry-run・DISARM限定試験でも同じ）。既に送ったコマンドは取り消せず、
  切替をHEARTBEATで観測するまでの通信遅延もある。
  `--hold-test` でのHOLDからMANUALへの直接解除、またはHOLDから
  STEERING/MANUAL以外への解除は従来どおりエラー終了する。
  外部操作による再発進を阻止するインターロックではない。
- 初回対象HEARTBEAT待ちの10秒タイムアウトは終了コード75。
  自動起動サービスはこの場合だけ5秒後に再試行する。
  監視開始後のHEARTBEAT途絶、HOLD失敗、ARM済み起動などの安全上の中断は終了コード2、
  その他の例外は1。サービスはこれらでは自動再起動せず、停止・DISARMと原因確認後に手動再起動する。
- Linuxでは同じユーザーの二重起動をファイルロックで拒否する。
  自動起動中に別のDry-runを起動してもUDP受信を奪わない。旧版や別ユーザーは保護対象外。
- HEARTBEATが3秒以上途絶した場合やUSB例外ではエラー終了。自動再接続はしない。
  Ctrl+Cを含む終了時に接続を閉じる。自動ARM・自動再発進・モード復元はしない。
- Dry-runが既定。Dry-runでも10Hz配信要求は送るが、モード変更は送らない。
  `--hold-test` は起動時・実行中ともDISARM必須。ARMを検出すると終了する。
  `--armed-hold-test` はDISARMで起動後、手動ARMしても監視を継続する。
  起動時にすでにARM済みならコマンドを送らずエラー終了する。
  3モードのオプションは同時指定不可。ARM対応もMANUALのみ制御する。
  ARM前の障害物・途絶・無効値でもHOLD要求するため、異常があればARMせず調査する。

**Piの電源断、フリーズ、USB通信断に対する停止はPythonだけでは保証できない。**
HEARTBEATに基づくDISARM確認にも通信遅延がある。DISARM限定試験ではARMしないこと。
ARM対応モードでも自動ARM/DISARM・スロットル指示は送らない。
**HOLD確認は車輪の停止確認ではない。Ctrl+Cや異常終了もモーター停止操作ではない。**
操作者が停止・DISARMを確認してから終了すること。HOLDの外部上書きを阻止しない。
DISTANCE_SENSORにはLua APIと同じセンサー状態がない。受信の継続はセンサー内部の
測定更新を保証しない。FCが古い値を再送し続ける故障はこの受信途絶監視では検出できない。
DISARM試験は車輪が動かない状態で、ARM試験は車輪を浮かせ車体を固定して実施する。
これらの試験を停止距離や接地走行の安全性の保証に使わない。
USBポートは他のプロセスと共有せず、既存Luaや他の制御との干渉も確認する。

## MAVProxy経由の接続

USBを開くのはMAVProxy 1プロセスのみ。LiDAR監視はUDP 14551、backendはUDP 14552で
受信する。従来backendに指定していた14551はLiDAR専用へ変更した。
**引数を省略したLiDAR監視はUSBを開かず、UDP 14551を待ち受ける。**
MAVProxyが起動していなければ対象HEARTBEATを受信できず終了する。

DISARM状態で、旧Dry-run・計測コード・既存MAVProxyを終了してから開始する。
backendの旧14551設定も下記の方法で14552へ移行する。
`ss -lunp` でポートの使用者、`fuser -v /dev/ttyACM0` でUSBの使用者を確認する。

Piターミナル1（`mavenv`にMAVProxy導入済みの場合）:

```bash
source ~/mavenv/bin/activate
mkdir -p ~/mavproxy-test
cd ~/mavproxy-test
MAVLINK20=1 python3 -m MAVProxy.mavproxy \
  --master=/dev/ttyACM0 \
  --baudrate=115200 \
  --mavversion=2.0 \
  --streamrate=-1 \
  --out=udp:127.0.0.1:14551 \
  --out=udp:127.0.0.1:14552 \
  --out=udp:100.113.12.10:14550 \
  --cmd="set mavfwd true; set mavfwd_rate false"
```

`100.113.12.10` はユーザーが以前使用したWindows側IP。現在のPCアドレスと到達性を
確認して必要なら置き換える。Mission PlannerではUDP 14550で接続する。
MAVProxyは動かしたままにし、別のPiターミナルでLiDARを起動する。

```bash
cd ~/GitHub/workshop
source ~/mavenv/bin/activate
python Rover/script/lidar_safety.py --dry-run
```

`--device udpin:127.0.0.1:14551` を明示しても同じ。
この経路でも10Hz受信、DISARMでのHOLD切替、CPU負荷・温度を確認してからARM試験へ進む。
MAVProxy停止時にもHOLD送信は保証できない。旧版の中継通信・HOLD切替はユーザー確認済み。
今回のMANUAL限定化・STEERING待機/復帰は、中継経由を含め実機未検証。

### 既存backendサービスの移行

リポジトリの `Rover/backend/rover-backend.service` は14552へ変更済み。
ただし **git pullだけでは `/etc/systemd/system` の導入済みサービスは更新されない。**
Piで操作者が以下を確認する（CodexからPiでは実行していない）。

```bash
systemctl cat rover-backend.service
systemctl show rover-backend.service -p Environment
```

旧14551が設定されていれば、DISARM・監視停止中に既存設定を維持したまま
`sudo systemctl edit rover-backend.service` で以下の上書き設定を保存する。

```ini
[Service]
Environment=MAVLINK_CONNECTION=udpin:127.0.0.1:14552
```

```bash
sudo systemctl daemon-reload
sudo systemctl restart rover-backend.service
systemctl show rover-backend.service -p Environment
```

手動backend起動時も `MAVLINK_CONNECTION=udpin:127.0.0.1:14552` を指定する。
環境変数が未指定ならコードの既定値14552が使われる。既存環境変数の14551は
コードの既定値より優先されるため、必ず確認する。
既存MAVProxyサービスを使う場合は二重起動せず、その転送先にも14551/14552の両方を設定する。

### USB直接接続を使う場合

MAVProxyや他のUSB利用者を終了してから次を実行する。

```bash
python Rover/script/lidar_safety.py --device /dev/ttyACM0 --dry-run
```

USB直接接続とMAVProxy中継は同時使用しない。

## Raspberry Piで手動実行

PowerShellからのSSH接続はユーザーが行う。以下は接続後のPi上で実行する。
既存cloneの実際のパスに移動し、ユーザー変更がないことを確認して取得する。

```bash
cd /path/to/ArduRover
git status --short
git branch --show-current
git pull --ff-only origin main
git log -1 --oneline
```

変更や分岐があれば先に内容を確認し、reset/forceで解消しない。
既存のpymavlink導入済み仮想環境があれば、そのPythonを使用する。
未導入の場合は専用仮想環境を作成する（システムPythonへpipしない）。

```bash
python3 -m venv ~/.venvs/rover-lidar
~/.venvs/rover-lidar/bin/python -m pip install pymavlink pyserial
source ~/.venvs/rover-lidar/bin/activate
```

Dry-run（オプション省略時も同じ、事前にMAVProxyを起動）:

```bash
python Rover/script/lidar_safety.py --dry-run
```

DISARMを維持し、MANUALでHOLD制御試験:

```bash
python Rover/script/lidar_safety.py --hold-test
```

`HOLD confirmed by target HEARTBEAT` を確認する。障害物除去後もHOLDが継続する
ことをFC側でも確認する。再試験はCtrl+Cで終了し、DISARMのまま状況を確認して
手動でモードを戻し、プログラムを再起動する。試験終了時も自動復元はない。

別のPiターミナルでCPU・メモリ・温度を測定:

```bash
pgrep -af '[l]idar_safety.py'
top -p "$(pgrep -f '^python Rover/script/lidar_safety.py' | head -n 1)"
ps -C python,python3 -o pid,etime,pcpu,pmem,rss,args
free -h
watch -n 2 'vcgencmd measure_temp; vcgencmd get_throttled; free -m'
```

`top -p` のPIDが取れない場合は、`pgrep -af`で表示した該当PIDを手動指定する。
RSSはKiB、psのCPU値は起動後の平均。瞬時負荷はtopで確認する。
vcgencmdがない場合は `cat /sys/class/thermal/thermal_zone0/temp`（ミリ℃）。
今回のWindows検証でPiのCPU使用率・温度・メモリは測定していない。

## 車輪を浮かせたARM対応試験

旧版ではユーザーがARM中の車輪空転停止を確認済み。
MANUAL限定版の35件の模擬試験とHOLDでのDry-run距離受信はユーザーがPiでも確認済み。
自動起動・更新後のモード切替/実停止は実機未検証。
Piの高温と過去の受信途絶の原因は未解決。冷却と単独USB接続を確認してから実施する。

1. 放熱対策を行い、車輪が接地しないよう車体を固定する。回転部に触れずに
   駆動電源を遮断できるよう準備し、スロットルはニュートラルにする。
2. Dry-run・計測コードなど別のLiDAR受信プログラムを終了する。
   中継時はMAVProxyだけがUSBを開き、14551をほかのプログラムが使っていないことを確認する。
   USB直接接続を選ぶ場合はMAVProxyも終了し、USBが未使用であることを確認する。
3. DISARMのまま手動でMANUALにし、前方100cm以内を空けて下記コマンドを実行する。
4. `ARMED HOLD TEST active`、`mode=0 armed=False fault=none stop_latched=False`
   を確認する。初期表示だけでは受信確認にならないため、少なくとも数秒待ち、
   `distance_timeout`等の異常やHOLD要求が出ないことを確認する。
5. 操作者が手動ARMし、`mode=0 armed=True` を確認して低いスロットルで空転させる。
   障害物は回転部に近づかずLiDARの前方100cm以内へ置く。
6. `HOLD confirmed by target HEARTBEAT` と `mode=4`、実際の車輪停止を確認する。
   止まらない場合は独立した停止手段を使い、再送やログ待ちで回転を続けない。
7. スロットルをニュートラルにし、障害物除去後もHOLD・停止が続くことを確認する。
   手動DISARMして `armed=False` を確認した後、Ctrl+Cで監視を終了する。
   続けて試験する場合は、下記の監視再開手順を使える。

今回確認済みのPiの配置・仮想環境を使う例:

```bash
cd ~/GitHub/workshop
source ~/mavenv/bin/activate
python Rover/script/lidar_safety.py --armed-hold-test
```

### MANUALへ戻して監視を再開する（ARM対応モードのみ）

1. HOLDで車輪が止まったことを確認し、スロットルをニュートラルへ戻す。
2. 障害物を除去し、`fault=none` を確認する。
3. プロポなどでMANUALへ戻す。プログラムの再起動は不要。
4. `Monitoring resumed after HOLD -> mode 0` と現在の状態を確認する。
   障害物・無効データ・受信途絶があれば即時に再度HOLDを要求する。
5. 状態が正常なら、低スロットルで次の車輪空転・障害物検出試験を行う。

HEARTBEATからは変更元がプロポかMission Plannerかbackendかを判別できないため、
いずれからのMANUAL変更でも再開する。Python自身はMANUALへの変更、
ARM、スロットル指示を送らない。障害物除去だけで自動再発進もしない。
**手動のモード変更は監視が確認するより先にFCで反映される。スロットルが残っていると
直ちに回転する可能性があるため、HOLD解除前に必ずニュートラルへ戻す。**
プログラムが通信異常やHOLD要求失敗で終了している場合、この再開機能は働かない。
その場合は停止・DISARMを確認し、原因解消後に再起動する。

停止閾値100cm、途絶500msは従来と同じ。
HOLD要求が失敗したまま終了する場合も、自動DISARMや強制モーター停止は行わない。

## STEERINGとの切替確認

1. DISARM状態で監視を起動し、手動でSTEERINGへ切り替える。
2. `STEERING: Python HOLD control inactive` を確認する。
3. 障害物を置いてもPythonから`HOLD requested`が出ないことを確認する。
   `fault=obstacle`等の距離ログは引き続き表示される。
4. 障害物を除去してMANUALへ戻し、現在の距離が正常ならHOLD要求が出ないことを確認する。
5. MANUALで再び障害物を置き、HOLD要求と対象HEARTBEATによる確認を確かめる。

MANUALでHOLD要求中/確認済みからSTEERINGに切り替えた場合も待機へ移る。
標準機能での車輪停止・障害物除去後の挙動は別途実機で検証する。
ARM対応試験では、どのモードへ切り替える前もスロットルをニュートラルへ戻す。

## ローカル検証

```bash
python -B -m unittest discover -s Rover/script -p 'test_lidar_safety.py' -v
git diff --check
```

標準ライブラリだけで模擬距離、500ms境界、対象モード、無効値、送信元の除外、
DISARM制限、HEARTBEAT途絶、送信回数上限、HOLD確認、自動再発進なし、
MAVLinkコマンド引数、Dry-run、終了時closeを確認する。
STEERINGでは障害物・無効値・途絶でHOLDを送らないこと、未確認再送の取消、
HOLD後のSTEERING待機、MANUAL復帰時の即時判定、異なる送信元による解除防止も確認する。
ARM対応追加では、モード排他、ARM済み起動の拒否、手動ARM後の障害物・無効値・途絶、
対象外モード/送信元、再送上限、HEARTBEAT確認、ARM/DISARM指示を送らないことも確認する。
既存版についてはユーザーがPiで模擬試験13件、DISARMのMANUALからHOLDへの切替、
障害物除去後のHOLD維持を確認済み。受信途絶の報告もあり、原因は未特定。
ユーザーはARM対応版で、車輪空転中の障害物検出・HOLD切替・実際の車輪停止を確認済み。
今回のMANUAL限定化・STEERING待機/復帰は模擬試験のみ。繰り返し停止の実機動作、
車輪停止時間、接地走行、長時間信頼性は未検証。

参照仕様:
- [MAVLink DISTANCE_SENSOR](https://mavlink.io/en/messages/common.html#DISTANCE_SENSOR)
- [ArduPilot モード取得・変更](https://ardupilot.org/dev/docs/mavlink-get-set-flightmode.html)
