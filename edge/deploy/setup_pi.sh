#!/usr/bin/env bash
# =====================================================================
# あきドコ？ 席カメラ（camera2）の Raspberry Pi セットアップ
#
#   bash edge/deploy/setup_pi.sh [オプション]
#
# 1. 環境チェック（64bit / 機種 / メモリ / Python / ディスク / 電源・温度）
# 2. apt で不足パッケージを入れる（sudo のパスワードを聞かれる）
# 3. .venv を作って Python パッケージを入れる（Pi 4 で 10〜20 分）
# 4. USB カメラを自動検出
# 5. 設定ファイル edge/deploy/camera2.env を作る
# 6. YOLO モデルをダウンロード（--ncnn なら NCNN 形式にも書き出す）
# 7. ブラウザで ROI（席の範囲）を設定する
# 8. systemd サービスとして登録・起動
# 9. 動作ログを確認
#
# 何度実行してもよい（済んでいる手順は短時間で通過する）。
#
# オプション:
#   --server-url URL   送信先（例: http://192.168.0.13:3000/api/seats）
#   --store-id N       店舗 ID
#   --camera DEV       カメラ（省略時は自動検出）
#   --width W --height H  カメラ入力の解像度（既定 640x480）
#   --interval SEC     判定間隔（既定 1.5）
#   --ncnn             NCNN 形式に書き出して使う（Pi で速くなる）
#   --imgsz N          推論サイズ（--ncnn のときは書き出しサイズにもなる。既定 320）
#   --port N           ROI 設定ページのポート（既定 8080）
#   --redo-roi         ROI 設定ファイルがあっても設定し直す
#   --skip-roi         ROI 設定をしない（既存の設定ファイルを使う）
#   --skip-service     systemd 登録をしない
#   --with-server      サーバ（server/app）と画面（frontend）もこの Pi で動かす
#                      （送信先は自動で http://127.0.0.1:3000/api/seats。画面は http://<PiのIP>:8000）
#   -y, --yes          質問せず既定値で進める
# =====================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
APP_DIR="$REPO_DIR/edge/camera2_seats"
VENV="$REPO_DIR/.venv"
PY="$VENV/bin/python"
ENV_FILE="$SCRIPT_DIR/camera2.env"
SERVICE_NAME="akidoko-camera2"
MODEL_PT="yolo26n.pt"

SERVER_URL=""; STORE_ID=""; CAMERA=""; WIDTH=""; HEIGHT=""; INTERVAL=""
USE_NCNN=0; IMGSZ=""; PORT=8080; REDO_ROI=0; SKIP_ROI=0; SKIP_SERVICE=0; YES=0; WITH_SERVER=0
SERVER_SERVICE="akidoko-server"; WEB_SERVICE="akidoko-web"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --server-url) SERVER_URL="$2"; shift 2 ;;
    --store-id) STORE_ID="$2"; shift 2 ;;
    --camera) CAMERA="$2"; shift 2 ;;
    --width) WIDTH="$2"; shift 2 ;;
    --height) HEIGHT="$2"; shift 2 ;;
    --interval) INTERVAL="$2"; shift 2 ;;
    --ncnn) USE_NCNN=1; shift ;;
    --imgsz) IMGSZ="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --redo-roi) REDO_ROI=1; shift ;;
    --skip-roi) SKIP_ROI=1; shift ;;
    --skip-service) SKIP_SERVICE=1; shift ;;
    --with-server) WITH_SERVER=1; shift ;;
    -y|--yes) YES=1; shift ;;
    -h|--help) sed -n '2,/^# =\{5,\}$/p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "不明なオプション: $1（--help で一覧）" >&2; exit 2 ;;
  esac
done

# 以前 --with-server で登録済みなら、指定が無くてもサーバ込みで扱う（再実行で外れないように）
if [[ -f "/etc/systemd/system/$SERVER_SERVICE.service" ]]; then
  WITH_SERVER=1
