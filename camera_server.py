#!/usr/bin/env python3
"""
Serwer podgladu kamer z detekcja obiektow na ukladzie Hailo.

- Wszystkie kamery wykrywane automatycznie i uzywane naraz:
  Raspberry Pi Camera Module (CSI), Logitech (np. C910), Alcor 058f:5608 i inne UVC.
- Ograniczenia: --csi N (0 = bez CSI), --usb '' (bez USB), --usb-match ID_lub_nazwa
- Lista wykrytych kamer USB: --list-usb
- Obraz z ramkami wykryc dostepny w przegladarce: http://ADRES_PI:8000
- Pojedynczy strumien MJPEG: http://ADRES_PI:8000/video/0
"""
import argparse
import glob
import html
import logging
import os
import re
import threading
import time

import cv2
from flask import Flask, Response, abort, jsonify

try:
    from picamera2 import Picamera2  # potrzebne tylko dla kamer CSI
except Exception:
    Picamera2 = None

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

    def __init__(self, index, size, fps, model_size, label=""):
        self.name = f"CSI {index}"
        self.title = f"{self.name}: {label}" if label else self.name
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
    """Kamera USB (UVC, np. 4World) przez OpenCV/V4L2, z automatycznym ponownym
    polaczeniem po odlaczeniu i przepieciu kabla."""

    REOPEN_AFTER_FAILURES = 10  # tyle nieudanych odczytow = uznajemy, ze kamera znikla
    REOPEN_DELAY = 2.0          # s pomiedzy probami ponownego otwarcia

    def __init__(self, device, n, size, fps, model_size, fourcc="MJPG", label=""):
        self.name = f"USB {n}"
        self.title = f"{self.name}: {label}" if label else self.name
        self.device = device
        self.size = size
        self.fps = fps
        self.model_size = model_size
        self.fourcc = fourcc.upper()
        self.cap = None
        self.failures = 0
        self._open()  # przy pierwszym uruchomieniu blad konczy program

    def _open(self):
        cap = cv2.VideoCapture(self.device, cv2.CAP_V4L2)
        if not cap.isOpened():
            cap.release()
            raise RuntimeError(f"Nie mozna otworzyc kamery USB {self.device}")
        # FOURCC musi byc ustawiony PRZED rozdzielczoscia: kamery UVC w trybie
        # YUYV daja przy 720p tylko kilka FPS, MJPG - pelna plynnosc.
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*self.fourcc))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.size[0])
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.size[1])
        cap.set(cv2.CAP_PROP_FPS, self.fps)
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        cap.set(cv2.CAP_PROP_AUTOFOCUS, 1)  # np. Logitech C910; kamery bez AF ignoruja

        code = int(cap.get(cv2.CAP_PROP_FOURCC))
        got_fourcc = "".join(chr((code >> (8 * i)) & 0xFF) for i in range(4))
        got_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        got_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        got_fps = cap.get(cv2.CAP_PROP_FPS)
        log.info("[%s] %s: %dx%d @ %.0f FPS, format %s",
                 self.name, self.device, got_w, got_h, got_fps, got_fourcc)
        if (got_w, got_h) != tuple(self.size):
            log.warning("[%s] kamera nie obsluguje %dx%d - uzywa %dx%d "
                        "(sprawdz: v4l2-ctl -d %s --list-formats-ext)",
                        self.name, *self.size, got_w, got_h, self.device)
        if got_fourcc != self.fourcc:
            log.warning("[%s] kamera nie przyjela formatu %s (jest %s) - "
                        "przy wyzszych rozdzielczosciach moze byc malo FPS",
                        self.name, self.fourcc, got_fourcc)
        self.cap = cap
        self.failures = 0

    def read(self):
        if self.cap is None:  # kamera byla odlaczona - probujemy wrocic
            time.sleep(self.REOPEN_DELAY)
            try:
                self._open()
                log.info("[%s] kamera polaczona ponownie", self.name)
            except Exception as e:
                log.debug("[%s] ponowne otwarcie nieudane: %s", self.name, e)
                return None, None

        ok, frame = self.cap.read()
        if not ok or frame is None:
            self.failures += 1
            if self.failures >= self.REOPEN_AFTER_FAILURES:
                log.warning("[%s] brak klatek - kamera odlaczona? Czekam na powrot...",
                            self.name)
                self.cap.release()
                self.cap = None
            else:
                time.sleep(0.05)
            return None, None
        self.failures = 0
        lores = cv2.resize(frame, self.model_size) if self.model_size else None
        return frame, lores

    def close(self):
        if self.cap is not None:
            self.cap.release()
            self.cap = None


