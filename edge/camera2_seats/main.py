# =====================================================================
# カメラ2（店内側）処理 ― ROIによる席単位判定【拡張予定】
#
# 【動作】
# ・起動時に最初の1フレームで席のROI（矩形領域）を複数選択する。
#   選択した順に seat_id = 0, 1, 2, … を割り当てる。
# ・各フレームで ROI ごとに YOLO の person 検出を行い、
#   人物が写っていれば「使用中」、いなければ「空席」と判定する。
# ・店員の通過などによる一瞬の誤判定を抑えるため、直近数フレームの
#   判定結果を多数決で確定する（設計 3.3）。
# ・確定した全席の状況を、状態変化時＋一定間隔ごとにサーバへ POST する。
#
# 【設置】店内を見下ろす固定カメラ用。ROI は席の位置に合わせて選択する。
#   ROI 切り出しの最小デモは edge/sample/sample_roi.py を参照。
#
# 【Raspberry Pi などでの実行】
#   python main.py --headless --camera 0 --interval 1.5
#   ・--headless : 画面表示なし（cv2.imshow / waitKey を使わない）。
#                  ROI 設定ファイルが必要（ROI 選択は画面のある PC で先に行う）。
#   ・--interval : 判定の間隔（秒）。0 なら従来どおり毎フレーム判定。
#   ・1 回の判定にかかった時間を [計測] としてログに出す。
#   引数を付けなければ PC での従来の動作と同じ。設定値は環境変数でも指定できる
#   （AKIDOKO_* 。systemd から使う想定。詳細は parse_args() を参照）。
# =====================================================================

import cv2
import argparse
import threading
import requests
import json
import time
import os
from collections import deque, Counter

# ===== 設定 =====
# 下記は既定値。コマンドライン引数 / 環境変数で上書きできる（parse_args() 参照）。
MODEL_PATH    = 'yolo26n.pt'    # YOLO モデル（初回実行時に自動ダウンロード）。NCNN 形式ならディレクトリを指定
CAMERA_SOURCE = 6              # USB カメラのデバイス番号（/dev/video0 のようなパスも可）
CONF          = 0.5           # person 検出の信頼度しきい値
IMGSZ         = None          # 推論サイズ。None なら ultralytics の既定（640）。Pi では 320〜416 を試す
FRAME_WIDTH   = None          # カメラの入力解像度。None ならカメラの既定のまま
FRAME_HEIGHT  = None
HEADLESS      = False         # True なら画面表示なし
DETECT_INTERVAL = 0.0         # 判定の間隔（秒）。0 なら毎フレーム判定
TIMING_LOG_EVERY = 1          # 何回の判定ごとに処理時間をログ出力するか（0 で出さない）

# 多数決による安定化（設計 3.3）
VOTE_WINDOW   = 5             # 直近何フレーム分の判定を多数決に使うか

# サーバ送信設定（別担当のサーバ /api/seats 実装後に URL を設定）
SERVER_URL    = "http://10.77.99.141:3000/api/seats"
STORE_ID      = 1
POST_INTERVAL = 60           # 変化が無くても最低この秒数ごとに送る（鮮度維持。設計上は席状況15分で stale）
STABLE_DELAY  = 5            # 状態がこの秒数だけ変化しなかったら「確定」と見なして送信する（デバウンス）

# カメラ切断時の再接続設定
RECONNECT_WAIT    = 3         # 再接続を試みるまでの待機秒数
MAX_READ_FAILURES = 30        # 連続で読み取り失敗したら「切断」と見なすフレーム数

# ROI 設定ファイル（store_id ごとに保存し、次回以降は再選択せず読み込む）
CONFIG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "roi_config")


# ===== 設定の上書き（引数 > 環境変数 > 既定値）=====
def _env(name, default, cast=str):
    """環境変数 AKIDOKO_<name> があればその値を、無ければ default を返す。"""
    value = os.environ.get(f"AKIDOKO_{name}")
    if value is None or value == "":
        return default
    return cast(value)