fi

step() { echo; echo "===== $* ====="; }
info() { echo "  $*"; }
warn() { echo "  [警告] $*"; }
die()  { echo "  [エラー] $*" >&2; exit 1; }

# 質問する（--yes なら既定値）。ask 変数名 "質問" "既定値"
ask() {
  local __var="$1" __q="$2" __def="$3" __ans=""
  if [[ $YES -eq 1 || ! -t 0 ]]; then
    __ans="$__def"
  else
    read -r -p "  $__q [$__def]: " __ans || true
    __ans="${__ans:-$__def}"
  fi
  printf -v "$__var" '%s' "$__ans"
}

# 既存の camera2.env の値を読む（無ければ空）
env_get() {
  [[ -f "$ENV_FILE" ]] || return 0
  grep -E "^AKIDOKO_$1=" "$ENV_FILE" | tail -1 | cut -d= -f2- || true
}

# ---------------------------------------------------------------------
step "1/9 環境チェック"
ARCH="$(uname -m)"
[[ "$ARCH" == "aarch64" ]] || die "64bit 版 Raspberry Pi OS が必要です（現在: $ARCH）。32bit 版では PyTorch が動きません"
MODEL_NAME="$(tr -d '\0' < /proc/device-tree/model 2>/dev/null || echo 不明)"
info "機種: $MODEL_NAME"
if [[ "$MODEL_NAME" != *"Raspberry Pi 4"* && "$MODEL_NAME" != *"Raspberry Pi 5"* ]]; then
  warn "対象は Raspberry Pi 4 / 5 です。この機種では遅すぎる・メモリ不足になる可能性があります"
fi
MEM_MB=$(( $(grep MemTotal /proc/meminfo | awk '{print $2}') / 1024 ))
info "メモリ: ${MEM_MB}MB"
(( MEM_MB >= 1800 )) || warn "メモリが 2GB 未満です。PyTorch の読み込みで不足する可能性があります"
PY_SYS="$(command -v python3 || true)"
[[ -n "$PY_SYS" ]] || die "python3 がありません"
PY_VER="$(python3 -c 'import sys; print(f"{sys.version_info[0]}.{sys.version_info[1]}")')"
info "Python: $PY_VER"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
  || die "Python 3.11 以上が必要です（Raspberry Pi OS Bookworm 以降を使ってください）"
FREE_GB=$(( $(df -Pk "$REPO_DIR" | awk 'NR==2{print $4}') / 1024 / 1024 ))
info "空きディスク: ${FREE_GB}GB"
if [[ ! -d "$VENV" ]] && (( FREE_GB < 3 )); then
  die "空きディスクが 3GB 未満です（PyTorch などのインストールに必要）"
fi
if command -v vcgencmd >/dev/null; then
  info "温度: $(vcgencmd measure_temp | cut -d= -f2)  電源/熱: $(vcgencmd get_throttled | cut -d= -f2)"
  [[ "$(vcgencmd get_throttled)" == "throttled=0x0" ]] \
    || warn "電圧不足または熱による速度低下の記録があります。純正 5V 3A 電源と冷却を確認してください"
fi
RUN_USER="$(id -un)"
info "実行ユーザー: $RUN_USER  リポジトリ: $REPO_DIR"

# ---------------------------------------------------------------------
step "2/9 OS パッケージ"
NEED=()
for pkg in python3-venv libgl1 v4l-utils; do
  dpkg -s "$pkg" >/dev/null 2>&1 || NEED+=("$pkg")
