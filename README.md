# Smart Farming IoT & AI

Monitoring hidroponik, deteksi umur pakcoy, dan kamera rak tanaman.

## Persiapan
Linux, Python 3, Node.js 20.6+, PostgreSQL, InfluxDB, dan broker MQTT.
Salin `.env.example` menjadi `.env` di tiap proyek, lalu isi nilainya.
Sesuaikan alamat dan nama database di dalam kode dengan servermu.

## 1. Monitoring hidroponik (API)
    cd hydroponic-iot-monitoring/api
    python3 -m venv venv && . venv/bin/activate
    pip install -r requirements.txt
    set -a; . ./.env; set +a
    python app.py

Skema database ada di `setup.sql`.

## 2. MQTT subscriber
    cd hydroponic-iot-monitoring/mqtt-subscriber
    npm install
    node --env-file=.env index.js

## 3. Deteksi umur pakcoy
    cd pakcoy-age-detection
    python3 -m venv venv && . venv/bin/activate
    pip install -r requirements.txt
    set -a; . ./.env; set +a
    cd app && uvicorn app:app --host 127.0.0.1 --port 8100

## 4. Kamera rak pakcoy
    cd pakcoy-rack-camera
    python3 -m venv venv && . venv/bin/activate
    pip install -r requirements.txt
    set -a; . ./.env; set +a
    python server.py

## Folder rahasia
Konfigurasi dan database terenkripsi. Password hanya dari pemilik.