# --------------------------------------------------------------------------
# Strumien: ostatnia klatka JPEG + statystyki
# --------------------------------------------------------------------------
class Stream:
    def __init__(self, source):
        self.source = source
        self.name = source.name  # "CSI 0" / "USB 1" - do tras /csi/N, /usb/N
        self.title = getattr(source, "title", source.name)  # z modelem, do podgladu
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
            cv2.putText(main, f"{stream.title}  {stream.fps:.1f} FPS", (10, 25),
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
            f'<div class="cell"><img src="/video/{i}" alt="{html.escape(s.title)}">'
            f'<span class="tag">{html.escape(s.title)}</span></div>'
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
            {"id": i, "name": s.name, "title": s.title, "fps": round(s.fps, 1),
             "inference_ms": round(s.infer_ms, 1), "detections": s.detections}
            for i, s in enumerate(streams)
        ])

    return app


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def _symlink_to(dev, directory):
    """Sciezka z katalogu (by-id / by-path) wskazujaca na /dev/videoX 'index0'."""
    for p in sorted(glob.glob(os.path.join(directory, "*-video-index0"))):
        if os.path.realpath(p) == os.path.realpath(dev):
            return p
    return ""


def _sysfs_usb_cameras():
    """Kamery USB z /sys/class/video4linux: lista slownikow
    {name, dev, usbid}. Tylko wezel 'index0' (obraz; index1 to zwykle metadane)
    i tylko urzadzenia na magistrali USB (bez dekoderow wewnetrznych Pi).
    usbid = 'vvvv:pppp' jak w `lsusb`, np. 058f:5608."""
    cams = []
    for node in sorted(glob.glob("/sys/class/video4linux/video*"),
                       key=lambda p: int(re.sub(r"\D", "", os.path.basename(p)) or 0)):
        if _read(os.path.join(node, "index")) != "0":
            continue
        real = os.path.realpath(os.path.join(node, "device"))
        if "/usb" not in real:
            continue
        # katalog interfejsu USB -> rodzic to urzadzenie z idVendor/idProduct
        usbid = "{}:{}".format(_read(os.path.join(real, "..", "idVendor")),
                               _read(os.path.join(real, "..", "idProduct"))).lower()
        dev = "/dev/" + os.path.basename(node)
        cams.append({"name": _read(os.path.join(node, "name")), "dev": dev,
                     "usbid": usbid,
                     "by_id": _symlink_to(dev, "/dev/v4l/by-id"),
                     "by_path": _symlink_to(dev, "/dev/v4l/by-path")})

    # Stabilna sciezka: by-id (nazwa+numer seryjny) jest dobra, dopoki kamery sa
    # rozne. Dwie identyczne kamery bez numeru seryjnego maja te sama nazwe i
    # tylko jedna dostaje wpis by-id - wtedy uzywamy by-path (fizyczny port USB),
    # ktory jest unikalny i nie zmienia sie po restarcie.
    for c in cams:
        twins = [o for o in cams if (o["usbid"], o["name"]) == (c["usbid"], c["name"])]
        if len(twins) == 1 and c["by_id"]:
            c["dev"] = c["by_id"]
        elif c["by_path"]:
            c["dev"] = c["by_path"]
    # stala kolejnosc (USB 0, USB 1...) niezalezna od kolejnosci /dev/videoX
    cams.sort(key=lambda c: c["by_path"] or c["dev"])
    return cams


def list_usb_cameras():
    """Wypisuje wykryte kamery USB (do wyboru wartosci --usb / --usb-match)."""
    cams = _sysfs_usb_cameras()
    if not cams:
        print("Nie wykryto zadnej kamery USB (sprawdz kabel i `lsusb`).")
        return
    for n, c in enumerate(cams):
        print(f"USB {n}: {c['usbid'] or '????:????'}  {c['name']}\n    {c['dev']}")


