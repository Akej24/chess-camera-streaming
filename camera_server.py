#!/usr/bin/env python3
"""
Serwer podgladu kamer z detekcja obiektow na ukladzie Hailo.

- Kamery CSI (Camera Module 3) wykrywane automatycznie (Pi 5 = max 2).
- Opcjonalnie kamery USB: --usb 0,1
- Obraz z ramkami wykryc dostepny w przegladarce: http://ADRES_PI:8000
- Pojedynczy strumien MJPEG: http://ADRES_PI:8000/video/0
"""
import argparse
import glob
import logging
import os
import threading
import time

import cv2
from flask import Flask, Response, abort, jsonify

from picamera2 import Picamera2

try:
    from picamera2.devices import Hailo
except Exception:  # brak bibliotek Hailo -> tryb bez AI
    Hailo = None

DEFAULT_HEF = "/home/user/chess-hailo/chess.hef"

COCO = [
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck",
    "boat", "traffic light", "fire hydrant", "stop sign", "parking meter", "bench",
    "bird", "cat", "dog", "horse", "sheep", "cow", "elephant", "bear", "zebra",
    "giraffe", "backpack", "umbrella", "handbag", "tie", "suitcase", "frisbee",
    "skis", "snowboard", "sports ball", "kite", "baseball bat", "baseball glove",
    "skateboard", "surfboard", "tennis racket", "bottle", "wine glass", "cup",
    "fork", "knife", "spoon", "bowl", "banana", "apple", "sandwich", "orange",
    "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair", "couch",
    "potted plant", "bed", "dining table", "toilet", "tv", "laptop", "mouse",
    "remote", "keyboard", "cell phone", "microwave", "oven", "toaster", "sink",
    "refrigerator", "book", "clock", "vase", "scissors", "teddy bear",
    "hair drier", "toothbrush",
]

CHESS = [
    "bishop", "black-bishop", "black-king", "black-knight", "black-pawn",
    "black-queen", "black-rook", "white-bishop", "white-king", "white-knight",
    "white-pawn", "white-queen", "white-rook",
]

LABELS = COCO


def pick_labels(hef_path, labels_path):
    """Etykiety: --labels > CHESS (gdy HEF ma 'chess' w nazwie) > COCO."""
    if labels_path:
        return load_labels(labels_path)
    if "chess" in os.path.basename(hef_path).lower():
        return CHESS
    return COCO


def load_labels(path):
    """Wczytuje nazwy klas z pliku (jedna na linię); domyślnie COCO."""
    if not path:
        return COCO
    if not os.path.exists(path):
        raise SystemExit(f"Nie znaleziono pliku z etykietami: {path}")
    with open(path, encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip()]


log = logging.getLogger("camera_server")


# --------------------------------------------------------------------------
# Zrodla obrazu
# --------------------------------------------------------------------------
class CsiSource:
    """Kamera CSI (Picamera2): strumien main do podgladu + lores do modelu."""

    def __init__(self, index, size, fps, model_size):
        self.name = f"CSI {index}"
        self.model_size = model_size
        self.cam = Picamera2(index)
        kwargs = {
            "main": {"size": size, "format": "RGB888"},
            "controls": {"FrameRate": fps},
        }
        if model_size:
            kwargs["lores"] = {"size": model_size, "format": "RGB888"}
        self.cam.configure(self.cam.create_video_configuration(**kwargs))
        self.cam.start()
        try:
            self.cam.set_controls({"AfMode": 2})  # ciagly autofocus (Module 3)
        except Exception:
            pass

    def read(self):
        if self.model_size:
            (main, lores), _ = self.cam.capture_arrays(["main", "lores"])
            return main, lores
        return self.cam.capture_array("main"), None

    def close(self):
        try:
            self.cam.stop()
            self.cam.close()
        except Exception:
            pass