def _source(value):
    """カメラ指定を解釈する。数字ならデバイス番号、それ以外はパスとして扱う。"""
    value = str(value)
    return int(value) if value.isdigit() else value


def _bool(value):
    return str(value).lower() in ("1", "true", "yes", "on")


def parse_args():
    """コマンドライン引数と環境変数で設定値（モジュール変数）を上書きする。"""
    global MODEL_PATH, CAMERA_SOURCE, CONF, IMGSZ, FRAME_WIDTH, FRAME_HEIGHT
    global HEADLESS, DETECT_INTERVAL, TIMING_LOG_EVERY, SERVER_URL, STORE_ID

    p = argparse.ArgumentParser(description="カメラ2（席の空き判定）")
    p.add_argument("--model", default=_env("MODEL", MODEL_PATH),
                   help="YOLO モデル（.pt または NCNN 書き出しディレクトリ）[AKIDOKO_MODEL]")
    p.add_argument("--camera", default=_env("CAMERA", CAMERA_SOURCE),
                   help="カメラのデバイス番号またはパス [AKIDOKO_CAMERA]")
    p.add_argument("--conf", type=float, default=_env("CONF", CONF, float),
                   help="person 検出の信頼度しきい値 [AKIDOKO_CONF]")
    p.add_argument("--imgsz", type=int, default=_env("IMGSZ", IMGSZ, int),
                   help="推論サイズ（例: 320, 416）[AKIDOKO_IMGSZ]")
    p.add_argument("--width", type=int, default=_env("WIDTH", FRAME_WIDTH, int),
                   help="カメラ入力の幅（例: 640）[AKIDOKO_WIDTH]")
    p.add_argument("--height", type=int, default=_env("HEIGHT", FRAME_HEIGHT, int),
                   help="カメラ入力の高さ（例: 480）[AKIDOKO_HEIGHT]")
    p.add_argument("--headless", action="store_true", default=_env("HEADLESS", HEADLESS, _bool),
                   help="画面表示なしで動かす [AKIDOKO_HEADLESS=1]")
    p.add_argument("--interval", type=float, default=_env("INTERVAL", DETECT_INTERVAL, float),
                   help="判定の間隔（秒）。0 で毎フレーム [AKIDOKO_INTERVAL]")
    p.add_argument("--timing-every", type=int, default=_env("TIMING_EVERY", TIMING_LOG_EVERY, int),
                   help="何回の判定ごとに処理時間をログ出力するか。0 で出さない [AKIDOKO_TIMING_EVERY]")
    p.add_argument("--server-url", default=_env("SERVER_URL", SERVER_URL),
                   help="送信先 URL [AKIDOKO_SERVER_URL]")
    p.add_argument("--store-id", type=int, default=_env("STORE_ID", STORE_ID, int),
                   help="店舗 ID [AKIDOKO_STORE_ID]")
    a = p.parse_args()

    MODEL_PATH = a.model
    CAMERA_SOURCE = _source(a.camera)
    CONF = a.conf
    IMGSZ = a.imgsz
    FRAME_WIDTH, FRAME_HEIGHT = a.width, a.height
    HEADLESS = a.headless
    DETECT_INTERVAL = max(0.0, a.interval)
    TIMING_LOG_EVERY = max(0, a.timing_every)
    SERVER_URL = a.server_url
    STORE_ID = a.store_id


# ===== サーバ送信 =====
def send_seats(seats):
    """全席の使用状況をサーバへ POST する。映像処理を止めないよう別スレッドで呼ぶ。
    サーバの /api/seats 実装後に SERVER_URL を設定する
    （仕様: docs/概要設計書.md 4 章、payload は {store_id, seats:[{seat_id, occupied}, ...]}）。"""
    payload = {"store_id": STORE_ID, "seats": seats}
    # 送信する JSON を複数行の整形形式で表示（ensure_ascii=False で日本語もそのまま）
    print("[送信] payload:")
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    try:
        res = requests.post(SERVER_URL, json=payload, timeout=5)
        if res.status_code == 200:
            occupied = sum(1 for s in seats if s["occupied"])
            print(f"[送信] {len(seats)}席中 使用中={occupied} → OK")
        else:
            print(f"[送信] サーバーエラー: {res.status_code}")
    except Exception as e:
        print(f"[送信] 失敗（ネットワークエラー）: {e}")


