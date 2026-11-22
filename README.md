# Podgląd kamer Raspberry Pi 5 + Hailo w sieci

Serwer działa na Raspberry Pi: pobiera obraz z kamer (Camera Module 3 przez CSI,
opcjonalnie USB), puszcza klatki przez model YOLO na układzie Hailo, rysuje ramki
wykryć i udostępnia strumień MJPEG. Obraz oglądasz w przeglądarce na laptopie
w tej samej sieci.

## Wymagania

- Raspberry Pi 5 z Hailo (AI Kit / AI HAT+), Raspberry Pi OS Bookworm
- Kamera Camera Module 3 (Pi 5 obsługuje maks. 2 kamery CSI)
- Dostęp do Pi po SSH, Pi i laptop w tej samej sieci

## 1. Wysłanie plików na Raspberry Pi po SSH

Z laptopa, w katalogu z tymi plikami:

```bash
chmod +x deploy.sh
./deploy.sh pi@ADRES_PI camera-stream
```

Skrypt kopiuje pliki przez `scp` i instaluje zależności (apt + venv).
Ręcznie to samo:

```bash
scp camera_server.py requirements.txt README.md pi@ADRES_PI:camera-stream/
ssh pi@ADRES_PI
sudo apt install -y python3-picamera2 python3-opencv python3-numpy hailo-all
cd camera-stream
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -r requirements.txt
sudo reboot   # tylko przy pierwszej instalacji hailo-all
```

Sprawdź, czy układ jest widoczny: `hailortcli fw-control identify`.

## 2. Uruchomienie

Na Raspberry Pi:

```bash
cd ~/camera-stream
.venv/bin/python camera_server.py
```

Na laptopie otwórz: `http://ADRES_PI:8000`
(adres Pi sprawdzisz przez `hostname -I`, może też działać `http://raspberrypi.local:8000`).

Pojedyncza kamera: `http://ADRES_PI:8000/video/0`
Statystyki (FPS, czas inferencji): `http://ADRES_PI:8000/stats`

## Opcje

| Opcja | Opis | Domyślnie |
|---|---|---|
| `--hef ŚCIEŻKA` | model HEF | `/usr/share/hailo-models/yolov8s_h8l.hef` |
| `--no-ai` | sam podgląd, bez Hailo | wyłączone |
| `--threshold 0.5` | próg pewności wykryć | 0.5 |
| `--width / --height` | rozdzielczość podglądu | 1280x720 |
| `--fps` | klatki na sekundę | 20 |
| `--quality` | jakość JPEG (1-100) | 75 |
| `--csi N` | ile kamer CSI użyć | wszystkie wykryte |
| `--usb 0,1` | dodatkowe kamery USB (indeksy `/dev/videoX`) | brak |
| `--port` | port HTTP | 8000 |

Przykład, 2 kamery CSI + 1 USB, niższe obciążenie:

```bash
.venv/bin/python camera_server.py --usb 0 --width 960 --height 540 --fps 15
```

## 3. Autostart (opcjonalnie)

Utwórz `/etc/systemd/system/camera-stream.service` (podmień `pi` na swojego użytkownika):

```ini
[Unit]
Description=Camera stream + Hailo
After=network-online.target

[Service]
User=pi
WorkingDirectory=/home/pi/camera-stream
ExecStart=/home/pi/camera-stream/.venv/bin/python camera_server.py
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now camera-stream
journalctl -u camera-stream -f   # logi
```

## Rozwiązywanie problemów

- **`Nie znaleziono żadnej kamery`**: sprawdź `rpicam-hello --list-cameras` i kabel CSI.
- **`Brak picamera2.devices.Hailo`**: zainstaluj `hailo-all` i zrestartuj Pi.
- **`Nie znaleziono pliku HEF`**: sprawdź `ls /usr/share/hailo-models/` i podaj `--hef`.
- **Błąd po zmianie modelu**: kod zakłada model YOLO z wbudowanym NMS
  (jak `yolov8s_h8l.hef`). Inne modele mają inny format wyjścia
  i wymagają zmiany funkcji `extract_detections`.
- **Kamera zajęta**: zamknij inne programy używające kamery (`rpicam-*`, drugi serwer).
- **Opóźnienia / mało FPS**: obniż `--width/--height`, `--fps` i `--quality`.
  Przy wielu kamerach lepiej Ethernet niż Wi-Fi.
- **Brak dostępu z laptopa**: sprawdź adres IP, ten sam podsieć i ewentualny firewall.

## Uwaga o bezpieczeństwie

Serwer nie ma uwierzytelniania. Używaj go tylko w zaufanej sieci lokalnej
i nie wystawiaj portu 8000 do internetu.
