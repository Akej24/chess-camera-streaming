#!/usr/bin/env bash
# Wysyla pliki na Raspberry Pi po SSH i przygotowuje srodowisko.
# Uzycie: ./deploy.sh [uzytkownik@adres] [katalog_docelowy]
# Przyklad: ./deploy.sh pi@192.168.88.42 camera-stream
set -euo pipefail

PI="${1:-pi@raspberrypi.local}"
DEST="${2:-camera-stream}"

echo ">> Tworze katalog $DEST na $PI"
ssh "$PI" "mkdir -p $DEST"

echo ">> Kopiuje pliki"
scp camera_server.py requirements.txt README.md "$PI:$DEST/"

echo ">> Instaluje zaleznosci (apt + venv)"
ssh -t "$PI" "sudo apt-get install -y python3-picamera2 python3-opencv python3-numpy hailo-all v4l-utils \
  && cd $DEST \
  && python3 -m venv --system-site-packages .venv \
  && .venv/bin/pip install -r requirements.txt"

echo
echo ">> Gotowe. Uruchom na Pi:"
echo "   ssh $PI"
echo "   cd $DEST && .venv/bin/python camera_server.py"
echo "   Potem na laptopie: http://<ADRES_PI>:8000"
#cd camera-stream && .venv/bin/python camera_server.py
#.venv/bin/python camera_server.py --hef /usr/share/hailo-models/yolov8m_h10.hef