class UsbSource:
    """Kamera USB (UVC) przez OpenCV."""

    def __init__(self, device, n, size, fps, model_size):
        self.name = f"USB {n}"
        self.model_size = model_size
        self.cap = cv2.VideoCapture(device, cv2.CAP_V4L2)
        self.cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, size[0])
        self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, size[1])
        self.cap.set(cv2.CAP_PROP_FPS, fps)
        self.cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        if not self.cap.isOpened():
            raise RuntimeError(f"Nie mozna otworzyc kamery USB {device}")

    def read(self):
        ok, frame = self.cap.read()
        if not ok:
            time.sleep(0.5)
            return None, None
        lores = cv2.resize(frame, self.model_size) if self.model_size else None
        return frame, lores

    def close(self):
        self.cap.release()


# --------------------------------------------------------------------------
# Strumien: ostatnia klatka JPEG + statystyki
# --------------------------------------------------------------------------
class Stream:
    def __init__(self, source):
        self.source = source
        self.name = source.name
        self.jpeg = None
        self.counter = 0
        self.cond = threading.Condition()
        self.fps = 0.0
        self.infer_ms = 0.0
        self.detections = 0

    def publish(self, jpeg):
        with self.cond:
            self.jpeg = jpeg
            self.counter += 1
            self.cond.notify_all()

    def wait_next(self, last_counter, timeout=5.0):
        with self.cond:
            self.cond.wait_for(lambda: self.counter != last_counter, timeout)
            return self.jpeg, self.counter


def extract_detections(output, threshold):
    """Wyjscie YOLO z NMS: lista (per klasa) tablic [y0, x0, y1, x1, score]."""
    dets = []
    if not isinstance(output, (list, tuple)):
        return dets
    for class_id, items in enumerate(output):
        for d in items:
            score = float(d[4])
            if score >= threshold:
                y0, x0, y1, x1 = (float(v) for v in d[:4])
                dets.append((class_id, score, x0, y0, x1, y1))
    return dets


def draw_detections(frame, dets):
    h, w = frame.shape[:2]
    for class_id, score, x0, y0, x1, y1 in dets:
        p0 = (int(x0 * w), int(y0 * h))
        p1 = (int(x1 * w), int(y1 * h))
        name = LABELS[class_id] if class_id < len(LABELS) else str(class_id)
        cv2.rectangle(frame, p0, p1, (0, 255, 0), 2)
        cv2.putText(frame, f"{name} {score:.2f}", (p0[0], max(15, p0[1] - 6)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 0), 2, cv2.LINE_AA)
    return frame


def describe_output(output):
    """Krotki opis surowego wyjscia Hailo (do logow --debug)."""
    if isinstance(output, (list, tuple)):
        nonempty = [(i, tuple(getattr(o, "shape", ()))) for i, o in enumerate(output)
                    if len(o)]
        return (f"{type(output).__name__} len={len(output)}, "
                f"non-empty class slots (id, shape): {nonempty[:10]}")
    return f"{type(output).__name__} {getattr(output, 'shape', '')}"


def worker(stream, hailo, hailo_lock, args, stop_event):
    last_log = 0.0
    logged_structure = False
    prev = time.time()
    enc = [cv2.IMWRITE_JPEG_QUALITY, args.quality]
    while not stop_event.is_set():
        try:
            main, lores = stream.source.read()
            if main is None:
                continue
            main = main.copy()  # bufor kamery moze byc nadpisany

            if hailo is not None and lores is not None:
                t0 = time.time()
                with hailo_lock:  # jeden uklad Hailo wspoldzielony przez kamery
                    output = hailo.run(lores)
                stream.infer_ms = (time.time() - t0) * 1000
                dets = extract_detections(output, args.threshold)
                stream.detections = len(dets)
                draw_detections(main, dets)

                if args.debug:
                    if not logged_structure:
                        log.info("[%s] raw output: %s", stream.name,
                                 describe_output(output))
                        logged_structure = True
                    t = time.time()
                    if t - last_log >= args.log_interval:
                        last_log = t
                        found = ", ".join(
                            f"{c}={LABELS[c] if c < len(LABELS) else '?'}:{s:.2f}"
                            for c, s, *_ in dets) or "none"
                        log.info("[%s] infer %.1f ms | %d det | %s",
                                 stream.name, stream.infer_ms, len(dets), found)

            now = time.time()
            stream.fps = 0.9 * stream.fps + 0.1 * (1.0 / max(now - prev, 1e-6))
            prev = now
            cv2.putText(main, f"{stream.name}  {stream.fps:.1f} FPS", (10, 25),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2, cv2.LINE_AA)

            ok, jpg = cv2.imencode(".jpg", main, enc)
            if ok:
                stream.publish(jpg.tobytes())
        except Exception:
            log.exception("Blad w watku kamery %s", stream.name)
            time.sleep(1)


