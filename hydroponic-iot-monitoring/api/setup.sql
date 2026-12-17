-- ══════════════════════════════════════════════════════════════
-- SETUP DATABASE HIDROPONIK
-- Jalankan di server: psql -U hydro_user -d hydroponic_db -h localhost -f setup.sql
-- ══════════════════════════════════════════════════════════════


-- ── 1. SENSOR DATA ─────────────────────────────────────────────
-- Menyimpan semua hasil pembacaan sensor pH & TDS dari ESP32
CREATE TABLE IF NOT EXISTS sensor_data (
    id        SERIAL PRIMARY KEY,
    lokasi    VARCHAR(20) NOT NULL,   -- 'mixing_tank','kotak_1','kotak_2','kotak_3'
    ph        FLOAT       NOT NULL,
    tds       FLOAT       NOT NULL,
    timestamp TIMESTAMP   DEFAULT NOW()
);

-- Index agar query latest cepat
CREATE INDEX IF NOT EXISTS idx_sensor_lokasi_time ON sensor_data (lokasi, timestamp DESC);


-- ── 2. POMPA STATUS ────────────────────────────────────────────
-- Status ON/OFF setiap pompa dan motor pengaduk (1 baris per pompa)
CREATE TABLE IF NOT EXISTS pompa_status (
    id         SERIAL PRIMARY KEY,
    pompa      VARCHAR(20) UNIQUE NOT NULL,  -- 'pompa_1' s/d 'pompa_6', 'motor_aduk'
    status     VARCHAR(5)  NOT NULL DEFAULT 'off',
    durasi_dtk FLOAT                DEFAULT 0,
    updated_at TIMESTAMP            DEFAULT NOW()
);

-- Isi data awal semua pompa = OFF
INSERT INTO pompa_status (pompa, status) VALUES
    ('pompa_1',   'off'),
    ('pompa_2',   'off'),
    ('pompa_3',   'off'),
    ('pompa_4',   'off'),
    ('pompa_5',   'off'),
    ('pompa_6',   'off'),
    ('motor_aduk','off')
ON CONFLICT (pompa) DO NOTHING;


-- ── 3. SIKLUS LOG ──────────────────────────────────────────────
-- Menyimpan ringkasan tiap siklus pencampuran yang selesai
CREATE TABLE IF NOT EXISTS siklus_log (
    id             SERIAL PRIMARY KEY,
    siklus_ke      INTEGER NOT NULL DEFAULT 1,
    ph_awal        FLOAT,            -- pH sebelum koreksi
    ph_akhir       FLOAT,            -- pH setelah koreksi
    tds_awal       FLOAT,
    tds_akhir      FLOAT,
    durasi_pompa1  FLOAT DEFAULT 0,  -- detik Pompa 1 nyala
    durasi_pompa2  FLOAT DEFAULT 0,  -- detik Pompa 2 nyala
    durasi_pompa3  FLOAT DEFAULT 0,  -- detik Pompa 3 nyala
    timestamp      TIMESTAMP DEFAULT NOW()
);


-- ── 4. PENGATURAN ──────────────────────────────────────────────
-- Konfigurasi sistem yang bisa diubah dari dashboard Flutter
CREATE TABLE IF NOT EXISTS pengaturan (
    id                SERIAL PRIMARY KEY,
    ph_min            FLOAT   DEFAULT 5.5,
    ph_max            FLOAT   DEFAULT 7.0,
    ph_target         FLOAT   DEFAULT 6.5,
    tds_min           INTEGER DEFAULT 800,
    tds_max           INTEGER DEFAULT 1000,
    interval_menit    INTEGER DEFAULT 60,    -- jeda antar siklus
    volume_isi_liter  FLOAT   DEFAULT 18.0,  -- Pompa 1 isi berapa liter
    volume_kotak      FLOAT   DEFAULT 5.0,   -- volume tiap kotak
    faktor_ph         FLOAT   DEFAULT 5.0,   -- selisih pH × faktor = detik pompa
    durasi_aduk       INTEGER DEFAULT 10,    -- detik motor pengaduk
    dibuat_at         TIMESTAMP DEFAULT NOW()
);

-- Isi setting default pertama kali
INSERT INTO pengaturan
    (ph_min, ph_max, ph_target, tds_min, tds_max,
     interval_menit, volume_isi_liter, volume_kotak,
     faktor_ph, durasi_aduk)
VALUES (5.5, 7.0, 6.5, 800, 1000, 60, 18.0, 5.0, 5.0, 10)
ON CONFLICT DO NOTHING;


-- ── 5. ACTIVITY LOG ────────────────────────────────────────────
-- Log setiap aksi pompa ON/OFF untuk ditampilkan di dashboard
CREATE TABLE IF NOT EXISTS activity_log (
    id        SERIAL PRIMARY KEY,
    pompa     VARCHAR(20) NOT NULL,
    aksi      VARCHAR(10) NOT NULL,  -- 'on' atau 'off'
    timestamp TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_log_time ON activity_log (timestamp DESC);


-- ══════════════════════════════════════════════════════════════
-- VERIFIKASI — jalankan ini untuk cek tabel sudah terbuat
-- ══════════════════════════════════════════════════════════════
-- \dt
-- SELECT * FROM pompa_status;
-- SELECT * FROM pengaturan;
