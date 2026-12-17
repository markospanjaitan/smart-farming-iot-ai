"""
klasifikasi.py - menjalankan model MobileNetV2 (model.tflite) untuk setiap potongan pot.

- Model dibaca dari folder model/ (model.tflite + info.json opsional).
- Kalau file model.tflite diganti, model baru otomatis dipakai (tanpa restart).
- Pot kosong dideteksi dari proporsi warna hijau di bagian tengah potongan,
  supaya net pot tanpa tanaman tidak dipaksa masuk kelas 1-4.

info.json (opsional), contoh:
    {"label": "Model uji coba (3 kelas)", "final": false, "versi": "2026-11-23"}

Pustaka yang dibutuhkan: numpy dan salah satu dari
ai-edge-litert (disarankan), tflite-runtime, atau tensorflow.
"""

import json
import os
import threading
import time

from PIL import Image

KELAS = ["KELAS 1", "KELAS 2", "KELAS 3", "KELAS 4"]
# Di bawah ambang ini pot dianggap kosong. Diukur dari potongan asli: kosong 0-0,009, kelas 1 paling kecil 0,016.
# Bisa diubah lewat RAK_AMBANG_HIJAU di .env kalau ternyata ada tanaman kecil yang dianggap kosong.
AMBANG_HIJAU = float(os.environ.get("RAK_AMBANG_HIJAU", "0.012"))
BAGIAN_TENGAH = 0.5     # bagian tengah potongan yang diperiksa warnanya (setengah sisi, kira-kira selebar net pot)


def _kelas_interpreter():
    """Memilih pustaka LiteRT yang tersedia (ai_edge_litert, tflite_runtime, atau tensorflow)."""
    for modul in ("ai_edge_litert.interpreter", "tflite_runtime.interpreter"):
        try:
            return __import__(modul, fromlist=["Interpreter"]).Interpreter
        except ImportError:
            pass
    try:
        import tensorflow as tf
        return tf.lite.Interpreter
    except ImportError:
        return None


def proporsi_hijau(gambar):
    """Bagian piksel hijau (0..1) di tengah potongan."""
    import numpy as np
    hsv = np.asarray(gambar.convert("RGB").convert("HSV"), dtype=np.int16)
    n = hsv.shape[0]
    m = int(n * (1 - BAGIAN_TENGAH) / 2)
    h, s, v = (hsv[m:n - m, m:n - m, i] for i in range(3))
    hijau = (h >= 40) & (h <= 130) & (s >= 60) & (v >= 40)
    return float(hijau.mean())


AMBANG_MASKER = 0.08   # harus sama dengan masker.py di laptop


def masker_daun(gambar):
    """Segmentasi daun: piksel yang bukan hijau dibuat hitam (sama dengan masker.py saat pelatihan)."""
    import numpy as np
    a = np.asarray(gambar.convert("RGB")).astype(np.float32)
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    e = (2 * g - r - b) / (r + g + b + 1.0)
    a[e <= AMBANG_MASKER] = 0
    return Image.fromarray(a.astype(np.uint8))


def _ubah_ukuran(a, tinggi, lebar):
    """Bilinear seperti tf.image.resize (tanpa antialias), supaya sama dengan saat pelatihan."""
    import numpy as np
    H, W = a.shape[:2]
    ys = np.clip((np.arange(tinggi) + 0.5) * H / tinggi - 0.5, 0, H - 1)
    xs = np.clip((np.arange(lebar) + 0.5) * W / lebar - 0.5, 0, W - 1)
    y0, x0 = np.floor(ys).astype(int), np.floor(xs).astype(int)
    y1, x1 = np.minimum(y0 + 1, H - 1), np.minimum(x0 + 1, W - 1)
    wy, wx = (ys - y0)[:, None, None], (xs - x0)[None, :, None]
    atas = a[y0][:, x0] * (1 - wx) + a[y0][:, x1] * wx
    bawah = a[y1][:, x0] * (1 - wx) + a[y1][:, x1] * wx
    return (atas * (1 - wy) + bawah * wy).astype(np.float32)


