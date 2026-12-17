"""
server.py - penerima foto rak pakcoy di VPS.

Raspberry mengirim tiap foto ke sini. Server lalu:
  1. menyimpan foto aslinya,
  2. mencari letak 32 net pot dengan kalibrasi.py,
  3. memotong foto per pot (sama seperti potong.py),
  4. mencatat semuanya di database kecil (SQLite),
  5. melayani data untuk halaman /rak/.

Pengaturan lewat environment (berkas .env):
    RAK_TOKEN   kata sandi pengiriman, harus sama dengan di Raspberry (wajib)
    RAK_SANDI   kata sandi untuk masuk ke tab Kamera di halaman /rak/
    RAK_DATA    folder data (bawaan: ./data)
    RAK_PORT    port (bawaan: 8200), hanya di 127.0.0.1, Nginx yang meneruskan
    RAK_POT     jumlah pot di rak (bawaan: 32)

Jalankan:  python server.py
"""

import hmac
import io
import json
import os
import re
import secrets
import sqlite3
import shutil
import sys
import tempfile
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from PIL import Image, ImageOps

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kalibrasi  # noqa: E402
import klasifikasi  # noqa: E402

TOKEN = os.environ.get("RAK_TOKEN", "")
SANDI = os.environ.get("RAK_SANDI", "")
LAMA_LOGIN = 14 * 86400          # login berlaku 14 hari
BATAS_JEPRET = 5 * 60            # perintah ambil foto yang tidak diambil Raspberry 5 menit dibatalkan
DATA = os.path.abspath(os.environ.get("RAK_DATA", "data"))
PORT = int(os.environ.get("RAK_PORT", "8200"))
JUMLAH_POT = int(os.environ.get("RAK_POT", "32"))

UKURAN_POT = 320          # sama dengan potong.py
LEBAR_TAMPIL = 1600       # foto untuk halaman dikecilkan supaya cepat dibuka
BATAS_UNGGAH = 25 * 1024 * 1024
WIB = timezone(timedelta(hours=7))

POLA_NAMA = re.compile(r"^rak_([A-Za-z0-9-]+)_(\d{4}-\d{2}-\d{2})_(\d{2})(\d{2})(\d{2})(?:_\d+)?\.jpg$")

FOLDER_FOTO = os.path.join(DATA, "foto")          # foto asli dari kamera
FOLDER_TAMPIL = os.path.join(DATA, "tampil")      # foto kecil untuk halaman
FOLDER_POTONGAN = os.path.join(DATA, "potongan")  # potongan per pot, nama sama dengan potong.py
FOLDER_SAMPAH = os.path.join(DATA, "sampah")      # foto asli yang dihapus (bisa dikembalikan)
ACUAN = os.path.join(DATA, "koordinat_acuan.json")
DB = os.path.join(DATA, "rak.db")
MODEL = klasifikasi.Model(os.environ.get("RAK_MODEL", os.path.join(os.path.dirname(os.path.abspath(__file__)), "model")))

kunci_proses = threading.Lock()   # satu foto diproses dalam satu waktu
kunci_db = threading.Lock()


# ---------- database ----------