done
if (( ${#NEED[@]} )); then
  info "インストールします: ${NEED[*]}（sudo のパスワードを聞かれます）"
  sudo apt-get update
  sudo apt-get install -y "${NEED[@]}"
else
  info "必要なパッケージは揃っています"
fi
if ! id -nG "$RUN_USER" | grep -qw video; then
  info "ユーザー $RUN_USER を video グループに追加します（カメラを使うため）"
  sudo usermod -aG video "$RUN_USER"
fi

# ---------------------------------------------------------------------
step "3/9 Python パッケージ（.venv）"
# PyPI の aarch64 版 torch は NVIDIA GPU（Jetson など）向けの CUDA 版で、nvidia-* の巨大な
# パッケージ（数 GB）まで入ってしまう。Pi には GPU が無いので、PyTorch 公式の CPU 版を先に入れる。
TORCH_INDEX="https://download.pytorch.org/whl/cpu"
if [[ -x "$PY" ]] && "$PY" -c 'import torch, sys; sys.exit(0 if torch.version.cuda else 1)' >/dev/null 2>&1; then
  warn "CUDA 版の PyTorch が入っています（Pi では不要で数 GB を占有）。.venv を作り直します"
  rm -rf "$VENV"
fi
if [[ ! -x "$PY" ]] || ! "$PY" -c 'import sys' >/dev/null 2>&1; then
  info ".venv を作成します"
  rm -rf "$VENV"
  python3 -m venv "$VENV"
fi
if "$PY" -c 'import ultralytics, flask, requests, cv2, torch' >/dev/null 2>&1; then
  info "インストール済みです（不足分だけ確認します）"
  "$PY" -m pip install -q -r "$REPO_DIR/edge/requirements-pi.txt"
else
  info "インストールします。Pi 4 で 10〜20 分かかります"
  "$PY" -m pip install -q --upgrade pip
  "$PY" -m pip install torch torchvision --index-url "$TORCH_INDEX"
  "$PY" -m pip install -r "$REPO_DIR/edge/requirements-pi.txt"
fi
"$PY" -c 'import torch, sys; sys.exit(1 if torch.version.cuda else 0)' \
  || die "CUDA 版の PyTorch が入りました。.venv を削除して再実行してください"
"$PY" -c 'import ultralytics, torch, cv2; print(f"  ultralytics {ultralytics.__version__} / torch {torch.__version__} / opencv {cv2.__version__}")'

# ---------------------------------------------------------------------
step "4/9 カメラの検出"
if [[ -z "$CAMERA" ]]; then
  # USB カメラの映像入力（video-index0）を、抜き差ししても変わらない by-id のパスで選ぶ
  mapfile -t CAMS < <(ls /dev/v4l/by-id/*-video-index0 2>/dev/null || true)
  if (( ${#CAMS[@]} == 0 )); then
    v4l2-ctl --list-devices 2>/dev/null || true
    die "USB カメラが見つかりません。挿し直して（USB 3.0 の青いポート推奨）もう一度実行してください"
  elif (( ${#CAMS[@]} == 1 )); then
    CAMERA="${CAMS[0]}"
  else
    info "複数のカメラが見つかりました:"
    for i in "${!CAMS[@]}"; do info "  [$i] ${CAMS[$i]}"; done
    ask CAM_IDX "使うカメラの番号" 0
    CAMERA="${CAMS[$CAM_IDX]}"
  fi
fi
info "カメラ: $CAMERA -> $(readlink -f "$CAMERA" 2>/dev/null || echo "$CAMERA")"

# ---------------------------------------------------------------------
step "5/9 設定ファイル（$ENV_FILE）"
if [[ $WITH_SERVER -eq 1 && -z "$SERVER_URL" ]]; then
  SERVER_URL="http://127.0.0.1:3000/api/seats"   # サーバも同じ Pi で動かす
fi
DEF_URL="$(env_get SERVER_URL)"; DEF_URL="${DEF_URL:-http://192.168.0.13:3000/api/seats}"
DEF_STORE="$(env_get STORE_ID)"; DEF_STORE="${DEF_STORE:-1}"
[[ -n "$SERVER_URL" ]] || ask SERVER_URL "送信先 URL（Flask サーバを動かす PC の IP）" "$DEF_URL"
[[ -n "$STORE_ID" ]]   || ask STORE_ID "店舗 ID" "$DEF_STORE"
WIDTH="${WIDTH:-$(env_get WIDTH)}";       WIDTH="${WIDTH:-640}"
HEIGHT="${HEIGHT:-$(env_get HEIGHT)}";    HEIGHT="${HEIGHT:-480}"
INTERVAL="${INTERVAL:-$(env_get INTERVAL)}"; INTERVAL="${INTERVAL:-1.5}"
MODEL="$(env_get MODEL)"; MODEL="${MODEL:-$MODEL_PT}"
IMGSZ="${IMGSZ:-$(env_get IMGSZ)}"
if [[ $USE_NCNN -eq 1 ]]; then
  IMGSZ="${IMGSZ:-320}"
  MODEL="${MODEL_PT%.pt}_ncnn_model"
fi
cat > "$ENV_FILE" <<EOF
# setup_pi.sh が生成（$(date '+%Y-%m-%d %H:%M')）。項目の意味は camera2.env.example を参照
AKIDOKO_SERVER_URL=$SERVER_URL
AKIDOKO_STORE_ID=$STORE_ID
AKIDOKO_CAMERA=$CAMERA
AKIDOKO_WIDTH=$WIDTH
AKIDOKO_HEIGHT=$HEIGHT
AKIDOKO_INTERVAL=$INTERVAL
AKIDOKO_MODEL=$MODEL
AKIDOKO_IMGSZ=$IMGSZ
AKIDOKO_TIMING_EVERY=1
EOF
sed 's/^/  /' "$ENV_FILE"

# ---------------------------------------------------------------------
step "6/9 YOLO モデル"
cd "$APP_DIR"
if [[ ! -f "$MODEL_PT" ]]; then
  info "$MODEL_PT をダウンロードします"
  "$PY" -c "from ultralytics import YOLO; YOLO('$MODEL_PT')" >/dev/null
fi
info "$MODEL_PT: あり"
if [[ $USE_NCNN -eq 1 ]]; then
  if [[ ! -d "$MODEL" ]] || [[ "$(cat "$MODEL/.akidoko_imgsz" 2>/dev/null)" != "$IMGSZ" ]]; then
    info "NCNN 形式に書き出します（imgsz=$IMGSZ）"
    rm -rf "$MODEL"
    "$VENV/bin/yolo" export model="$MODEL_PT" format=ncnn imgsz="$IMGSZ"
    echo "$IMGSZ" > "$MODEL/.akidoko_imgsz"
  fi
  info "$MODEL: あり（imgsz=$IMGSZ）"
fi

# ---------------------------------------------------------------------
step "7/9 ROI（席の範囲）の設定"
ROI_FILE="$APP_DIR/roi_config/roi_store${STORE_ID}.json"
DO_ROI=1
if [[ $SKIP_ROI -eq 1 ]]; then
  DO_ROI=0
elif [[ -f "$ROI_FILE" && $REDO_ROI -eq 0 ]]; then
  ask REDO "既存の ROI 設定（$ROI_FILE）があります。設定し直しますか？ (y/N)" N
  [[ "$REDO" =~ ^[Yy] ]] || DO_ROI=0
fi
if [[ $DO_ROI -eq 1 ]]; then
  # カメラは 1 プロセスしか開けないので、動いているサービスを止める
  if systemctl is-active --quiet "$SERVICE_NAME" 2>/dev/null; then
    info "席カメラのサービスを一時停止します"
    sudo systemctl stop "$SERVICE_NAME"
  fi
  IPS="$(hostname -I 2>/dev/null | tr ' ' '\n' | grep -E '^[0-9]+\.' | head -3 | tr '\n' ' ')"
  info "PC のブラウザで次のどれかを開いてください:"
  for ip in $IPS; do info "  http://$ip:$PORT"; done
  info "席の範囲をドラッグで追加し、「保存して終了」を押すと次に進みます"
  ( set -a; source "$ENV_FILE"; set +a; "$PY" roi_setup.py --port "$PORT" )
fi
[[ -f "$ROI_FILE" ]] || die "ROI 設定ファイルがありません: $ROI_FILE（--skip-roi を外して設定してください）"
info "ROI 設定: $ROI_FILE"

# ---------------------------------------------------------------------
if [[ $SKIP_SERVICE -eq 1 ]]; then
  step "8/9 systemd 登録（スキップ）"
  info "手動で実行する場合: cd $APP_DIR && set -a && source $ENV_FILE && set +a && $PY main.py --headless"
  exit 0
fi
step "8/9 systemd サービス"
# テンプレートの @USER@ / @REPO@ を置き換えて配置する
install_unit() {
  local name="$1" tmp
  tmp="$(mktemp)"
  sed -e "s|@USER@|$RUN_USER|g" -e "s|@REPO@|$REPO_DIR|g" "$SCRIPT_DIR/$name.service" > "$tmp"
  sudo install -m 644 "$tmp" "/etc/systemd/system/$name.service"
  rm -f "$tmp"
}
UNITS=()
if [[ $WITH_SERVER -eq 1 ]]; then
  UNITS+=("$SERVER_SERVICE" "$WEB_SERVICE")
fi
UNITS+=("$SERVICE_NAME")
for u in "${UNITS[@]}"; do install_unit "$u"; done
sudo systemctl daemon-reload
for u in "${UNITS[@]}"; do
  sudo systemctl enable "$u" >/dev/null 2>&1
  sudo systemctl restart "$u"
  info "$u: 登録・起動しました（起動時に自動実行されます）"
done

# ---------------------------------------------------------------------
step "9/9 動作確認"
info "起動を待っています（モデルの読み込みに数十秒かかります）…"
SINCE="$(date '+%Y-%m-%d %H:%M:%S' -d '-5 sec')"
for _ in $(seq 1 60); do
  sleep 3
  if journalctl -u "$SERVICE_NAME" --since "$SINCE" --no-pager -q 2>/dev/null | grep -q '\[計測\]'; then
    break
  fi
  systemctl is-active --quiet "$SERVICE_NAME" || break
done
journalctl -u "$SERVICE_NAME" --since "$SINCE" --no-pager -q 2>/dev/null \
  | grep -E '\[(設定|カメラ|ROI|計測|送信)\]|Error|エラー' | tail -12 | sed 's/^/  /' || true
if systemctl is-active --quiet "$SERVICE_NAME"; then
  echo
  info "セットアップ完了。ログの確認: journalctl -u $SERVICE_NAME -f"
  if [[ "$MODEL" != *_ncnn_model ]]; then
    info "[計測] の判定時間が判定間隔（${INTERVAL}秒）より長い場合は、--ncnn を付けて再実行してください"
  fi
  if journalctl -u "$SERVICE_NAME" --since "$SINCE" --no-pager -q 2>/dev/null | grep -q '\[送信\] 失敗'; then
    warn "サーバ（$SERVER_URL）に送信できていません。サーバが起動しているか、PC のファイアウォールを確認してください"
  fi
  if [[ $WITH_SERVER -eq 1 ]]; then
    for u in "$SERVER_SERVICE" "$WEB_SERVICE"; do
      systemctl is-active --quiet "$u" || warn "$u が起動していません（journalctl -u $u -n 50）"
    done
    info "空き状況の画面（PC のブラウザで開く）:"
    for ip in $(hostname -I 2>/dev/null | tr ' ' '\n' | grep -E '^[0-9]+\.' | head -3); do
      info "  http://$ip:8000"
    done
  fi
else
  die "サービスが起動していません。journalctl -u $SERVICE_NAME -n 50 で原因を確認してください"
fi
