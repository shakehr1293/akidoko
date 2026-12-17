# 席カメラ（camera2）を Raspberry Pi で動かす手順書

席カメラ `edge/camera2_seats/main.py` を Raspberry Pi 上で画面なし（ヘッドレス）で常時動かすための手順。
サーバ（`server/app/app.py`）とフロントエンドは PC で動かし、Pi からは**席の空き・埋まりの状態だけ**を送る（映像は Pi の外に出さない）。

インストール・カメラ検出・設定ファイル作成・ROI 設定・自動起動の登録は `setup_pi.sh` がまとめて行う。人の手が要るのは次の 4 つだけ。

1. SD カードへの OS の書き込み
2. SSH 鍵の登録
3. sudo のパスワード入力（1〜2 回）
4. ブラウザでの席の範囲（ROI）指定

## 対象

| 項目 | 条件 |
|---|---|
| 機種 | Raspberry Pi 4（メモリ 2GB 以上）/ Raspberry Pi 5 |
| OS | **64bit 版** Raspberry Pi OS（Bookworm 以降。デスクトップ版・Lite 版どちらも可） |
| カメラ | USB Web カメラ（UVC）。USB 3.0 の青いポートに挿す |
| 電源・冷却 | 純正 5V 3A（Pi 5 は 5V 5A）電源、ヒートシンク＋ファン |
| ネットワーク | PC と同じ LAN。初回はインターネット接続が必要（約 1GB のダウンロード） |

32bit 版 OS では PyTorch が動かないため、`setup_pi.sh` は止まる。Pi 3 / Zero 2 W はメモリと速度が足りないため対象外。

## 1. SD カードの準備（PC）

Raspberry Pi Imager で次のように書き込む。

- OS は「Raspberry Pi OS (64-bit)」または「Raspberry Pi OS Lite (64-bit)」を選ぶ。
- 書き込み前の設定（歯車アイコン）で、次を設定する。
  - ホスト名（例：`akidoko-store1`）
  - ユーザー名とパスワード
  - Wi-Fi
  - 「SSH を有効化」

## 2. SSH で接続できるようにする（PC）

```bash
# Pi の IP を調べる（ルータの管理画面、または Pi に画面をつないで hostname -I）
ssh-copy-id <ユーザー名>@<PiのIP>       # パスワードを 1 回入力して鍵を登録
ssh <ユーザー名>@<PiのIP>               # パスワードなしで入れることを確認
```

WSL から `<ホスト名>.local` が引けないことがある。その場合は IP で指定する。

## 3. コードを Pi に置く

GitHub から clone する方法（Pi 上で実行）：

```bash
git clone https://github.com/shakehr1293/BlackKnight.git ~/akidoko
```

非公開リポジトリの場合は、GitHub の認証（Personal Access Token や deploy key）が Pi 側に必要になる。用意できないときは、下の rsync で送る。

PC の作業中のコードをそのまま送る方法（PC 上で実行）：

```bash
rsync -az --exclude .venv --exclude .git --exclude '__pycache__' --exclude '*.db' --exclude '*.pt' \
  ~/akidoko/ <ユーザー名>@<PiのIP>:akidoko/
```

## 4. セットアップを実行する（Pi）

```bash
ssh -t <ユーザー名>@<PiのIP>
cd ~/akidoko
bash edge/deploy/setup_pi.sh
```

スクリプトは次の順に進み、途中で送信先 URL や店舗 ID を聞かれる（Enter で既定値）。

1. 環境チェック（64bit / 機種 / メモリ / Python / ディスク / 電源・温度）
2. 不足している OS パッケージのインストール（`python3-venv`, `libgl1`, `v4l-utils`）
3. `.venv` の作成と Python パッケージのインストール（Pi 4 で 10〜20 分）
4. USB カメラの自動検出（`/dev/v4l/by-id/...`。抜き差ししても変わらないパス）
5. 設定ファイル `edge/deploy/camera2.env` の作成
6. YOLO モデルのダウンロード
7. **ROI（席の範囲）の設定** → 下の「5. 席の範囲を設定する」
8. systemd サービス `akidoko-camera2` の登録・起動（以後は電源を入れるだけで自動起動）
9. ログの確認

途中で止まっても、もう一度実行すれば済んだ手順は飛ばして続きから進む。

主なオプション（`--help` で全部表示）：

| オプション | 内容 |
|---|---|
| `--server-url URL` | 送信先（例：`http://192.168.0.13:3000/api/seats`） |
| `--store-id N` | 店舗 ID |
| `--ncnn` | NCNN 形式に書き出して使う（速くなる） |
| `--imgsz N` | 推論サイズ（既定 640。`--ncnn` のときの既定は 320） |
| `--with-server` | サーバと画面もこの Pi で動かす（下の「Pi 1 台で全部動かす」） |
| `--redo-roi` | ROI を設定し直す |
| `--skip-roi` / `--skip-service` | ROI 設定 / サービス登録を飛ばす |
| `-y` | 質問せず既定値で進める |

## 5. 席の範囲を設定する（PC のブラウザ）

手順 7 で次のように表示されたら、PC のブラウザで URL を開く。