def db():
    """Membuka koneksi ke rak.db (baris bisa dibaca dengan nama kolom)."""
    c = sqlite3.connect(DB, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def siapkan():
    """Membuat folder data dan ketujuh tabel database bila belum ada."""
    for f in (FOLDER_FOTO, FOLDER_TAMPIL, FOLDER_POTONGAN, FOLDER_SAMPAH):
        os.makedirs(f, exist_ok=True)
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS foto (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nama TEXT UNIQUE NOT NULL,
            sesi TEXT NOT NULL,
            waktu TEXT NOT NULL,        -- waktu memotret (WIB), dari nama berkas
            diterima TEXT NOT NULL,     -- waktu sampai di VPS
            lebar INTEGER, tinggi INTEGER,
            pot_terbaca INTEGER,        -- jumlah pot yang ditemukan kalibrasi di foto ini
            sumber TEXT,                -- baru / acuan / sebagian / tidak ada
            koordinat TEXT              -- letak pot yang dipakai untuk memotong (JSON)
        )""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_waktu ON foto(waktu)")
        c.execute("CREATE TABLE IF NOT EXISTS login (kunci TEXT PRIMARY KEY, sampai REAL NOT NULL)")
        c.execute("""CREATE TABLE IF NOT EXISTS perintah (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            jenis TEXT NOT NULL,        -- jepret / jadwal
            isi TEXT NOT NULL,          -- JSON
            dibuat REAL NOT NULL,
            diambil REAL,               -- saat Raspberry mengambilnya
            selesai REAL,
            status TEXT NOT NULL,       -- menunggu / diambil / berhasil / gagal / batal
            hasil TEXT
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS hasil (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nama_foto TEXT NOT NULL,    -- foto.nama
            no_pot INTEGER NOT NULL,
            kelas TEXT,                 -- KELAS 1..4, kosong = NULL
            keyakinan REAL,
            peluang TEXT,               -- peluang 4 kelas (JSON)
            kosong INTEGER NOT NULL DEFAULT 0,
            hijau REAL,                 -- proporsi hijau di tengah potongan
            versi_model TEXT,
            waktu REAL,
            UNIQUE(nama_foto, no_pot)
        )""")
        # kunci jawaban untuk pengujian: tanggal pindah tanam tiap pot
        c.execute("CREATE TABLE IF NOT EXISTS tanam (no_pot INTEGER PRIMARY KEY, tgl TEXT NOT NULL)")
        # kunci jawaban yang diisi langsung sebagai kelas (lebih diutamakan daripada tanggal tanam)
        c.execute("CREATE TABLE IF NOT EXISTS kunci_kelas (no_pot INTEGER PRIMARY KEY, kelas TEXT NOT NULL)")
        # foto yang diunggah dari laptop (bukan dari Raspberry); koordinat = letak pot manual (boleh kosong)
        c.execute("CREATE TABLE IF NOT EXISTS unggahan (nama TEXT PRIMARY KEY, koordinat TEXT, waktu REAL)")


def nama_unggahan():
    """Himpunan nama foto yang berasal dari unggahan laptop."""
    with db() as c:
        return {r["nama"] for r in c.execute("SELECT nama FROM unggahan")}


def baris_ke_dict(r, lengkap=False):
    """Mengubah satu baris tabel foto menjadi data JSON untuk halaman web."""
    d = {
        "nama": r["nama"], "sesi": r["sesi"], "waktu": r["waktu"], "diterima": r["diterima"],
        "lebar": r["lebar"], "tinggi": r["tinggi"],
        "pot_terbaca": r["pot_terbaca"], "pot_harap": (len(json.loads(r["koordinat"] or "[]")) or JUMLAH_POT) if r["nama"] in nama_unggahan() else JUMLAH_POT, "sumber": r["sumber"],
        "unggahan": r["nama"] in nama_unggahan(),
    }
    if lengkap:
        d["pot"] = json.loads(r["koordinat"] or "[]")
        d["hasil"] = hasil_foto(r["nama"])
    return d


def hasil_ke_dict(h):
    """Mengubah satu baris tabel hasil (satu pot) menjadi data JSON."""
    return {"no": h["no_pot"], "kelas": h["kelas"], "keyakinan": h["keyakinan"],
            "peluang": json.loads(h["peluang"]) if h["peluang"] else None,
            "kosong": bool(h["kosong"]), "hijau": h["hijau"], "versi_model": h["versi_model"]}


def hasil_foto(nama):
    """Hasil klasifikasi semua pot pada satu foto, urut nomor pot."""
    with db() as c:
        rs = c.execute("SELECT * FROM hasil WHERE nama_foto=? ORDER BY no_pot", (nama,)).fetchall()
    return [hasil_ke_dict(h) for h in rs]


def klasifikasi_foto(nama, sesi, pot):
    """Menilai setiap potongan foto ini dengan model. Mengembalikan jumlah pot yang dinilai."""
    if not pot or not MODEL.status()["ada"]:
        return 0
    nama_foto = os.path.splitext(nama)[0]
    baris = []
    for p in pot:
        jalur = os.path.join(FOLDER_POTONGAN, "%s_pot%02d_%s.jpg" % (sesi, p["no"], nama_foto))
        if not os.path.isfile(jalur):
            continue
        h = MODEL.nilai_pot(jalur)
        if h is None:
            return 0
        baris.append((nama, p["no"], h["kelas"], h["keyakinan"], json.dumps(h["peluang"]) if h["peluang"] else None,
                      int(h["kosong"]), h["hijau"], MODEL.versi(), time.time()))
    with kunci_db, db() as c:
        c.executemany("""INSERT OR REPLACE INTO hasil
            (nama_foto, no_pot, kelas, keyakinan, peluang, kosong, hijau, versi_model, waktu)
            VALUES (?,?,?,?,?,?,?,?,?)""", baris)
    return len(baris)


# ---------- pengujian: kunci jawaban dari tanggal tanam ----------

BATAS_KELAS = [(8, "KELAS 1"), (16, "KELAS 2"), (24, "KELAS 3")]   # HST <= batas; selebihnya KELAS 4


def kelas_dari_hst(hst):
    """Mengubah umur HST menjadi KELAS 1-4; None bila umur tidak diketahui."""
    if hst is None or hst < 0:
        return None
    for batas, k in BATAS_KELAS:
        if hst <= batas:
            return k
    return "KELAS 4"


def baca_tanam():
    """Tanggal pindah tanam per pot dari tabel tanam."""
    with db() as c:
        return {r["no_pot"]: r["tgl"] for r in c.execute("SELECT * FROM tanam ORDER BY no_pot")}


def baca_kunci_kelas():
    """Kunci jawaban kelas per pot dari tabel kunci_kelas."""
    with db() as c:
        return {r["no_pot"]: r["kelas"] for r in c.execute("SELECT * FROM kunci_kelas ORDER BY no_pot")}


def nilai_uji(nama):
    """Membandingkan tebakan model di satu foto dengan kelas asli dari tanggal tanam."""
    with db() as c:
        f = c.execute("SELECT nama, sesi, waktu FROM foto WHERE nama=?", (nama,)).fetchone()
    if not f:
        return None
    tanam = baca_tanam()
    kunci = baca_kunci_kelas()
    hari_foto = datetime.fromisoformat(f["waktu"]).date()
    hasil = {h["no"]: h for h in hasil_foto(nama)}
    kelas = ["KELAS 1", "KELAS 2", "KELAS 3", "KELAS 4"]
    matriks = [[0] * 5 for _ in range(4)]          # baris = asli, kolom = tebakan (+ kosong)
    pot, n_nilai, n_benar, n_dekat = [], 0, 0, 0
    for no in range(1, JUMLAH_POT + 1):
        tgl = tanam.get(no)
        hst = (hari_foto - datetime.strptime(tgl, "%Y-%m-%d").date()).days if tgl else None
        asli = kunci.get(no) or kelas_dari_hst(hst)
        h = hasil.get(no)
        tebak = None if not h else ("kosong" if h["kosong"] else h["kelas"])
        benar = selisih = None
        if asli and tebak:
            n_nilai += 1
            benar = tebak == asli
            n_benar += benar
            if tebak != "kosong":
                selisih = abs(kelas.index(tebak) - kelas.index(asli))
                n_dekat += selisih <= 1
            matriks[kelas.index(asli)][4 if tebak == "kosong" else kelas.index(tebak)] += 1
        pot.append({"no": no, "tgl": tgl, "hst": hst, "asli": asli, "tebak": tebak,
                    "keyakinan": h["keyakinan"] if h and not h["kosong"] else None,
                    "benar": benar, "selisih": selisih})
    return {"nama": f["nama"], "sesi": f["sesi"], "waktu": f["waktu"], "ada_kunci": bool(tanam or kunci),
            "dinilai": n_nilai, "benar": n_benar, "dekat": n_dekat,
            "akurasi": round(n_benar / n_nilai, 4) if n_nilai else None,
            "akurasi_dekat": round(n_dekat / n_nilai, 4) if n_nilai else None,
            "kelas": kelas, "matriks": matriks, "pot": pot}


def uji_ke_csv(u):
    """CSV pemisah titik koma; baris sep=; membuat Excel memisah kolom di pengaturan bahasa apa pun."""
    def pr(x):
        """Mengubah angka 0-1 menjadi persen dengan koma desimal (untuk Excel)."""
        return ("%.1f%%" % (100 * x)).replace(".", ",")
    baris = ["sep=;", "no_pot;tgl_tanam;hst;kelas_asli;tebakan;keyakinan;benar"]
    for p in u["pot"]:
        baris.append(";".join([
            str(p["no"]), p["tgl"] or "", "" if p["hst"] is None else str(p["hst"]), p["asli"] or "",
            p["tebak"] or "", "" if p["keyakinan"] is None else "%d%%" % round(100 * p["keyakinan"]),
            "" if p["benar"] is None else ("ya" if p["benar"] else "tidak")]))
    baris += ["", "foto;" + u["nama"], "waktu_foto;" + u["waktu"],
              "pot_dinilai;%d" % u["dinilai"], "benar;%d" % u["benar"]]
    if u["akurasi"] is not None:
        baris += ["akurasi;" + pr(u["akurasi"]), "akurasi_selisih_maks_1_kelas;" + pr(u["akurasi_dekat"])]
    baris += ["", "matriks (baris=asli kolom=tebakan);" + ";".join(u["kelas"]) + ";kosong"]
    for k, isi in zip(u["kelas"], u["matriks"]):
        baris.append(k + ";" + ";".join(str(x) for x in isi))
    return ("\r\n".join(baris) + "\r\n").encode("utf-8")


def ringkas_foto(daftar_nama):
    """Jumlah pot per kelas untuk beberapa foto sekaligus."""
    hasil = {n: {} for n in daftar_nama}
    if not daftar_nama:
        return hasil
    with db() as c:
        tanda = ",".join("?" * len(daftar_nama))
        for r in c.execute("SELECT nama_foto, COALESCE(kelas, 'kosong') AS k, COUNT(*) AS n FROM hasil "
                           "WHERE nama_foto IN (%s) GROUP BY nama_foto, k" % tanda, daftar_nama):
            hasil[r["nama_foto"]][r["k"]] = r["n"]
    return hasil


# ---------- pengolahan foto ----------

def baca_acuan():
    """Membaca koordinat_acuan.json; None bila belum ada atau rusak."""
    try:
        with open(ACUAN) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def urai_koordinat(teks, jumlah=JUMLAH_POT):
    """'lebar,tinggi|x,y,sisi,baris|...' (urut nomor pot) -> dict acuan. ValueError kalau tidak sah."""
    bag = teks.split("|")
    lebar, tinggi = (int(v) for v in bag[0].split(","))
    pot = []
    for i, b in enumerate(bag[1:]):
        x, y, sisi, baris = (int(v) for v in b.split(","))
        pot.append({"no": i + 1, "baris": baris, "x": x, "y": y, "sisi": sisi})
    if (jumlah is not None and len(pot) != jumlah) or not 1 <= len(pot) <= 64 or lebar <= 0 or tinggi <= 0:
        raise ValueError
    return {"lebar": lebar, "tinggi": tinggi, "pot": pot}


def tulis_acuan(isi):
    """Menulis koordinat_acuan.json lewat berkas sementara supaya tidak setengah tertulis."""
    with open(ACUAN + ".tmp", "w") as f:
        json.dump(isi, f)
    os.replace(ACUAN + ".tmp", ACUAN)


def sesuaikan(acuan, W, H):
    """Menyesuaikan koordinat acuan ke resolusi foto ini. None kalau bentuk foto beda."""
    s = W / acuan["lebar"]
    if abs(H / acuan["tinggi"] - s) > 0.02:
        return None
    return [dict(p, x=int(p["x"] * s), y=int(p["y"] * s), sisi=int(p["sisi"] * s)) for p in acuan["pot"]]


def potong_semua(foto, pot, sesi, nama_foto):
    """Sama dengan potong.py: kotak di tepi digeser masuk, hasil 320 x 320."""
    W, H = foto.size
    for p in pot:
        sisi = min(p["sisi"], W, H)
        x = min(max(p["x"], 0), W - sisi)
        y = min(max(p["y"], 0), H - sisi)
        hasil = foto.crop((int(x), int(y), int(x + sisi), int(y + sisi)))
        hasil = hasil.resize((UKURAN_POT, UKURAN_POT), Image.LANCZOS)
        hasil.save(os.path.join(FOLDER_POTONGAN, "%s_pot%02d_%s.jpg" % (sesi, p["no"], nama_foto)), quality=95)


def proses(nama, sesi, waktu):
    """Kalibrasi + potong + catat. Dipanggil setelah foto tersimpan."""
    jalur = os.path.join(FOLDER_FOTO, nama)
    foto = Image.open(jalur).convert("RGB")
    W, H = foto.size

    with db() as c:
        ung = c.execute("SELECT koordinat FROM unggahan WHERE nama=?", (nama,)).fetchone()

    with kunci_proses:
        ketemu, _ = kalibrasi.koordinat(foto)
        acuan = baca_acuan()
        manual = json.loads(ung["koordinat"]) if ung and ung["koordinat"] else None
        if ung:
            # Foto dari laptop: kamera dan posisinya lain, jadi tidak boleh memakai
            # atau mengganti acuan milik kamera Raspberry.
            if manual and sesuaikan(manual, W, H):
                pot, sumber = sesuaikan(manual, W, H), "manual"
            elif len(ketemu) == JUMLAH_POT:
                pot, sumber = ketemu, "baru"
            elif ketemu:
                pot, sumber = ketemu, "sebagian"
            else:
                pot, sumber = [], "tidak ada"
        elif acuan and acuan.get("manual") and sesuaikan(acuan, W, H):
            # Letak pot ditandai manual (Tandai Pot) untuk posisi kamera ini: dipakai tetap,
            # tidak diganti hasil deteksi otomatis yang bisa salah baca.
            pot, sumber = sesuaikan(acuan, W, H), "manual"
        elif len(ketemu) == JUMLAH_POT:
            pot, sumber = ketemu, "baru"
            with open(ACUAN + ".tmp", "w") as f:
                json.dump({"foto_acuan": nama, "lebar": W, "tinggi": H, "pot": ketemu}, f)
            os.replace(ACUAN + ".tmp", ACUAN)
        elif acuan and sesuaikan(acuan, W, H):
            # Misalnya daun menutupi beberapa pot: pakai letak dari foto terakhir yang lengkap.
            pot, sumber = sesuaikan(acuan, W, H), "acuan"
        elif ketemu:
            pot, sumber = ketemu, "sebagian"
        else:
            pot, sumber = [], "tidak ada"

        nama_foto = os.path.splitext(nama)[0]
        if pot:
            potong_semua(foto, pot, sesi, nama_foto)

        kecil = foto.copy()
        kecil.thumbnail((LEBAR_TAMPIL, LEBAR_TAMPIL * 2), Image.LANCZOS)
        kecil.save(os.path.join(FOLDER_TAMPIL, nama), quality=85)

    # Koordinat disimpan dalam ukuran foto asli; halaman menghitung skalanya sendiri.
    with kunci_db, db() as c:
        c.execute("""INSERT OR REPLACE INTO foto
            (nama, sesi, waktu, diterima, lebar, tinggi, pot_terbaca, sumber, koordinat)
            VALUES (?,?,?,?,?,?,?,?,?)""",
                  (nama, sesi, waktu, datetime.now(WIB).isoformat(timespec="seconds"),
                   W, H, len(ketemu), sumber, json.dumps(pot)))
    try:
        klasifikasi_foto(nama, sesi, pot)
    except Exception as e:   # model bermasalah tidak boleh menggagalkan penerimaan foto
        sys.stderr.write("klasifikasi gagal untuk %s: %s\n" % (nama, e))
    return len(ketemu), sumber


# ---------- Raspberry: keadaan terakhir dan pratinjau ----------

pi = {"terakhir": 0.0, "keadaan": None, "pratinjau": None, "waktu_pratinjau": 0.0, "minta_pratinjau": 0.0}
kunci_pi = threading.Lock()
gagal_masuk = []                 # waktu percobaan login yang salah


def jam(t):
    """Mengubah detik Unix menjadi teks waktu WIB."""
    return datetime.fromtimestamp(t, WIB).isoformat(timespec="seconds") if t else None


def perintah_ke_dict(r):
    """Mengubah satu baris tabel perintah menjadi data JSON."""
    return {"id": r["id"], "jenis": r["jenis"], "isi": json.loads(r["isi"]), "dibuat": jam(r["dibuat"]),
            "diambil": jam(r["diambil"]), "selesai": jam(r["selesai"]), "status": r["status"],
            "hasil": r["hasil"] or ""}


# ---------- sampah ----------

def ke_sampah(nama):
    """Foto asli dipindah ke sampah; foto kecil dan potongan dihapus (dibuat ulang kalau dikembalikan)."""
    if not POLA_NAMA.match(nama):
        return False
    with kunci_proses:
        ada = False
        asli = os.path.join(FOLDER_FOTO, nama)
        if os.path.isfile(asli):
            os.replace(asli, os.path.join(FOLDER_SAMPAH, nama)); ada = True
        try:
            os.remove(os.path.join(FOLDER_TAMPIL, nama))
        except OSError:
            pass
        akhiran = "_" + nama   # potongan: <sesi>_potNN_<nama tanpa .jpg>.jpg
        for f in os.listdir(FOLDER_POTONGAN):
            if f.endswith(akhiran) and re.match(r"^[A-Za-z0-9-]+_pot\d+_", f):
                os.remove(os.path.join(FOLDER_POTONGAN, f))
    with kunci_db, db() as c:
        if c.execute("DELETE FROM foto WHERE nama=?", (nama,)).rowcount:
            ada = True
        c.execute("DELETE FROM hasil WHERE nama_foto=?", (nama,))
    return ada


def dari_sampah(nama):
    """Mengembalikan foto dari sampah ke folder foto, lalu memprosesnya ulang."""
    m = POLA_NAMA.match(nama)
    sampah = os.path.join(FOLDER_SAMPAH, nama)
    if not m or not os.path.isfile(sampah) or os.path.exists(os.path.join(FOLDER_FOTO, nama)):
        return False
    os.replace(sampah, os.path.join(FOLDER_FOTO, nama))
    sesi, tgl, jj, mm, dd = m.groups()
    proses(nama, sesi, "%sT%s:%s:%s+07:00" % (tgl, jj, mm, dd))
    return True


def isi_sampah():
    """Daftar foto di folder sampah beserta sesi, waktu, dan ukurannya."""
    hasil = []
    for f in sorted(os.listdir(FOLDER_SAMPAH), reverse=True):
        m = POLA_NAMA.match(f)
        if m:
            sesi, tgl, jj, mm, dd = m.groups()
            hasil.append({"nama": f, "sesi": sesi, "waktu": "%sT%s:%s:%s+07:00" % (tgl, jj, mm, dd),
                          "ukuran_kb": os.path.getsize(os.path.join(FOLDER_SAMPAH, f)) // 1024})
    return sorted(hasil, key=lambda x: x["waktu"], reverse=True)


def daftar_nama(d):
    """Menyaring daftar nama foto dari permintaan (hanya nama yang sah, maks. 2000)."""
    return [n for n in (d.get("nama") or []) if isinstance(n, str) and POLA_NAMA.match(n)][:2000]


def buat_perintah_pi(jenis, isi):
    """Menambah perintah baru untuk Raspberry ke tabel perintah."""
    with kunci_db, db() as c:
        c.execute("INSERT INTO perintah (jenis, isi, dibuat, status) VALUES (?,?,?,'menunggu')",
                  (jenis, json.dumps(isi), time.time()))


# ---------- HTTP ----------

class Penangan(BaseHTTPRequestHandler):
    server_version = "rak-pakcoy"

    def log_message(self, fmt, *args):
        """Menulis catatan permintaan ke log layanan, kecuali detak/pratinjau/status yang berhasil (supaya log tidak penuh)."""
        pesan = fmt % args
        # detak Raspberry dan pratinjau terjadi tiap beberapa detik; jangan memenuhi log
        if '" 200 ' in pesan and any(x in pesan for x in ("/pi/", "/pratinjau.jpg", "/kamera ", "/perintah ", "/status ")):
            return
        sys.stderr.write("%s %s\n" % (self.address_string(), pesan))

    def kirim(self, kode, isi, jenis="application/json", simpan_cache=False, kue=None):
        """Mengirim jawaban ke browser: JSON atau berkas, aturan cache, dan cookie login."""
        if not isinstance(isi, (bytes, bytearray)):
            isi = json.dumps(isi).encode()
        self.send_response(kode)
        if kue is not None:
            self.send_header("Set-Cookie", kue)
        self.send_header("Content-Type", jenis)
        self.send_header("Content-Length", str(len(isi)))
        self.send_header("Cache-Control", "public, max-age=86400" if simpan_cache else "no-store")
        self.end_headers()
        self.wfile.write(isi)

    def jalur(self):
        """Alamat permintaan tanpa awalan /api/rak."""
        u = urlparse(self.path)
        p = u.path
        if p.startswith("/api/rak"):     # supaya bisa diuji tanpa Nginx
            p = p[len("/api/rak"):]
        return p or "/", parse_qs(u.query)

    def kirim_unduhan(self, jalur, nama, jenis):
        """Mengirim berkas besar sepotong-sepotong sebagai unduhan."""
        ukuran = os.path.getsize(jalur) if isinstance(jalur, str) else None
        self.send_response(200)
        self.send_header("Content-Type", jenis)
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % nama)
        self.send_header("Cache-Control", "no-store")
        if isinstance(jalur, str):
            self.send_header("Content-Length", str(ukuran))
            self.end_headers()
            with open(jalur, "rb") as f:
                shutil.copyfileobj(f, self.wfile, 1 << 20)
        else:                                   # berkas sementara yang sudah terbuka
            jalur.seek(0, 2)
            self.send_header("Content-Length", str(jalur.tell()))
            self.end_headers()
            jalur.seek(0)
            shutil.copyfileobj(jalur, self.wfile, 1 << 20)

    def unduh_zip(self, q):
        """Membuat dan mengirim zip foto asli atau potongan dari foto yang dipilih."""
        jenis = (q.get("jenis") or ["asli"])[0]
        nama = [n for n in (q.get("nama") or [""])[0].split(",") if POLA_NAMA.match(n)][:200]
        if not nama:
            return self.kirim(400, {"galat": "pilih foto dulu"})
        with db() as c:
            baris = [c.execute("SELECT nama, sesi, koordinat FROM foto WHERE nama=?", (n,)).fetchone() for n in nama]
        baris = [r for r in baris if r]
        with tempfile.TemporaryFile(dir=DATA) as tmp:
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as z:     # jpg sudah termampat
                for r in baris:
                    if jenis == "potongan":
                        dasar = os.path.splitext(r["nama"])[0]
                        for p in json.loads(r["koordinat"] or "[]"):
                            b = "%s_pot%02d_%s.jpg" % (r["sesi"], p["no"], dasar)
                            j = os.path.join(FOLDER_POTONGAN, b)
                            if os.path.isfile(j):
                                z.write(j, b)
                    else:
                        j = os.path.join(FOLDER_FOTO, r["nama"])
                        if os.path.isfile(j):
                            z.write(j, r["nama"])
            nama_zip = "rak_%s_%s.zip" % ("potongan" if jenis == "potongan" else "foto",
                                          datetime.now(WIB).strftime("%Y%m%d_%H%M%S"))
            self.kirim_unduhan(tmp, nama_zip, "application/zip")

    def kirim_berkas(self, jalur):
        """Mengirim satu berkas gambar (foto tampil atau potongan) dengan cache 1 hari."""
        try:
            with open(jalur, "rb") as f:
                self.kirim(200, f.read(), "image/jpeg", simpan_cache=True)
        except OSError:
            self.kirim(404, {"galat": "tidak ada"})

    def baca_json(self, batas=20000):
        """Membaca isi permintaan sebagai JSON, dengan batas ukuran."""
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            n = 0
        if n <= 0 or n > batas:
            return {}
        try:
            return json.loads(self.rfile.read(n))
        except ValueError:
            return {}

    def token_pi_benar(self):
        """Memeriksa header X-Token dari Raspberry."""
        return bool(TOKEN) and hmac.compare_digest(self.headers.get("X-Token", ""), TOKEN)

    def sudah_masuk(self):
        """Memeriksa cookie login di tabel login (dan masa berlakunya)."""
        kue = self.headers.get("Cookie", "")
        m = re.search(r"(?:^|;\s*)rak_masuk=([A-Za-z0-9_-]{20,})", kue)
        if not m:
            return False
        with db() as c:
            r = c.execute("SELECT sampai FROM login WHERE kunci=?", (m.group(1),)).fetchone()
        return bool(r) and r["sampai"] > time.time()

    def keadaan_pi(self):
        """Keadaan Raspberry: waktu detak terakhir, online bila detak < 40 detik, isi laporan terakhir."""
        with kunci_pi:
            umur = time.time() - pi["terakhir"] if pi["terakhir"] else None
            return {"terakhir": jam(pi["terakhir"]), "umur_detik": int(umur) if umur is not None else None,
                    "online": umur is not None and umur < 40, "keadaan": pi["keadaan"],
                    "ada_pratinjau": pi["pratinjau"] is not None,
                    "waktu_pratinjau": jam(pi["waktu_pratinjau"])}

    # --- GET ---
    def do_GET(self):
        """Melayani semua alamat GET /api/rak/... (data, foto, pengujian, kamera, unduhan)."""
        p, q = self.jalur()
        if p == "/saya":
            return self.kirim(200, {"masuk": self.sudah_masuk(), "sandi_diatur": bool(SANDI)})
        if p == "/sampah":
            if not self.sudah_masuk():
                return self.kirim(401, {"galat": "belum masuk"})
            return self.kirim(200, isi_sampah())
        if p in ("/kamera", "/pratinjau.jpg", "/perintah"):
            if not self.sudah_masuk():
                return self.kirim(401, {"galat": "belum masuk"})
            if p == "/kamera":
                return self.kirim(200, self.keadaan_pi())
            if p == "/pratinjau.jpg":
                with kunci_pi:
                    pi["minta_pratinjau"] = time.time()
                    gambar = pi["pratinjau"]
                if gambar is None:
                    return self.kirim(404, {"galat": "belum ada pratinjau"})
                return self.kirim(200, gambar, "image/jpeg")
            with db() as c:
                rs = c.execute("SELECT * FROM perintah ORDER BY id DESC LIMIT 15").fetchall()
            return self.kirim(200, [perintah_ke_dict(r) for r in rs])
        if p == "/status":
            return self.kirim(200, self.status())
        if p == "/terbaru":
            with db() as c:
                r = c.execute("SELECT * FROM foto ORDER BY waktu DESC, id DESC LIMIT 1").fetchone()
            return self.kirim(200, baris_ke_dict(r, lengkap=True) if r else None)
        if p == "/riwayat":
            n = max(1, min(500, int((q.get("n") or ["60"])[0] or 60)))
            with db() as c:
                rs = c.execute("SELECT * FROM foto ORDER BY waktu DESC, id DESC LIMIT ?", (n,)).fetchall()
            daftar = [baris_ke_dict(r) for r in rs]
            ringkas = ringkas_foto([d["nama"] for d in daftar])
            for d in daftar:
                d["ringkas"] = ringkas.get(d["nama"], {})
            return self.kirim(200, daftar)
        m = re.match(r"^/riwayat_pot/(\d{1,2})$", p)
        if m:
            n = max(1, min(100, int((q.get("n") or ["12"])[0] or 12)))
            with db() as c:
                rs = c.execute("""SELECT f.nama, f.waktu, h.kelas, h.keyakinan, h.kosong FROM foto f
                    LEFT JOIN hasil h ON h.nama_foto = f.nama AND h.no_pot = ?
                    WHERE f.sumber != 'tidak ada' ORDER BY f.waktu DESC LIMIT ?""", (int(m.group(1)), n)).fetchall()
            return self.kirim(200, [{"nama": r["nama"], "waktu": r["waktu"], "kelas": r["kelas"],
                                     "keyakinan": r["keyakinan"], "kosong": bool(r["kosong"]) if r["kosong"] is not None else None}
                                    for r in rs])
        if p == "/tanam":
            return self.kirim(200, {"pot": baca_tanam(), "kelas": baca_kunci_kelas(), "jumlah_pot": JUMLAH_POT,
                                    "hari_ini": datetime.now(WIB).strftime("%Y-%m-%d")})
        m = re.match(r"^/uji(_csv)?/([^/]+)$", p)
        if m and POLA_NAMA.match(m.group(2)):
            u = nilai_uji(m.group(2))
            if not u:
                return self.kirim(404, {"galat": "tidak ada"})
            if not m.group(1):
                return self.kirim(200, u)
            isi = uji_ke_csv(u)
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="uji_%s.csv"' % os.path.splitext(u["nama"])[0])
            self.send_header("Content-Length", str(len(isi)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(isi)
            return
        if p == "/acuan":
            a = baca_acuan()
            return self.kirim(200, {"ada": bool(a), "manual": bool(a and a.get("manual")),
                                    "foto_acuan": a.get("foto_acuan") if a else None,
                                    "lebar": a.get("lebar") if a else None, "tinggi": a.get("tinggi") if a else None})
        m = re.match(r"^/asli/([^/]+)$", p)
        if m and POLA_NAMA.match(m.group(1)):
            if not self.sudah_masuk():
                return self.kirim(401, {"galat": "belum masuk"})
            jalur = os.path.join(FOLDER_FOTO, m.group(1))
            if not os.path.isfile(jalur):
                return self.kirim(404, {"galat": "tidak ada"})
            return self.kirim_unduhan(jalur, m.group(1), "image/jpeg")
        if p == "/unduh_zip":
            if not self.sudah_masuk():
                return self.kirim(401, {"galat": "belum masuk"})
            return self.unduh_zip(q)
        m = re.match(r"^/data/([^/]+)$", p)
        if m and POLA_NAMA.match(m.group(1)):
            with db() as c:
                r = c.execute("SELECT * FROM foto WHERE nama=?", (m.group(1),)).fetchone()
            return self.kirim(200 if r else 404, baris_ke_dict(r, lengkap=True) if r else {"galat": "tidak ada"})
        m = re.match(r"^/foto/([^/]+)$", p)
        if m and POLA_NAMA.match(m.group(1)):
            return self.kirim_berkas(os.path.join(FOLDER_TAMPIL, m.group(1)))
        m = re.match(r"^/pot/([^/]+)/(\d{1,2})$", p)
        if m and POLA_NAMA.match(m.group(1)):
            nama = m.group(1)
            with db() as c:
                r = c.execute("SELECT sesi FROM foto WHERE nama=?", (nama,)).fetchone()
            if not r:
                return self.kirim(404, {"galat": "tidak ada"})
            berkas = "%s_pot%02d_%s.jpg" % (r["sesi"], int(m.group(2)), os.path.splitext(nama)[0])
            return self.kirim_berkas(os.path.join(FOLDER_POTONGAN, berkas))
        self.kirim(404, {"galat": "alamat tidak dikenal"})

    def status(self):
        """Isi GET /status: foto terbaru, umur foto, jumlah foto, dan keadaan model."""
        with db() as c:
            r = c.execute("SELECT * FROM foto ORDER BY waktu DESC, id DESC LIMIT 1").fetchone()
            hari = datetime.now(WIB).strftime("%Y-%m-%d")
            n_hari = c.execute("SELECT COUNT(*) FROM foto WHERE substr(waktu,1,10)=?", (hari,)).fetchone()[0]
            n_semua = c.execute("SELECT COUNT(*) FROM foto").fetchone()[0]
            kirim_akhir = c.execute("SELECT MAX(diterima) FROM foto").fetchone()[0]
        sekarang = datetime.now(WIB)
        umur = None
        if r:
            umur = int((sekarang - datetime.fromisoformat(r["waktu"])).total_seconds())
        return {
            "sekarang": sekarang.isoformat(timespec="seconds"),
            "terbaru": baris_ke_dict(r) if r else None,
            "umur_detik": umur,          # berapa lama sejak foto terbaru dipotret
            "foto_hari_ini": n_hari,
            "foto_semua": n_semua,
            "terakhir_diterima": kirim_akhir,
            "model": MODEL.status(),
        }

    # --- POST ---
    def do_POST(self):
        """Melayani semua alamat POST /api/rak/... (unggah, detak, perintah, sampah, acuan, tanam)."""
        p, _ = self.jalur()
        if p == "/masuk":
            return self.masuk()
        if p == "/keluar":
            m = re.search(r"rak_masuk=([A-Za-z0-9_-]+)", self.headers.get("Cookie", ""))
            if m:
                with kunci_db, db() as c:
                    c.execute("DELETE FROM login WHERE kunci=?", (m.group(1),))
            return self.kirim(200, {"ok": True},
                              kue="rak_masuk=; Path=/api/rak/; Max-Age=0; HttpOnly; Secure; SameSite=Strict")
        if p == "/perintah":
            return self.buat_perintah()
        if p in ("/hapus", "/pulihkan", "/kosongkan"):
            if not self.sudah_masuk():
                return self.kirim(401, {"galat": "belum masuk"})
            d = self.baca_json(batas=300000)
            if p == "/hapus":
                nama = daftar_nama(d)
                n = [x for x in nama if ke_sampah(x)]
                ung = nama_unggahan()
                milik_pi = [x for x in nama if x not in ung]
                if milik_pi:      # Raspberry ikut memindah fotonya ke sampah
                    buat_perintah_pi("hapus", {"nama": milik_pi})
            elif p == "/pulihkan":
                nama = daftar_nama(d)
                n = [x for x in nama if dari_sampah(x)]
                ung = nama_unggahan()
                if [x for x in n if x not in ung]:
                    buat_perintah_pi("pulihkan", {"nama": [x for x in n if x not in ung]})
            else:
                n = []
                for f in os.listdir(FOLDER_SAMPAH):
                    if POLA_NAMA.match(f):
                        os.remove(os.path.join(FOLDER_SAMPAH, f)); n.append(f)
            return self.kirim(200, {"ok": True, "jumlah": len(n)})
        if p == "/acuan":
            if not self.sudah_masuk():
                return self.kirim(401, {"galat": "belum masuk"})
            d = self.baca_json()
            a = baca_acuan()
            if d.get("lepas"):
                if a:
                    a["manual"] = False
                    tulis_acuan(a)
                return self.kirim(200, {"ok": True})
            try:
                baru = urai_koordinat(str(d.get("koordinat", "")))
            except ValueError:
                return self.kirim(400, {"galat": "file koordinat tidak sah (harus %d pot dari alat Tandai Pot)" % JUMLAH_POT})
            baru.update({"foto_acuan": str(d.get("foto", ""))[:80] or "manual", "manual": True})
            tulis_acuan(baru)
            return self.kirim(200, {"ok": True})
        if p == "/proses_ulang":
            if not self.sudah_masuk():
                return self.kirim(401, {"galat": "belum masuk"})
            nama = [n for n in (self.baca_json().get("nama") or []) if isinstance(n, str) and POLA_NAMA.match(n)][:60]
            hasil = []
            for n in nama:
                with db() as c:
                    r = c.execute("SELECT sesi, waktu FROM foto WHERE nama=?", (n,)).fetchone()
                if not r or not os.path.isfile(os.path.join(FOLDER_FOTO, n)):
                    continue
                try:
                    k, sumber = proses(n, r["sesi"], r["waktu"])
                    hasil.append({"nama": n, "pot_terbaca": k, "sumber": sumber})
                except Exception as e:
                    hasil.append({"nama": n, "galat": str(e)})
            return self.kirim(200, {"ok": True, "hasil": hasil})
        if p == "/tanam":
            if not self.sudah_masuk():
                return self.kirim(401, {"galat": "belum masuk"})
            d = self.baca_json()
            if isinstance(d.get("kelas"), dict):
                with kunci_db, db() as c:
                    for k, v in d["kelas"].items():
                        try:
                            no = int(k)
                        except ValueError:
                            continue
                        if not 1 <= no <= JUMLAH_POT:
                            continue
                        if v in (None, ""):
                            c.execute("DELETE FROM kunci_kelas WHERE no_pot=?", (no,))
                        elif v in ("KELAS 1", "KELAS 2", "KELAS 3", "KELAS 4"):
                            c.execute("INSERT OR REPLACE INTO kunci_kelas (no_pot, kelas) VALUES (?,?)", (no, v))
                return self.kirim(200, {"ok": True, "pot": baca_tanam(), "kelas": baca_kunci_kelas()})
            ubah = d.get("pot")
            if not isinstance(ubah, dict):
                return self.kirim(400, {"galat": "format salah"})
            with kunci_db, db() as c:
                for k, v in ubah.items():
                    try:
                        no = int(k)
                    except ValueError:
                        continue
                    if not 1 <= no <= JUMLAH_POT:
                        continue
                    if v in (None, ""):
                        c.execute("DELETE FROM tanam WHERE no_pot=?", (no,))
                    elif isinstance(v, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
                        try:
                            datetime.strptime(v, "%Y-%m-%d")
                        except ValueError:
                            continue
                        c.execute("INSERT OR REPLACE INTO tanam (no_pot, tgl) VALUES (?,?)", (no, v))
            return self.kirim(200, {"ok": True, "pot": baca_tanam()})
        if p == "/klasifikasi_ulang":
            if not self.sudah_masuk():
                return self.kirim(401, {"galat": "belum masuk"})
            if not MODEL.status()["ada"]:
                return self.kirim(400, {"galat": "model belum siap: " + MODEL.status()["galat"]})
            n = max(1, min(60, int(self.baca_json().get("n", 20) or 20)))
            with db() as c:
                rs = c.execute("SELECT nama, sesi, koordinat FROM foto ORDER BY waktu DESC LIMIT ?", (n,)).fetchall()
            mulai, jml = time.time(), 0
            for r in rs:
                if klasifikasi_foto(r["nama"], r["sesi"], json.loads(r["koordinat"] or "[]")):
                    jml += 1
            return self.kirim(200, {"ok": True, "foto": jml, "detik": round(time.time() - mulai, 1)})
        if p == "/pi/hapus":
            if not self.token_pi_benar():
                return self.kirim(401, {"galat": "token salah"})
            n = [x for x in daftar_nama(self.baca_json(batas=300000)) if ke_sampah(x)]
            return self.kirim(200, {"ok": True, "jumlah": len(n)})
        if p == "/pi/detak":
            return self.detak()
        if p == "/pi/pratinjau":
            if not self.token_pi_benar():
                return self.kirim(401, {"galat": "token salah"})
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                n = 0
            if n <= 0 or n > 2 * 1024 * 1024:
                return self.kirim(400, {"galat": "ukuran tidak wajar"})
            isi = self.rfile.read(n)
            with kunci_pi:
                pi["pratinjau"], pi["waktu_pratinjau"] = isi, time.time()
            return self.kirim(200, {"ok": True})
        if p == "/unggah":
            return self.unggah()
        if p != "/upload":
            return self.kirim(404, {"galat": "alamat tidak dikenal"})
        if not TOKEN or not hmac.compare_digest(self.headers.get("X-Token", ""), TOKEN):
            return self.kirim(401, {"galat": "token salah"})
        nama = self.headers.get("X-Nama", "")
        m = POLA_NAMA.match(nama)
        if not m:
            return self.kirim(400, {"galat": "nama berkas tidak sesuai pola rak_<sesi>_<tanggal>_<jam>.jpg"})
        try:
            panjang = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            panjang = 0
        if panjang <= 0 or panjang > BATAS_UNGGAH:
            return self.kirim(400, {"galat": "ukuran foto tidak wajar"})
        isi = self.rfile.read(panjang)
        try:
            Image.open(io.BytesIO(isi)).verify()
        except Exception:
            return self.kirim(400, {"galat": "bukan foto JPEG yang utuh"})

        sesi, tgl, jj, mm, dd = m.groups()
        waktu = "%sT%s:%s:%s+07:00" % (tgl, jj, mm, dd)
        jalur = os.path.join(FOLDER_FOTO, nama)
        if os.path.exists(jalur):
            with db() as c:
                r = c.execute("SELECT * FROM foto WHERE nama=?", (nama,)).fetchone()
            if r:   # sudah pernah diterima: jawab OK supaya Raspberry tidak mengirim ulang
                return self.kirim(200, {"ok": True, "sudah_ada": True,
                                        "pot_terbaca": r["pot_terbaca"], "sumber": r["sumber"]})
        try:
            os.remove(os.path.join(FOLDER_SAMPAH, nama))
        except OSError:
            pass
        with open(jalur + ".tmp", "wb") as f:
            f.write(isi)
        os.replace(jalur + ".tmp", jalur)
        try:
            n, sumber = proses(nama, sesi, waktu)
        except Exception as e:
            return self.kirim(500, {"galat": "gagal memproses: %s" % e})
        self.kirim(200, {"ok": True, "pot_terbaca": n, "pot_harap": JUMLAH_POT, "sumber": sumber})


    def unggah(self):
        """Foto rak dari laptop. Badan = berkas foto; keterangan di header X-Sesi, X-Waktu, X-Koordinat."""
        if not self.sudah_masuk():
            return self.kirim(401, {"galat": "belum masuk"})
        sesi = re.sub(r"[^A-Za-z0-9-]", "", self.headers.get("X-Sesi", ""))[:20] or "unggah"
        mw = re.fullmatch(r"(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?", self.headers.get("X-Waktu", ""))
        if not mw:
            return self.kirim(400, {"galat": "waktu foto belum diisi"})
        tgl, jj, mm, dd = mw.group(1), mw.group(2), mw.group(3), mw.group(4) or "00"
        try:
            datetime.strptime("%s %s:%s:%s" % (tgl, jj, mm, dd), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return self.kirim(400, {"galat": "waktu foto tidak sah"})
        manual = None
        teks = self.headers.get("X-Koordinat", "")
        if teks:   # "lebar,tinggi|x,y,sisi,baris|..." urut nomor pot
            try:
                manual = urai_koordinat(teks, jumlah=None)
            except ValueError:
                return self.kirim(400, {"galat": "file koordinat tidak sah (harus %d pot dari alat Tandai Pot)" % JUMLAH_POT})
        try:
            panjang = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            panjang = 0
        if panjang <= 0 or panjang > BATAS_UNGGAH:
            return self.kirim(400, {"galat": "ukuran foto harus di bawah %d MB" % (BATAS_UNGGAH // 1048576)})
        isi = self.rfile.read(panjang)
        try:
            gambar = Image.open(io.BytesIO(isi))
            gambar.load()
        except Exception:
            return self.kirim(400, {"galat": "berkas bukan foto yang bisa dibaca"})
        if manual and not sesuaikan(manual, *ImageOps.exif_transpose(gambar).size):
            return self.kirim(400, {"galat": "file koordinat dibuat untuk foto dengan ukuran/bentuk lain"})

        dasar = "rak_%s_%s_%s%s%s" % (sesi, tgl, jj, mm, dd)
        nama, k = dasar + ".jpg", 1
        while any(os.path.exists(os.path.join(f, nama)) for f in (FOLDER_FOTO, FOLDER_SAMPAH)):
            k += 1
            nama = "%s_%d.jpg" % (dasar, k)
        jalur = os.path.join(FOLDER_FOTO, nama)
        # foto HP sering menyimpan arah putar di EXIF; luruskan, lalu simpan sebagai JPEG
        if gambar.format == "JPEG" and gambar.getexif().get(0x0112, 1) in (0, 1):
            data_simpan = isi
        else:
            buf = io.BytesIO()
            ImageOps.exif_transpose(gambar).convert("RGB").save(buf, "JPEG", quality=95)
            data_simpan = buf.getvalue()
        with kunci_db, db() as c:
            c.execute("INSERT OR REPLACE INTO unggahan (nama, koordinat, waktu) VALUES (?,?,?)",
                      (nama, json.dumps(manual) if manual else None, time.time()))
        with open(jalur + ".tmp", "wb") as f:
            f.write(data_simpan)
        os.replace(jalur + ".tmp", jalur)
        try:
            n, sumber = proses(nama, sesi, "%sT%s:%s:%s+07:00" % (tgl, jj, mm, dd))
        except Exception as e:
            return self.kirim(500, {"galat": "gagal memproses: %s" % e})
        self.kirim(200, {"ok": True, "nama": nama, "pot_terbaca": n, "pot_harap": JUMLAH_POT, "sumber": sumber})

    def masuk(self):
        """Login tab Kamera: cek sandi, batasi percobaan salah, buat cookie rak_masuk."""
        if not SANDI:
            return self.kirim(403, {"galat": "RAK_SANDI belum diisi di .env"})
        sekarang = time.time()
        gagal_masuk[:] = [t for t in gagal_masuk if sekarang - t < 600]
        if len(gagal_masuk) >= 10:
            return self.kirim(429, {"galat": "terlalu banyak percobaan salah, tunggu 10 menit"})
        d = self.baca_json()
        if not hmac.compare_digest(str(d.get("sandi", "")).encode(), SANDI.encode()):
            gagal_masuk.append(sekarang)
            time.sleep(1)
            return self.kirim(401, {"galat": "kata sandi salah"})
        kunci = secrets.token_urlsafe(32)
        with kunci_db, db() as c:
            c.execute("DELETE FROM login WHERE sampai < ?", (sekarang,))
            c.execute("INSERT INTO login VALUES (?,?)", (kunci, sekarang + LAMA_LOGIN))
        return self.kirim(200, {"ok": True}, kue="rak_masuk=%s; Path=/api/rak/; Max-Age=%d; HttpOnly; Secure; SameSite=Strict"
                          % (kunci, LAMA_LOGIN))

    def buat_perintah(self):
        """Membuat perintah jepret atau jadwal untuk Raspberry dari tab Kamera."""
        if not self.sudah_masuk():
            return self.kirim(401, {"galat": "belum masuk"})
        d = self.baca_json()
        jenis = d.get("jenis")
        if jenis == "jepret":
            sesi = "".join(ch for ch in str(d.get("sesi", "")) if ch.isalnum() or ch == "-")[:20] or "manual"
            isi = {"sesi": sesi}
        elif jenis == "jadwal":
            jam_ = sorted({x for x in d.get("jam", []) if isinstance(x, str) and re.match(r"^([01]\d|2[0-3]):[0-5]\d$", x)})
            if len(jam_) > 24:
                return self.kirim(400, {"galat": "terlalu banyak jam"})
            isi = {"aktif": bool(d.get("aktif")), "jam": jam_}
        else:
            return self.kirim(400, {"galat": "perintah tidak dikenal"})
        with kunci_db, db() as c:
            if jenis == "jadwal":   # perubahan jadwal lama yang belum diambil tidak perlu dijalankan lagi
                c.execute("UPDATE perintah SET status='batal', hasil='diganti perubahan yang lebih baru' "
                          "WHERE jenis='jadwal' AND status='menunggu'")
            c.execute("INSERT INTO perintah (jenis, isi, dibuat, status) VALUES (?,?,?,'menunggu')",
                      (jenis, json.dumps(isi), time.time()))
        return self.kirim(200, {"ok": True})

    def detak(self):
        """Raspberry melapor tiap beberapa detik: keadaannya, hasil perintah, dan mengambil perintah baru."""
        if not self.token_pi_benar():
            return self.kirim(401, {"galat": "token salah"})
        d = self.baca_json(batas=200000)
        sekarang = time.time()
        with kunci_pi:
            pi["terakhir"] = sekarang
            if isinstance(d.get("keadaan"), dict):
                pi["keadaan"] = d["keadaan"]
            mau_pratinjau = sekarang - pi["minta_pratinjau"] < 20
        with kunci_db, db() as c:
            for h in d.get("hasil", []) or []:
                try:
                    c.execute("UPDATE perintah SET selesai=?, status=?, hasil=? WHERE id=? AND status='diambil'",
                              (sekarang, "berhasil" if h.get("ok") else "gagal", str(h.get("pesan", ""))[:300],
                               int(h.get("id"))))
                except (TypeError, ValueError):
                    pass
            c.execute("UPDATE perintah SET status='batal', hasil='Raspberry tidak mengambilnya dalam 5 menit' "
                      "WHERE jenis='jepret' AND status='menunggu' AND dibuat < ?", (sekarang - BATAS_JEPRET,))
            rs = c.execute("SELECT * FROM perintah WHERE status='menunggu' ORDER BY id").fetchall()
            for r in rs:
                c.execute("UPDATE perintah SET status='diambil', diambil=? WHERE id=?", (sekarang, r["id"]))
        return self.kirim(200, {"perintah": [{"id": r["id"], "jenis": r["jenis"], "isi": json.loads(r["isi"])} for r in rs],
                                "pratinjau": mau_pratinjau})


def main():
    """Memeriksa .env, menyiapkan folder dan database, mencetak status model, lalu menjalankan server di 127.0.0.1:PORT."""
    if not TOKEN:
        print("RAK_TOKEN belum diisi. Isi di berkas .env dulu.")
        sys.exit(1)
    siapkan()
    if not SANDI:
        print("RAK_SANDI belum diisi: tab Kamera di halaman /rak/ tidak bisa dipakai.")
    st = MODEL.status()
    print("Model:", ("%s, versi %s" % (st["label"], st["versi"])) if st["ada"] else ("belum aktif (%s)" % st["galat"]))
    print("Data di %s" % DATA)
    print("Mendengarkan di 127.0.0.1:%d" % PORT)
    ThreadingHTTPServer(("127.0.0.1", PORT), Penangan).serve_forever()


if __name__ == "__main__":
    main()