class Model:
    def __init__(self, folder):
        """Menyiapkan jalur model/model.tflite; model baru dimuat saat pertama dipakai."""
        self.folder = folder
        self.jalur = os.path.join(folder, "model.tflite")
        self.kunci = threading.Lock()
        self.interp = None
        self.mtime = None
        self.info = {}
        self.galat = ""

    def _muat(self):
        """Memuat model (dan info.json) bila belum dimuat atau bila berkas model.tflite berganti."""
        try:
            mt = os.path.getmtime(self.jalur)
        except OSError:
            self.interp, self.mtime, self.galat = None, None, "model.tflite belum ada"
            return
        if self.interp is not None and mt == self.mtime:
            return
        Interpreter = _kelas_interpreter()
        if Interpreter is None:
            self.interp, self.galat = None, "pustaka LiteRT belum terpasang"
            return
        try:
            import numpy  # noqa: F401
        except ImportError:
            self.interp, self.galat = None, "numpy belum terpasang"
            return
        it = Interpreter(model_path=self.jalur)
        it.allocate_tensors()
        self.interp, self.mtime, self.galat = it, mt, ""
        self.masuk = it.get_input_details()[0]
        self.keluar = it.get_output_details()[0]
        info = {}
        try:
            with open(os.path.join(self.folder, "info.json")) as f:
                info = json.load(f)
        except (OSError, ValueError):
            pass
        self.info = {
            "label": info.get("label") or "Model",
            "final": bool(info.get("final", False)),
            "versi": info.get("versi") or time.strftime("%Y-%m-%d %H:%M", time.localtime(mt)),
        }

    def status(self):
        """Keadaan model untuk halaman web: ada atau tidak, alasan, label, versi, final."""
        with self.kunci:
            try:
                self._muat()
            except Exception as e:
                self.interp, self.galat = None, "gagal memuat model: %s" % e
            d = {"ada": self.interp is not None, "galat": self.galat}
            if self.interp is not None:
                d.update(self.info)
            return d

    def versi(self):
        """Teks "label (versi)" yang disimpan di kolom versi_model."""
        return "%s (%s)" % (self.info.get("label", "?"), self.info.get("versi", "?"))

    def tebak(self, gambar):
        """Peluang 4 kelas untuk satu potongan (PIL). None kalau model belum siap."""
        import numpy as np
        with self.kunci:
            self._muat()
            if self.interp is None:
                return None
            _, h, w, _ = self.masuk["shape"]
            if self.info.get("masker"):                    # model dilatih dengan segmentasi daun
                gambar = masker_daun(gambar)
            x = _ubah_ukuran(np.asarray(gambar.convert("RGB"), dtype=np.float32), h, w)[None]
            if self.masuk["dtype"] != np.float32:          # model terkuantisasi
                skala, nol = self.masuk["quantization"]
                x = np.clip(np.round(x / (skala or 1) + nol), 0, 255).astype(self.masuk["dtype"])
            self.interp.set_tensor(self.masuk["index"], x)
            self.interp.invoke()
            y = self.interp.get_tensor(self.keluar["index"])[0].astype(np.float32)
            if self.keluar["dtype"] != np.float32:
                skala, nol = self.keluar["quantization"]
                y = (y - nol) * (skala or 1)
            if y.min() < 0 or abs(float(y.sum()) - 1) > 0.05:  # bukan softmax: ubah jadi peluang
                e = np.exp(y - y.max())
                y = e / e.sum()
            return [float(v) for v in y[:len(KELAS)]]

    def nilai_pot(self, jalur_potongan):
        """Hasil satu pot: kosong, atau kelas + keyakinan + peluang."""
        gambar = Image.open(jalur_potongan).convert("RGB")
        hijau = proporsi_hijau(gambar)
        if hijau < AMBANG_HIJAU:
            return {"kosong": True, "hijau": hijau, "kelas": None, "keyakinan": None, "peluang": None}
        p = self.tebak(gambar)
        if p is None:
            return None
        i = max(range(len(p)), key=lambda k: p[k])
        return {"kosong": False, "hijau": hijau, "kelas": KELAS[i], "keyakinan": p[i], "peluang": p}
