# Pi起動時のLiDAR監視（MANUAL限定）

## 確認済みの既存構成

ユーザーのPiには `mavproxy.service` と `lidar-safety.service` が登録され、
どちらも `enabled`。新しい別名のサービスは作らず、既存のLiDARサービスを更新する。
`enabled`は起動設定であり、距離受信・HOLD制御の動作成功を保証しない。

- MAVProxy: `/usr/bin/python3 -m MAVProxy.mavproxy`。ユーザー環境では仮想環境外に導入済み。
- MAVProxyの転送先: LiDAR `127.0.0.1:14551`、Mission Planner `100.113.12.10:14550`。
- LiDAR: 今回は手動試験と同じ `/home/pi/mavenv/bin/python` を使う。
- リポジトリ: `/home/pi/GitHub/workshop`、実行ユーザー: `pi`。
- `Requires=mavproxy.service` と `After=mavproxy.service` は既存構成を維持。
- カメラ、backend、frontend、FCパラメータ、MAVProxy設定は変更しない。
  現在のMAVProxyにはbackend用14552の転送がない。backendを再開する場合は別途確認する。

## 自動起動時の動作と限界

`lidar-safety.service`は`--armed-hold-test --target-system 1`で起動する。
これはDry-runではなく、MANUALで100cm以下・無効な距離・500msの受信途絶を検知するとHOLDを要求する。
STEERINGはPythonの制御対象外。距離受信は継続し、停止は設定済みのArduRover標準機能に任せる。
AUTO/GUIDEDもPythonのHOLD制御対象外。障害物を除去しただけではPythonは走行モードへ戻さない。

**FCはDISARMの状態で起動し、LiDAR監視の開始・距離受信を確認してから手動ARMする。**
サービスはARM/DISARMを送らず、モード切替以外の駆動指令も送らない。
Piだけを再起動してFCがARM済みの場合、起動時チェックでエラー停止する。
その場合は操作者が停止・DISARMし、監視サービスを手動再起動する。

| 終了条件 | 終了コード | サービスの動作 |
|---|---:|---|
| 起動後10秒以内に対象FCのHEARTBEATが来ない | 75 | 5秒待って再試行 |
| HOLDを3回要求しても未確認、監視開始後のHEARTBEAT途絶、ARM済み起動、二重起動など | 2 | 停止。自動再起動しない |
| その他の例外 | 1 | 停止。自動再起動しない |
| 操作者による終了 | 0 | 停止 |

`Restart=no`と`RestartForceExitStatus=75`で、起動待ちだけを再試行する。
この設計によりHOLD失敗後のサービス再起動で「最大3回」の制限を繰り返しリセットしない。
プロセスの異常終了や稼働中の通信断から自動復旧する機能はない。
MAVProxyを停止/再起動すると依存先のLiDAR監視も停止する場合があるため、
停止・DISARMと通信回復を確認後、LiDARサービスを明示的に再起動する。

**Pi電源断・フリーズ・中継通信断に対する停止をPythonのみでは保証できない。**
`systemctl stop`やプロセス終了も、車輪停止やDISARMの操作にはならない。
初回確認は車輪を浮かせ車体を固定して行う。自動起動の追加は接地走行の安全性の保証ではない。

## 導入（ユーザーがPiのSSHターミナルで実施）

1. 車両を停止・DISARMし、手動起動のLiDAR監視をCtrl+Cで終了する。
   旧版は二重起動ロックがないため、更新前の手動プロセスは必ず終了する。
2. 既存サービスを停止し、PCからpush済みの変更を取得する。
   未コミット変更がpullと競合した場合はresetせず内容を確認する。

```bash
sudo systemctl stop lidar-safety.service
cd ~/GitHub/workshop
git status -sb
git pull --ff-only origin main
/home/pi/mavenv/bin/python -c "import pymavlink, serial; print('libraries OK')"
/home/pi/mavenv/bin/python -B -m unittest discover -s Rover/script -p 'test_lidar_safety.py'
```

テストが成功してから次へ進む。仮想環境のactivateは不要。

3. 導入前の設定を確認してバックアップし、同名サービスを更新する。
   以下はユーザーが提示した `/etc/systemd/system/lidar-safety.service` が存在する構成用。
   `systemctl cat`で未知のdrop-inが出た場合は上書き内容を確認してから進める。

