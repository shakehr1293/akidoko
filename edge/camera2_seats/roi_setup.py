# =====================================================================
# 席の ROI（範囲）をブラウザで設定するツール
#
# 【使い方】（Pi に画面が無くてよい）
#   python roi_setup.py                 # 既定: 0.0.0.0:8080 で待ち受け
#   → PC のブラウザで http://<PiのIP>:8080 を開き、カメラの静止画の上で
#     席の範囲をドラッグして追加 → 「保存」
#   → 「保存して終了」でこのツールは終了する（セットアップスクリプトはその後に進む）
#
# ・保存先は main.py と同じ roi_config/roi_store<STORE_ID>.json。
#   ROI を作ったときの解像度（width/height）も記録し、main.py はその解像度でカメラを開く。
# ・設定は main.py と同じ環境変数 AKIDOKO_*（camera2.env）/ 引数で指定できる。
# ・カメラは 1 つのプロセスしか開けないため、席カメラのサービスが動いている場合は
#   先に止める（sudo systemctl stop akidoko-camera2）。
# ・プライバシー: 静止画は設定中にこのページを開いたブラウザにだけ表示し、
#   保存も送信もしない。保存するのは ROI の座標だけ。
# =====================================================================

import argparse
import os
import threading
import time

import cv2
from flask import Flask, Response, jsonify, request, send_from_directory
from werkzeug.serving import make_server

import main as seat   # ROI 設定ファイルの読み書きとカメラ接続を main.py と共有する

HERE = os.path.dirname(os.path.abspath(__file__))
WARMUP_FRAMES = 10        # カメラを開いた直後は露出が安定しないので読み捨てるフレーム数
MIN_ROI_SIZE = 10         # これより小さい矩形は誤操作とみなして保存しない


class Camera:
    """静止画を撮るためにカメラを開いたままにしておく（撮り直しを速くするため）。"""

    def __init__(self, source):
        self.source = source
        self.cap = None
        self.lock = threading.Lock()

    def snapshot(self):
        """最新のフレームを 1 枚返す。開けなければ RuntimeError。"""
        with self.lock:
            if self.cap is None:
                self.cap = seat.open_camera(self.source)
                if self.cap is None:
                    raise RuntimeError(
                        f"カメラ {self.source} を開けません。席カメラのサービスが動いていれば止めてください"
                        "（sudo systemctl stop akidoko-camera2）")
                for _ in range(WARMUP_FRAMES):
                    self.cap.read()
            # バッファに溜まった古いフレームを捨ててから読む
            for _ in range(3):
                self.cap.grab()
            ok, frame = self.cap.read()
            if not ok or frame is None:
                self.cap.release()
                self.cap = None
                raise RuntimeError("カメラからフレームを取得できませんでした")
            return frame

    def release(self):
        with self.lock:
            if self.cap is not None:
                self.cap.release()
                self.cap = None


def parse_args():
    p = argparse.ArgumentParser(description="席の ROI をブラウザで設定する")
    p.add_argument("--camera", default=seat._env("CAMERA", seat.CAMERA_SOURCE),
                   help="カメラのデバイス番号またはパス [AKIDOKO_CAMERA]")
    p.add_argument("--store-id", type=int, default=seat._env("STORE_ID", seat.STORE_ID, int),
                   help="店舗 ID [AKIDOKO_STORE_ID]")
    p.add_argument("--width", type=int, default=seat._env("WIDTH", None, int),
                   help="カメラ入力の幅 [AKIDOKO_WIDTH]")
    p.add_argument("--height", type=int, default=seat._env("HEIGHT", None, int),
                   help="カメラ入力の高さ [AKIDOKO_HEIGHT]")
    p.add_argument("--host", default="0.0.0.0", help="待ち受けアドレス（既定: LAN 内の全インタフェース）")
    p.add_argument("--port", type=int, default=8080, help="待ち受けポート")
    return p.parse_args()


def create_app(camera, store_id, on_finish):
    app = Flask(__name__)
    app.json.ensure_ascii = False
    state = {"size": None}   # 直近の静止画の解像度 (width, height)。保存時に記録する

    @app.get("/")
    def index():
        return send_from_directory(os.path.join(HERE, "templates"), "roi_setup.html")

    @app.get("/api/config")
    def get_config():
        rois = seat.load_rois(store_id) or []
        return jsonify({
            "store_id": store_id,
            "rois": [list(r) for r in rois],
            "saved_size": seat.load_roi_resolution(store_id),
            "path": seat.roi_config_path(store_id),
        })

    @app.get("/snapshot.jpg")
    def snapshot():
        try:
            frame = camera.snapshot()
        except RuntimeError as e:
            return jsonify({"error": str(e)}), 503
        h, w = frame.shape[:2]
        state["size"] = (w, h)
        ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if not ok:
            return jsonify({"error": "画像の変換に失敗しました"}), 500
        return Response(buf.tobytes(), mimetype="image/jpeg",
                        headers={"Cache-Control": "no-store"})

    @app.post("/api/save")
    def save():
        data = request.get_json(silent=True) or {}
        if state["size"] is None:
            return jsonify({"error": "先にカメラの画像を表示してください"}), 400
        fw, fh = state["size"]
        rois = []
        try:
            for r in data.get("rois", []):
                x, y, w, h = (int(round(float(v))) for v in r)
                # 画像の外にはみ出した部分は切り詰める
                x, y = max(0, x), max(0, y)
                w, h = min(w, fw - x), min(h, fh - y)
                if w >= MIN_ROI_SIZE and h >= MIN_ROI_SIZE:
                    rois.append((x, y, w, h))
        except (TypeError, ValueError):
            return jsonify({"error": "ROI の形式が不正です"}), 400
        if not rois:
            return jsonify({"error": "席の範囲が 1 つもありません"}), 400
        if not seat.save_rois(store_id, rois, (fw, fh)):
            return jsonify({"error": "設定ファイルの保存に失敗しました"}), 500
        return jsonify({"saved": len(rois), "width": fw, "height": fh,
                        "path": seat.roi_config_path(store_id)})

    @app.post("/api/finish")
    def finish():
        # レスポンスを返してからサーバを止める
        threading.Thread(target=on_finish, daemon=True).start()
        return jsonify({"message": "終了します"})

    return app


def main():
    args = parse_args()
    # 解像度は 引数/環境変数 > 既存の ROI 設定ファイル > カメラの既定 の順に決める
    width, height = args.width, args.height
    if not (width and height):
        size = seat.load_roi_resolution(args.store_id)
        if size:
            width, height = size
    seat.FRAME_WIDTH, seat.FRAME_HEIGHT = width, height

    camera = Camera(seat._source(args.camera))
    server = None

    def finish():
        time.sleep(0.5)
        server.shutdown()

    app = create_app(camera, args.store_id, finish)
    server = make_server(args.host, args.port, app, threaded=True)
    print(f"[ROI設定] 店舗ID={args.store_id} カメラ={args.camera} 保存先={seat.roi_config_path(args.store_id)}")
    print(f"[ROI設定] PC のブラウザで http://<このPiのIP>:{args.port} を開いてください（Ctrl+C で中止）")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("[ROI設定] 中止しました")
    finally:
        camera.release()
    print("[ROI設定] 終了しました")


if __name__ == "__main__":
    main()