# --------------------------------------------------------------------------
# Serwer HTTP
# --------------------------------------------------------------------------
PAGE = """<!doctype html>
<html lang="pl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Kamery Raspberry Pi</title>
<style>
 body{margin:0;background:#111;color:#eee;font-family:system-ui,sans-serif}
 h1{font-size:18px;padding:12px 16px;margin:0;background:#1b1b1b}
 .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(420px,1fr));gap:8px;padding:8px}
 .cell{background:#000;position:relative}
 img{width:100%;display:block}
 .tag{position:absolute;left:8px;bottom:8px;background:#000a;padding:2px 8px;border-radius:4px;font-size:13px}
</style></head><body>
<h1>Kamery Raspberry Pi + Hailo</h1>
<div class="grid">__CELLS__</div>
</body></html>"""


def create_app(streams):
    app = Flask(__name__)

    @app.route("/")
    def index():
        cells = "".join(
            f'<div class="cell"><img src="/video/{i}" alt="{s.name}">'
            f'<span class="tag">{s.name}</span></div>'
            for i, s in enumerate(streams)
        )
        return PAGE.replace("__CELLS__", cells)

    def mjpeg(stream):
        def gen():
            last = -1
            while True:
                jpg, last = stream.wait_next(last)
                if jpg is None:
                    continue
                yield (b"--frame\r\nContent-Type: image/jpeg\r\n"
                       b"Content-Length: " + str(len(jpg)).encode() + b"\r\n\r\n"
                       + jpg + b"\r\n")

        return Response(gen(), mimetype="multipart/x-mixed-replace; boundary=frame")

    @app.route("/video/<int:i>")
    def video(i):
        if i < 0 or i >= len(streams):
            abort(404)
        return mjpeg(streams[i])

    def by_kind(kind, n):
        found = [s for s in streams if s.name.startswith(kind)]
        if n < 0 or n >= len(found):
            abort(404)
        return mjpeg(found[n])

    @app.route("/csi")
    @app.route("/csi/<int:n>")
    def csi(n=0):
        return by_kind("CSI", n)

    @app.route("/usb")
    @app.route("/usb/<int:n>")
    def usb(n=0):
        return by_kind("USB", n)

    @app.route("/stats")
    def stats():
        return jsonify([
            {"id": i, "name": s.name, "fps": round(s.fps, 1),
             "inference_ms": round(s.infer_ms, 1), "detections": s.detections}
            for i, s in enumerate(streams)
        ])

    return app


def resolve_usb_devices(spec):
    """'auto' = kamery USB z /dev/v4l/by-id; inaczej indeksy/sciezki po przecinku."""
    spec = spec.strip()
    if not spec:
        return []
    if spec == "auto":
        devs = sorted(glob.glob("/dev/v4l/by-id/*-video-index0"))
        if not devs:
            log.warning("--usb auto: nie znaleziono kamer USB w /dev/v4l/by-id")
        return devs
    return [int(x) if x.strip().isdigit() else x.strip()
            for x in spec.split(",") if x.strip()]