```bash
systemctl cat lidar-safety.service --no-pager
```

バックアップと導入（各処理が成功した場合のみ次へ進む）:

```bash
lidar_backup_dir="$HOME/lidar-service-backup-$(date +%Y%m%d-%H%M%S)"
mkdir -m 700 "$lidar_backup_dir" &&
  sudo cp -a /etc/systemd/system/lidar-safety.service "$lidar_backup_dir/" &&
  sudo install -m 0644 Rover/script/lidar-safety.service /etc/systemd/system/lidar-safety.service &&
  sudo systemctl daemon-reload
```

4. Pi側でサービス構文を確認する。エラーがあれば開始せず確認する。

```bash
sudo systemd-analyze verify /etc/systemd/system/lidar-safety.service
systemctl cat lidar-safety.service --no-pager
```

`ExecStart`が `/home/pi/mavenv/bin/python` と `--armed-hold-test` を含むことを確認する。

5. 自動起動を維持し、その場でも起動する。FCはDISARM、スロットルはニュートラル。

```bash
sudo systemctl enable mavproxy.service lidar-safety.service
sudo systemctl start mavproxy.service
sudo systemctl start lidar-safety.service
systemctl is-enabled mavproxy.service lidar-safety.service
systemctl status lidar-safety.service --no-pager -l
journalctl -u lidar-safety.service -b -n 50 --no-pager
```

## 起動後の確認

- `active (running)`と、対象FCの確認ログを確認する。
- `ARMED HOLD TEST active`と`HOLD commands enabled in MANUAL only`が出ること。
- `armed=False`を確認し、距離受信が安定するまで待つ。
  最初の`fault=none`だけでは受信確認にならない。HOLD・DISARMで障害物を出し入れし、
  `fault=obstacle`と`fault=none`が切り替わることも確認する。
- MANUALでの停止、HOLD維持、手動MANUAL復帰後の再監視を車輪を浮かせて確認する。
- STEERINGではPythonの`HOLD requested`が出ないことを確認する。
- 車両を停止・DISARMしてPiを再起動し、SSHで監視コマンドを実行せずに上記ログを確認する。
  PC/Mission Plannerが未接続でもローカル14551で監視できることを確認する。

稼働中の確認:

```bash
journalctl -u lidar-safety.service -f
pgrep -af '[l]idar_safety.py'
fuser -v /dev/ttyACM0
vcgencmd measure_temp
vcgencmd get_throttled
```

`journalctl -f`のCtrl+Cはログ表示だけを終了し、サービスは動き続ける。
USBを開くのはMAVProxyだけ。LiDARはUDPで受信する。

## 手動試験・停止・復旧

同じユーザーの新しい監視プロセス同士はロックで二重起動を拒否する。
ロックファイルは `~/.cache/rover-lidar-safety/monitor.lock`。稼働中に削除しない。
旧版や別ユーザーのプロセス、別のUDPツールとの競合までは防げない。

手動Dry-runへ切り替える場合は、車両を停止・DISARMしてから:

```bash
sudo systemctl stop lidar-safety.service
cd ~/GitHub/workshop
/home/pi/mavenv/bin/python -B Rover/script/lidar_safety.py --dry-run
```

手動試験をCtrl+Cで終了し、停止・DISARMを確認して自動監視へ戻す:

```bash
sudo systemctl restart lidar-safety.service
journalctl -u lidar-safety.service -b -n 30 --no-pager
```

自動起動を解除する場合（車両停止・DISARM後）:

```bash
sudo systemctl disable --now lidar-safety.service
```

バックアップへ戻す場合も停止・DISARM後に行う。保存したディレクトリ内の
`lidar-safety.service`を同じ導入先へ戻し、daemon-reloadする。
スクリプトやMAVProxyを更新・再起動した後は、自動で監視が復旧したと考えずログを確認する。

## 検証範囲

WindowsではPython模擬試験・構文確認・サービス設定の静的確認を行う。
Linuxのファイルロックは模擬検証。実際のsystemd起動、OS再起動、Linux上のロック競合、
MAVProxy起動順、4.7.3での車輪停止は、今回の変更について実機未検証。

参照:
- [systemdの再起動条件](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html#RestartForceExitStatus=)
- [既存の手動試験手順](lidar_safety_python.md)
