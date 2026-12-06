# Podgląd kamer Raspberry Pi 5 + Hailo w sieci

Serwer działa na Raspberry Pi: pobiera obraz ze wszystkich podłączonych kamer
naraz: Raspberry Pi Camera Module (CSI) oraz kamer USB/UVC (np. Logitech C910,
Alcor 058f:5608, 4World), puszcza klatki przez model YOLO na układzie Hailo, rysuje ramki
wykryć i udostępnia strumień MJPEG. Obraz oglądasz w przeglądarce na laptopie
w tej samej sieci.

## Wymagania

- Raspberry Pi 5 z Hailo (AI Kit / AI HAT+), Raspberry Pi OS Bookworm
- Dowolna kombinacja kamer (wszystkie są wykrywane automatycznie, nic nie trzeba wskazywać):
  - Camera Module 3 / inne kamery CSI (Pi 5 obsługuje maks. 2 CSI),
  - kamery USB zgodne z UVC, np. Logitech HD Webcam C910 (`046d:0821`),
    Alcor Micro USB 2.0 WebCamera (`058f:5608`), 4World
  - kamery USB najlepiej w niebieskie porty USB 3.0, zwłaszcza gdy jest ich kilka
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
sudo apt install -y python3-picamera2 python3-opencv python3-numpy hailo-all v4l-utils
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

Wszystkie kamery są wykrywane automatycznie (CSI + USB). Kolejność: `CSI 0`, `CSI 1`, potem `USB 0`, `USB 1`... Podpis na obrazie zawiera model kamery. Sprawdzenie, co widzi system:

```bash
.venv/bin/python camera_server.py --list-usb   # kamery USB z ID jak w lsusb
rpicam-hello --list-cameras                    # kamery CSI
lsusb
v4l2-ctl --list-devices
v4l2-ctl -d /dev/video0 --list-formats-ext   # obsługiwane rozdzielczości i FPS
```

Pojedyncza kamera: `http://ADRES_PI:8000/video/0` (lub `/usb/0`)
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
| `--usb` | kamery USB: `auto`, lista indeksów/ścieżek (`0,2`) albo puste = wyłącz | `auto` |
| `--usb-match` | przy `auto`: tylko kamery o danym ID USB z `lsusb` (np. `058f:5608`) lub fragmencie nazwy (np. `alcor`) | wszystkie USB |
| `--usb-format` | format obrazu z kamery: `MJPG` (płynniej) lub `YUYV` | `MJPG` |
| `--list-usb` | wypisz wykryte kamery USB i zakończ | |
| `--csi N` | ile kamer CSI użyć; `0` = bez CSI | wszystkie wykryte |
| `--port` | port HTTP | 8000 |

Przykłady:

```bash
# WSZYSTKO naraz: Camera Module (CSI) + Logitech C910 + Alcor
.venv/bin/python camera_server.py

# tylko kamery USB (bez CSI)
.venv/bin/python camera_server.py --csi 0

# tylko Camera Module, bez USB
.venv/bin/python camera_server.py --usb ""

# tylko Logitech C910
.venv/bin/python camera_server.py --csi 0 --usb-match 046d:0821

# kamera Alcor Micro USB 2.0 WebCamera (ID 058f:5608 z lsusb) i nic więcej
.venv/bin/python camera_server.py --usb-match 058f:5608

# DWIE takie same kamery (058f:5608) w jednej sesji - oba strumienie naraz
.venv/bin/python camera_server.py --usb-match 058f:5608

# niższe obciążenie / tryb, który kamera na pewno obsługuje
.venv/bin/python camera_server.py --usb-match 058f:5608 --width 640 --height 480 --fps 30

# konkretna kamera po stałej ścieżce (nie zmienia się po przepięciu portu)
.venv/bin/python camera_server.py --usb /dev/v4l/by-id/usb-...-video-index0

```

### Dwie identyczne kamery

Obie są wykrywane automatycznie i dostają numery `USB 0` i `USB 1`; strona główna
pokazuje je obok siebie, a osobno są pod `/usb/0` i `/usb/1`. Takie same kamery
bez numeru seryjnego różnią się tylko portem USB, więc serwer wskazuje je przez
`/dev/v4l/by-path/...` (stałe, zależne od portu). Dzięki temu:

- numeracja `USB 0/USB 1` jest taka sama po każdym restarcie,
- **nie przekładaj kamer między portami**, jeśli chcesz zachować kolejność
  (zamiana portów = zamiana numerów),
- `--list-usb` pokazuje, która kamera jest pod którym numerem; sprawdź to zasłaniając
  jedną z nich.

Dwie kamery USB 2.0 przy 1280x720 MJPG zwykle spokojnie mieszczą się w paśmie, ale
jeśli obraz zacina się, wepnij je do osobnych portów (np. jedna w USB 3.0 niebieski,
druga w USB 2.0 czarny) lub obniż `--width/--height` i `--fps`. Układ Hailo jest
współdzielony, więc FPS każdej kamery spada, gdy obie działają z AI.

### Różne kamery naraz

Każda kamera jest otwierana osobno: jeśli jedna jest zajęta lub uszkodzona,
serwer zapisuje błąd w logu i działa dalej z pozostałymi. Wszystkie dostają ten sam
tryb (`--width/--height/--fps`). Jeśli kamera go nie obsługuje (np. Alcor często
tylko 640x480), użyje najbliższego własnego trybu - log startowy pokazuje, co
faktycznie przyjęła. Logitech C910 obsługuje 1280x720 i 1920x1080 w MJPG.

Odłączenie i ponowne podłączenie kabla USB nie wymaga restartu serwera:
strumień sam wraca po kilku sekundach.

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

- **`Nie znaleziono żadnej kamery`**: sprawdź kabel i `lsusb`, potem `--list-usb`.
  Kamera 4World to zwykle OEM-owa kamera UVC (np. `058f:5608 Alcor Micro`),
  więc dopasowuj po ID z `lsusb`, nie po marce.
- **`Permission denied` na `/dev/video0`**: `sudo usermod -aG video $USER` i zaloguj się ponownie.
- **Kamera działa, ale mało FPS / inna rozdzielczość**: kamera nie obsługuje żądanego
  trybu. Sprawdź `v4l2-ctl -d /dev/video0 --list-formats-ext` i ustaw `--width/--height`
  na obsługiwaną wartość (log startowy pokazuje, co kamera faktycznie przyjęła).
- **Kamera CSI**: `rpicam-hello --list-cameras`, kabel CSI.
- **`Brak picamera2.devices.Hailo`**: zainstaluj `hailo-all` i zrestartuj Pi.
- **`Nie znaleziono pliku HEF`**: sprawdź `ls /usr/share/hailo-models/` i podaj `--hef`.
- **Błąd po zmianie modelu**: kod zakłada model YOLO z wbudowanym NMS
  (jak `yolov8s_h8l.hef`). Inne modele mają inny format wyjścia
  i wymagają zmiany funkcji `extract_detections`.
- **Kamera zajęta**: zamknij inne programy używające kamery (`rpicam-*`, `cheese`, drugi serwer); `fuser /dev/video0` pokaże, kto ją trzyma.
- **Opóźnienia / mało FPS**: obniż `--width/--height`, `--fps` i `--quality`.
  Przy wielu kamerach lepiej Ethernet niż Wi-Fi.
- **Brak dostępu z laptopa**: sprawdź adres IP, ten sam podsieć i ewentualny firewall.

## Uwaga o bezpieczeństwie

Serwer nie ma uwierzytelniania. Używaj go tylko w zaufanej sieci lokalnej
i nie wystawiaj portu 8000 do internetu.