def resolve_usb_devices(spec, match=""):
    """'auto' = wszystkie kamery USB; inaczej indeksy/sciezki po przecinku.
    match = filtr dla 'auto', bez wzgledu na wielkosc liter: ID USB z `lsusb`
    (np. 058f:5608) albo fragment nazwy (np. 'alcor', 'webcamera')."""
    spec = spec.strip()
    if not spec:
        return []
    if spec != "auto":
        devs = [int(x) if x.strip().isdigit() else x.strip()
                for x in spec.split(",") if x.strip()]
        known = {os.path.realpath(c["dev"]): c["name"] for c in _sysfs_usb_cameras()}
        return [(d, known.get(os.path.realpath(f"/dev/video{d}" if isinstance(d, int)
                                                else d), "")) for d in devs]

    cams = _sysfs_usb_cameras()
    if match:
        m = match.strip().lower()
        cams = [c for c in cams
                if m == c["usbid"] or m in c["name"].lower()
                or m in os.path.basename(c["dev"]).lower()]
    if not cams:
        log.warning("--usb auto: nie znaleziono kamer USB%s. "
                    "Uruchom z --list-usb, aby zobaczyc dostepne urzadzenia.",
                    f" pasujacych do '{match}'" if match else "")
    return [(c["dev"], c["name"]) for c in cams]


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
                   help="ile kamer CSI uzyc (domyslnie: wszystkie wykryte, 0 = bez CSI)")
    p.add_argument("--usb", default="auto",
                   help="kamery USB: 'auto' (domyslnie), '' (wylacz) albo lista "
                        "indeksow/sciezek, np. 0 lub /dev/v4l/by-id/usb-...-video-index0")
    p.add_argument("--usb-match", default="",
                   help="przy --usb auto: tylko kamery o tym ID USB z lsusb "
                        "(np. 058f:5608) lub z tym fragmentem nazwy (np. alcor)")
    p.add_argument("--usb-format", default="MJPG", choices=["MJPG", "YUYV"],
                   help="format obrazu z kamery USB (MJPG = plynniej)")
    p.add_argument("--list-usb", action="store_true",
                   help="wypisz wykryte kamery USB i zakoncz")
    return p.parse_args()


def open_sources(args, size, model_size):
    """Otwiera wszystkie kamery: najpierw CSI, potem USB. Kamera, ktora sie nie
    otworzy (zajeta, uszkodzona), jest pomijana - reszta dziala dalej."""
    sources = []

    if args.csi != 0:
        if Picamera2 is None:
            if args.csi:  # jawnie zadane --csi N
                raise SystemExit("Brak picamera2 (wymagane dla --csi): "
                                 "sudo apt install python3-picamera2")
            log.info("Brak picamera2 - pomijam kamery CSI")
        else:
            try:
                infos = Picamera2.global_camera_info()
            except Exception:
                log.exception("Nie mozna odczytac listy kamer libcamera")
                infos = []
            log.info("libcamera cameras: %s",
                     [(c.get("Num"), c.get("Model"), c.get("Id")) for c in infos])
            # libcamera wymienia tez kamery USB (UVC) - te obslugujemy przez OpenCV
            csi = [c for c in infos if "usb" not in str(c.get("Id", "")).lower()]
            for c in csi[:args.csi] if args.csi else csi:
                try:
                    sources.append(CsiSource(c["Num"], size, args.fps, model_size,
                                             str(c.get("Model", ""))))
                except Exception as e:
                    log.error("Kamera CSI %s niedostepna (zajeta?): %s", c.get("Num"), e)

    for n, (dev, label) in enumerate(resolve_usb_devices(args.usb, args.usb_match)):
        log.info("Kamera USB %d -> %s (%s)", n, dev, label or "?")
        try:
            sources.append(UsbSource(dev, n, size, args.fps, model_size,
                                     args.usb_format, label))
        except Exception as e:
            log.error("Kamera USB %d (%s) niedostepna: %s", n, dev, e)
    return sources


def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    global LABELS
    args = parse_args()
    if args.list_usb:
        list_usb_cameras()
        return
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
        sources.extend(open_sources(args, size, model_size))

        if not sources:
            raise SystemExit("Nie znaleziono zadnej kamery. Sprawdz kabel USB "
                             "i uruchom z --list-usb.")

        streams = [Stream(s) for s in sources]
        stop_event = threading.Event()
        hailo_lock = threading.Lock()
        for st in streams:
            threading.Thread(target=worker, daemon=True,
                             args=(st, hailo, hailo_lock, args, stop_event)).start()

        log.info("Kamery: %s", ", ".join(s.title for s in streams))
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
