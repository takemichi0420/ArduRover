# Python版 LiDAR安全監視（DISARM制御試験用）

対象構成は Pixhawk 2.4.8 / ArduRover 4.7.1、Pi Zero 2 W / Raspbian 13
（trixie）、TF-Luna。既存Lua版・パラメータファイル・FC本体は変更しない。

## 動作

- USB `/dev/ttyACM0`、115200、MAVLink 2、pymavlinkを使用する。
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
- MANUAL=0、STEERING=3でのみ停止判断を保持し、HOLD=4を要求する。
  停止判断は障害物除去後もプロセス終了まで解除しない。
- HOLD要求はコマンド176、2秒間隔・プロセス全体で最大3回。
  ACK受領だけでは成功とせず、対象HEARTBEATのcustom_mode=4で確認する。
  最後の要求から2秒経っても未確認ならエラー終了する。
- HOLD確認後はモード変更を送信しない。手動操作などでHOLDを上書きされたら
  警告して終了する。外部操作による再発進を阻止するインターロックではない。
- HEARTBEATが3秒以上途絶した場合やUSB例外ではエラー終了。自動再接続はしない。
  Ctrl+Cを含む終了時に接続を閉じる。自動ARM・自動再発進・モード復元はしない。
- Dry-runが既定。Dry-runでも10Hz配信要求は送るが、モード変更は送らない。
  `--hold-test` は起動時・実行中ともDISARM必須。ARMを検出すると終了する。
  本版にARM中の実走行制御を有効化するオプションはない。

**Piの電源断、フリーズ、USB通信断に対する停止はPythonだけでは保証できない。**
HEARTBEATに基づくDISARM確認にも通信遅延があるため、試験中はARMしないこと。
DISTANCE_SENSORにはLua APIと同じセンサー状態がない。受信の継続はセンサー内部の
測定更新を保証しない。FCが古い値を再送し続ける故障はこの受信途絶監視では検出できない。
本版のHOLD試験は車輪が動かない状態で実施し、停止距離や走行時の安全性の保証に使わない。
USBポートは他のプロセスと共有せず、既存Luaや他の制御との干渉も確認する。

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
~/.venvs/rover-lidar/bin/python -m pip install pymavlink
source ~/.venvs/rover-lidar/bin/activate
```

Dry-run（オプション省略時も同じ）:

```bash
python Rover/script/lidar_safety.py --dry-run
```

DISARMを維持し、MANUALまたはSTEERINGでHOLD制御試験:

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

## ローカル検証

```bash
python -B -m unittest discover -s Rover/script -p 'test_lidar_safety.py' -v
git diff --check
```

標準ライブラリだけで模擬距離、500ms境界、対象モード、無効値、送信元の除外、
DISARM制限、HEARTBEAT途絶、送信回数上限、HOLD確認、自動再発進なし、
MAVLinkコマンド引数、Dry-run、終了時closeを確認する。
実際のシリアル通信、pymavlinkによる符号化、10Hz配信、停止遅延、実車のHOLD移行、
Raspbian上の動作と長時間負荷は未検証。ユーザー提供の既存実機試験結果は
この新規ファイルでの試験結果ではない。

参照仕様:
- [MAVLink DISTANCE_SENSOR](https://mavlink.io/en/messages/common.html#DISTANCE_SENSOR)
- [ArduPilot モード取得・変更](https://ardupilot.org/dev/docs/mavlink-get-set-flightmode.html)