```
PC のブラウザで次のどれかを開いてください:
  http://192.168.0.100:8080
```

1. カメラの静止画の上をドラッグして、席の範囲を 1 つずつ追加する。**追加した順番が席番号（seat_id）になる**。
   - 一覧の ↑↓ で順番を入れ替え、「削除」で消せる。
   - 「画像を撮り直す」で最新の画像に更新できる。
2. カウンタの内側（店員が映る範囲）は範囲に含めない。
3. 「保存して終了」を押すと、`edge/camera2_seats/roi_config/roi_store<店舗ID>.json` に座標と解像度が保存され、スクリプトが次の手順へ進む。

現在のサーバ（`server/app/app.py`）は、**席0 をカウンタ（4 席）、席1・席2 を 4 人テーブル**として扱う。この順番で範囲を作ること。

後から範囲だけ設定し直すとき：

```bash
bash edge/deploy/setup_pi.sh --redo-roi -y
```

ROI 設定ツールだけを起動する場合は、先にサービスを止める（カメラは 1 つのプロセスしか開けない）。

```bash
sudo systemctl stop akidoko-camera2
cd ~/akidoko/edge/camera2_seats
set -a; source ../deploy/camera2.env; set +a
../../.venv/bin/python roi_setup.py
sudo systemctl start akidoko-camera2
```

### Pi 1 台で全部動かす（`--with-server`）

サーバ（`server/app/app.py`）と画面（`frontend/`）も同じ Pi で動かす場合は、次のように実行する。PC のファイアウォールや WSL の設定は不要になる。

```bash
bash edge/deploy/setup_pi.sh --with-server
```

- `akidoko-server`（API、ポート 3000）と `akidoko-web`（画面、ポート 8000）が追加で登録される。席カメラの送信先は自動で `http://127.0.0.1:3000/api/seats` になる。
- 空き状況の画面は、PC やスマホのブラウザで `http://<PiのIP>:8000` を開く。
- DB は `server/database/restaurant.db`。起動のたびに `create_DB.py` が実行されるが、既存のデータは消えない。
- サーバは `flask` コマンドで起動するので、`app.py` の `debug=True`（デバッガを LAN に公開してしまう）は使われない。
- 一度 `--with-server` で登録すると、以後の再実行では付けなくてもサーバ込みで扱う。

## 6. 動作確認

1. サーバを起動する。
   - `--with-server` の場合は自動で起動している。
   - PC で動かす場合は `python server/app/app.py`。WSL 上で動かすと、そのままでは Pi から WSL に届かない。Windows 側で動かすか、WSL のミラーモード（`.wslconfig` の `networkingMode=mirrored`）を使い、Windows ファイアウォールでポート 3000 の受信を許可する。
2. Pi のログを見る：`journalctl -u akidoko-camera2 -f`
   - `[計測] 1回の判定 XXXms（ROIごとの推論 ms: ...）状態=■□□`：判定ごとに出る。■ が使用中、□ が空席。
   - `[送信] 3席中 使用中=1 → OK`：サーバに届いた。
3. 席に座る・立つと、Web 表示が変わること。
   - 反映までの目安は、判定と多数決とデバウンスで約 10 秒、加えて Web 側の更新間隔（20 秒）。
4. Pi を再起動しても、サービスが自動で立ち上がること。

## 7. 速度が足りないとき

`[計測]` の判定時間が判定間隔（既定 1.5 秒）より長い場合は、上から順に試す。

1. NCNN 形式にする：`bash edge/deploy/setup_pi.sh --ncnn -y --skip-roi`
2. 推論サイズをさらに下げる：`--ncnn --imgsz 256`（小さくするほど、遠くの人を見落としやすくなる）
3. それでも重い場合は、人検出をやめて、ROI ごとに空席時の画像との差分で判定する方式に切り替える（未実装）。

ROI ごとに YOLO を 1 回ずつ実行するので、判定時間は「1 回の推論時間 × 席数」になる。

## 8. トラブルシュート

| 症状 | 対処 |
|---|---|
| `USB カメラが見つかりません` | 挿し直す。`v4l2-ctl --list-devices` と `ls /dev/v4l/by-id/` で確認する |
| ブラウザで `カメラ … を開けません` | サービスがカメラを使っている。`sudo systemctl stop akidoko-camera2` |
| ブラウザで設定ページが開かない | PC と Pi が同じ LAN にあるか確認する。ポートを変えるなら `--port` |
| `[送信] 失敗（ネットワークエラー）` | `camera2.env` の `AKIDOKO_SERVER_URL` と、サーバの起動・ファイアウォールを確認する |
| `[ROI] 警告: … はみ出しています` | ROI を作ったときと解像度が違う。`--redo-roi` で作り直す |
| `CUDA 版の PyTorch が入っています` | スクリプトが `.venv` を作り直して CPU 版を入れる。そのまま待つ |
| `電圧不足または熱による速度低下` | 電源アダプタと冷却を見直す。`vcgencmd get_throttled` が `0x0` なら正常 |

設定は `edge/deploy/camera2.env` で変えられる。変えたら `sudo systemctl restart akidoko-camera2` で反映する。