# ===== カメラ接続 =====
def open_camera(source):
    """カメラを開いて VideoCapture を返す。開けなければ解放して None を返す。
    /dev/ で始まるパス（/dev/video0 や /dev/v4l/by-id/...）は V4L2 で開く。"""
    if isinstance(source, str) and source.startswith("/dev/"):
        cap = cv2.VideoCapture(source, cv2.CAP_V4L2)
    else:
        cap = cv2.VideoCapture(source)
    if cap.isOpened():
        if FRAME_WIDTH and FRAME_HEIGHT:
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, FRAME_WIDTH)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, FRAME_HEIGHT)
        # 判定の合間に古いフレームが溜まらないよう、バッファを最小にする（未対応のカメラでは無視される）
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        print(f"[カメラ] 入力解像度: {w}x{h}")
        return cap
    cap.release()
    return None


def connect_camera(source):
    """カメラが開けるまで RECONNECT_WAIT 秒間隔で無限にリトライする。"""
    while True:
        cap = open_camera(source)
        if cap is not None:
            print("[カメラ] 接続しました")
            return cap
        print(f"[カメラ] 接続待ち… {RECONNECT_WAIT}秒後に再試行します")
        time.sleep(RECONNECT_WAIT)


# ===== ROI 設定ファイルの読み書き =====
def roi_config_path(store_id):
    """store_id に対応する ROI 設定ファイルのパスを返す。"""
    return os.path.join(CONFIG_DIR, f"roi_store{store_id}.json")


def load_rois(store_id):
    """保存済みの ROI を読み込む。無ければ None を返す。
    返り値は [(x, y, w, h), ...] のリスト（全て int）。"""
    path = roi_config_path(store_id)
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        rois = [tuple(int(v) for v in roi) for roi in data["rois"]]
        if len(rois) == 0:
            return None
        print(f"[ROI] 設定ファイルを読み込みました（{len(rois)}席）: {path}")
        return rois
    except Exception as e:
        print(f"[ROI] 設定ファイルの読み込みに失敗しました（選択し直します）: {e}")
        return None


def load_roi_resolution(store_id):
    """ROI 設定ファイルに記録された解像度 (width, height) を返す。無ければ None。
    （ROI はピクセル座標なので、作成時と同じ解像度でカメラを開く必要がある）"""
    path = roi_config_path(store_id)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("width") and data.get("height"):
            return int(data["width"]), int(data["height"])
    except Exception:
        pass
    return None


def save_rois(store_id, rois, size=None):
    """選択した ROI を store_id ごとの設定ファイルに保存する。
    size=(width, height) を渡すと、ROI を作ったときの解像度も記録する。
    成功したら True を返す。"""
    path = roi_config_path(store_id)
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        data = {"store_id": store_id,
                "rois": [[int(x), int(y), int(w), int(h)] for (x, y, w, h) in rois]}
        if size:
            data["width"], data["height"] = int(size[0]), int(size[1])
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        print(f"[ROI] 設定ファイルを保存しました（{len(rois)}席）: {path}")
        return True
    except Exception as e:
        print(f"[ROI] 設定ファイルの保存に失敗しました: {e}")
        return False


def select_rois(cap):
    """最初のフレームで席の ROI を複数選択して返す。
    ドラッグで範囲確定→Enter/Space、全部終わったら Esc。"""
    ret, frame = cap.read()
    if not ret:
        raise RuntimeError("フレーム取得に失敗しました")
    rois = cv2.selectROIs("select ROIs", frame)
    cv2.destroyWindow("select ROIs")
    if len(rois) == 0:
        raise RuntimeError("ROI が1つも選択されませんでした")
    return rois   # shape (N, 4) の numpy 配列 (x, y, w, h)