def parse_args():
    p = argparse.ArgumentParser(description="Podglad kamer RPi + Hailo w sieci")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--hef", default=DEFAULT_HEF, help="sciezka do modelu .hef")
    p.add_argument("--labels", default=None,
                   help="plik z nazwami klas (jedna na linie); domyslnie COCO")
    p.add_argument("--debug", action="store_true",
                   help="loguj wyniki Hailo (struktura wyjscia + wykrycia)")
    p.add_argument("--log-interval", type=float, default=1.0,
                   help="co ile sekund logowac wykrycia w --debug")
    p.add_argument("--no-ai", action="store_true", help="sam podglad, bez Hailo")
    p.add_argument("--threshold", type=float, default=0.5)
    p.add_argument("--width", type=int, default=1280)
    p.add_argument("--height", type=int, default=720)
    p.add_argument("--fps", type=int, default=20)
    p.add_argument("--quality", type=int, default=75, help="jakosc JPEG 1-100")
    p.add_argument("--csi", type=int, default=None,
                   help="ile kamer CSI uzyc (domyslnie: wszystkie wykryte)")
    p.add_argument("--usb", default="",
                   help="kamery USB: 'auto' albo lista indeksow/sciezek, np. 8 lub "
                        "/dev/v4l/by-id/usb-...-video-index0")
    return p.parse_args()


def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    global LABELS
    args = parse_args()
    LABELS = pick_labels(args.hef, args.labels)

    hailo_ctx = None
    model_size = None
    if not args.no_ai:
        if Hailo is None:
            raise SystemExit("Brak picamera2.devices.Hailo. Zainstaluj hailo-all "
                             "albo uruchom z --no-ai.")
        if not os.path.exists(args.hef):
            raise SystemExit(f"Nie znaleziono pliku HEF: {args.hef}")
        hailo_ctx = Hailo(args.hef)

    hailo = hailo_ctx.__enter__() if hailo_ctx else None
    if hailo:
        h, w, _ = hailo.get_input_shape()
        model_size = (w, h)
        log.info("Hailo OK, wejscie modelu: %dx%d", w, h)
        log.info("Model: %s | etykiety: %d klas (np. %s)",
                 args.hef, len(LABELS), ", ".join(LABELS[:3]))

    size = (args.width, args.height)
    sources = []
    try:
        infos = Picamera2.global_camera_info()
        log.info("libcamera cameras: %s",
                 [(c.get("Num"), c.get("Model"), c.get("Id")) for c in infos])
        # libcamera wymienia tez kamery USB (UVC) - te obslugujemy osobno przez OpenCV
        csi_nums = [c["Num"] for c in infos
                    if "usb" not in str(c.get("Id", "")).lower()]
        if args.csi is not None:
            csi_nums = csi_nums[:args.csi]
        for i in csi_nums:
            sources.append(CsiSource(i, size, args.fps, model_size))
        for n, dev in enumerate(resolve_usb_devices(args.usb)):
            log.info("Kamera USB %d: %s", n, dev)
            sources.append(UsbSource(dev, n, size, args.fps, model_size))

        if not sources:
            raise SystemExit("Nie znaleziono zadnej kamery.")

        streams = [Stream(s) for s in sources]
        stop_event = threading.Event()
        hailo_lock = threading.Lock()
        for st in streams:
            threading.Thread(target=worker, daemon=True,
                             args=(st, hailo, hailo_lock, args, stop_event)).start()

        log.info("Kamery: %s", ", ".join(s.name for s in streams))
        log.info("Otworz w przegladarce: http://<ADRES_PI>:%d", args.port)
        create_app(streams).run(host=args.host, port=args.port,
                                threaded=True, debug=False)
    finally:
        for s in sources:
            s.close()
        if hailo_ctx:
            hailo_ctx.__exit__(None, None, None)


if __name__ == "__main__":
    main()