def get_rois(cap, store_id):
    """ROI を用意する。設定ファイルがあれば読み込み、無ければ選択して保存する。
    これにより範囲設定は store_id ごとに初回のみで済む。"""
    rois = load_rois(store_id)
    if rois is not None:
        return rois
    if HEADLESS:
        # 画面が無いと選択できない。ブラウザで設定する roi_setup.py を使う
        raise RuntimeError(f"ヘッドレス実行には ROI 設定ファイルが必要です: {roi_config_path(store_id)}\n"
                           "  python roi_setup.py を起動し、PC のブラウザで http://<このPiのIP>:8080 を開いて設定してください")
    rois = select_rois(cap)
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    save_rois(store_id, rois, (w, h))
    return rois


def check_rois_fit(rois, frame):
    """ROI がフレームからはみ出していないか確認する（解像度を変えたときの取り違え防止）。"""
    fh, fw = frame.shape[:2]
    for i, (x, y, w, h) in enumerate(rois):
        if x + w > fw or y + h > fh:
            print(f"[ROI] 警告: 席{i} の ROI ({x},{y},{w},{h}) がフレーム {fw}x{fh} からはみ出しています。"
                  "ROI を作ったときと同じ解像度で実行してください")


def main():
    global FRAME_WIDTH, FRAME_HEIGHT
    parse_args()
    # 解像度の指定が無ければ、ROI 設定ファイルに記録された解像度でカメラを開く
    if not (FRAME_WIDTH and FRAME_HEIGHT):
        size = load_roi_resolution(STORE_ID)
        if size:
            FRAME_WIDTH, FRAME_HEIGHT = size
            print(f"[ROI] 設定ファイルの解像度 {FRAME_WIDTH}x{FRAME_HEIGHT} でカメラを開きます")

    # ultralytics（torch）は読み込みが重いので、ここで import する。
    # roi_setup.py がこのファイルの関数を使うときに torch を読み込まないようにするため
    from ultralytics import YOLO
    model = YOLO(MODEL_PATH, task="detect")
    cap = connect_camera(CAMERA_SOURCE)
    rois = get_rois(cap, STORE_ID)
    print(f"[設定] モデル={MODEL_PATH} imgsz={IMGSZ or '既定'} 判定間隔={DETECT_INTERVAL}秒 "
          f"ヘッドレス={HEADLESS} 送信先={SERVER_URL}")

    # 席ごとに直近 VOTE_WINDOW フレーム分の生の検出人数を保持する
    history = [deque(maxlen=VOTE_WINDOW) for _ in rois]
    last_sent = None          # 直近でサーバへ送った確定状況。変化検出用
    last_sent_time = 0.0      # 直近で送信した時刻（鮮度維持のための定期送信用）
    prev_confirmed = None     # 前フレームの確定状況（変化検知＝デバウンス用）
    last_change_time = 0.0    # 状態が最後に変化した時刻（この時刻から STABLE_DELAY 秒静止で送信）

    read_failures = 0         # 連続読み取り失敗数（切断検知用）
    running = True            # q キーで終了するためのフラグ
    last_detect_time = 0.0    # 直近で判定した時刻（判定間隔の制御用）
    detect_count = 0          # 判定回数（処理時間ログの間引き用）
    rois_checked = False      # ROI のはみ出し確認を済ませたか

    try:
        while running:
            # --- 判定間隔の制御 ---
            # 判定しない間も grab() でカメラのバッファを読み捨て、判定時に最新のフレームを使う
            if DETECT_INTERVAL > 0 and (time.time() - last_detect_time) < DETECT_INTERVAL:
                if not cap.grab():
                    time.sleep(0.05)
                continue

            # --- フレーム取得（失敗が続いたら切断と見なして再接続）---
            ret, frame = (False, None)
            try:
                ret, frame = cap.read()
            except Exception as e:
                print(f"[カメラ] 読み取り例外: {e}")

            if not ret or frame is None:
                read_failures += 1
                if read_failures >= MAX_READ_FAILURES:
                    print("[カメラ] 切断を検知しました。再接続します")
                    cap.release()
                    cap = connect_camera(CAMERA_SOURCE)
                    read_failures = 0
                else:
                    time.sleep(0.1)
                continue
            read_failures = 0
            last_detect_time = time.time()

            if not rois_checked:
                check_rois_fit(rois, frame)
                rois_checked = True

            # --- フレーム処理（1フレームの例外で全体を止めない）---
            try:
                t_start = time.perf_counter()
                infer_times = []
                confirmed = []   # 席ごとの確定状況 (occupied, count) のリスト
                for i, (x, y, w, h) in enumerate(rois):
                    roi = frame[y:y + h, x:x + w]
                    t_infer = time.perf_counter()
                    if IMGSZ:
                        results = model(roi, classes=[0], conf=CONF, imgsz=IMGSZ, verbose=False)
                    else:
                        results = model(roi, classes=[0], conf=CONF, verbose=False)
                    infer_times.append((time.perf_counter() - t_infer) * 1000)
                    count_now = len(results[0].boxes)   # このフレームで ROI 内に映った人数

                    # 直近フレームの最頻値で人数を確定し、瞬間的な誤検出を抑える
                    history[i].append(count_now)
                    count = Counter(history[i]).most_common(1)[0][0]
                    occupied = count > 0
                    confirmed.append((occupied, count))

                    if not HEADLESS:
                        color = (0, 0, 255) if occupied else (0, 255, 0)
                        cv2.rectangle(frame, (x, y), (x + w, y + h), color, 2)
                        label = f"{i}:{'USED' if occupied else 'EMPTY'}({count})"
                        cv2.putText(frame, label,
                                    (x, y - 10), cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2)

                detect_count += 1
                if TIMING_LOG_EVERY and detect_count % TIMING_LOG_EVERY == 0:
                    total_ms = (time.perf_counter() - t_start) * 1000
                    per_roi = " ".join(f"{t:.0f}" for t in infer_times)
                    state = "".join("■" if occ else "□" for (occ, _) in confirmed)
                    print(f"[計測] 1回の判定 {total_ms:.0f}ms（ROIごとの推論 ms: {per_roi}）状態={state}",
                          flush=True)

                # 使用中/空席（occupied）が変化したらタイマーをリセットし、STABLE_DELAY 秒
                # 静止したら送信する。人数(seat_count)の増減ではタイマーをリセットしない。
                # これにより人の出入りの途中では送らず、落ち着いた状態だけを送る（デバウンス）。
                occ_state = [occ for (occ, _) in confirmed]
                now = time.time()
                if occ_state != prev_confirmed:
                    last_change_time = now
                    prev_confirmed = occ_state

                stable_enough = (now - last_change_time) >= STABLE_DELAY
                changed_since_sent = occ_state != last_sent
                interval_elapsed = (now - last_sent_time) >= POST_INTERVAL
                if stable_enough and (changed_since_sent or interval_elapsed):
                    seats = [{"seat_id": i, "occupied": bool(occ), "seat_count": int(cnt)}
                             for i, (occ, cnt) in enumerate(confirmed)]
                    threading.Thread(target=send_seats, args=(seats,), daemon=True).start()
                    last_sent = occ_state
                    last_sent_time = now

                if not HEADLESS:
                    cv2.imshow("Camera2 - Seat Occupancy", frame)
            except Exception as e:
                print(f"[処理] フレーム処理中の例外（このフレームはスキップ）: {e}")

            if not HEADLESS and cv2.waitKey(1) == ord('q'):
                running = False
    except KeyboardInterrupt:
        print("[終了] 停止要求を受け取りました")
    finally:
        cap.release()
        if not HEADLESS:
            cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
