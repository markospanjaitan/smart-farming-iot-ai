"""
klasifikasi_torch.py - versi PyTorch dari klasifikasi.py (fungsi dan keluaran sama).

- Model dibaca dari folder model/: model_torch.pt (state_dict) + info_torch.json (opsional).
- Kalau file model_torch.pt diganti, model baru otomatis dipakai (tanpa restart).
- Pot kosong dideteksi dari proporsi warna hijau, sama persis dengan versi TFLite.
- Potongan diperkecil ke 224x224 dengan PIL BILINEAR, SAMA dengan saat pelatihan PyTorch
  (latih_pakcoy_torch.py). Masukan model: RGB 0-255, normalisasi ada di dalam model.

info_torch.json (opsional), contoh:
    {"label": "Model final PyTorch", "final": true, "versi": "2026-12-05_0946"}

Pustaka: numpy, pillow, torch, torchvision (versi CPU).
Jumlah thread CPU: RAK_TORCH_THREADS di .env (bawaan 2).
"""

import json
import os
import threading
import time

from PIL import Image

from klasifikasi_tflite import KELAS, AMBANG_HIJAU, BAGIAN_TENGAH, AMBANG_MASKER, proporsi_hijau, masker_daun  # noqa: F401

UKURAN = 224
THREADS = int(os.environ.get("RAK_TORCH_THREADS", "2"))


def _bangun_model():
    """Arsitektur SAMA dengan ModelPakcoy di latih_pakcoy_torch.py (tanpa unduh bobot ImageNet)."""
    import torch
    import torch.nn as nn
    import torchvision

    class ModelPakcoy(nn.Module):
        def __init__(self):
            super().__init__()
            self.net = torchvision.models.mobilenet_v2(weights=None)
            self.net.classifier = nn.Sequential(nn.Dropout(0.3), nn.Linear(self.net.last_channel, len(KELAS)))
            self.register_buffer("rata", torch.tensor([0.485, 0.456, 0.406]).view(1, 3, 1, 1) * 255.0)
            self.register_buffer("simpang", torch.tensor([0.229, 0.224, 0.225]).view(1, 3, 1, 1) * 255.0)

        def forward(self, x):
            return self.net((x - self.rata) / self.simpang)

    return ModelPakcoy()


class Model:
    def __init__(self, folder):
        """Menyiapkan jalur model/model_torch.pt; model dimuat saat pertama dipakai."""
        self.folder = folder
        self.jalur = os.path.join(folder, "model_torch.pt")
        self.kunci = threading.Lock()
        self.net = None
        self.mtime = None
        self.info = {}
        self.galat = ""

    def _muat(self):
        """Memuat model (dan info_torch.json) bila belum dimuat atau bila model_torch.pt berganti."""
        try:
            mt = os.path.getmtime(self.jalur)
        except OSError:
            self.net, self.mtime, self.galat = None, None, "model_torch.pt belum ada"
            return
        if self.net is not None and mt == self.mtime:
            return
        try:
            import numpy  # noqa: F401
            import torch
            import torchvision  # noqa: F401
        except ImportError as e:
            self.net, self.galat = None, "pustaka PyTorch belum terpasang (%s)" % e
            return
        torch.set_num_threads(max(1, THREADS))
        net = _bangun_model()
        try:
            sd = torch.load(self.jalur, map_location="cpu", weights_only=True)
        except TypeError:                                   # torch lama tanpa weights_only
            sd = torch.load(self.jalur, map_location="cpu")
        net.load_state_dict(sd)
        net.eval()
        self.net, self.mtime, self.galat = net, mt, ""
        info = {}
        try:
            with open(os.path.join(self.folder, "info_torch.json")) as f:
                info = json.load(f)
        except (OSError, ValueError):
            pass
        self.info = {
            "label": info.get("label") or "Model PyTorch",
            "final": bool(info.get("final", False)),
            "versi": info.get("versi") or time.strftime("%Y-%m-%d %H:%M", time.localtime(mt)),
        }
        if info.get("masker"):
            self.info["masker"] = True

    def status(self):
        """Keadaan model untuk halaman web: ada atau tidak, alasan, label, versi, final."""
        with self.kunci:
            try:
                self._muat()
            except Exception as e:
                self.net, self.galat = None, "gagal memuat model: %s" % e
            d = {"ada": self.net is not None, "galat": self.galat}
            if self.net is not None:
                d.update({k: self.info[k] for k in ("label", "final", "versi")})
            return d

    def versi(self):
        """Teks "label (versi)" yang disimpan di kolom versi_model."""
        return "%s (%s)" % (self.info.get("label", "?"), self.info.get("versi", "?"))

    def tebak(self, gambar):
        """Peluang 4 kelas untuk satu potongan (PIL). None kalau model belum siap."""
        import numpy as np
        import torch
        with self.kunci:
            self._muat()
            if self.net is None:
                return None
            if self.info.get("masker"):
                gambar = masker_daun(gambar)
            im = gambar.convert("RGB").resize((UKURAN, UKURAN), Image.BILINEAR)
            x = torch.from_numpy(np.asarray(im, dtype=np.float32).copy()).permute(2, 0, 1)[None]
            with torch.no_grad():
                y = torch.softmax(self.net(x), dim=1)[0].numpy().astype(np.float32)
            return [float(v) for v in y[:len(KELAS)]]

    def nilai_pot(self, jalur_potongan):
        """Hasil satu pot: kosong, atau kelas + keyakinan + peluang (sama dengan versi TFLite)."""
        gambar = Image.open(jalur_potongan).convert("RGB")
        hijau = proporsi_hijau(gambar)
        if hijau < AMBANG_HIJAU:
            return {"kosong": True, "hijau": hijau, "kelas": None, "keyakinan": None, "peluang": None}
        p = self.tebak(gambar)
        if p is None:
            return None
        i = max(range(len(p)), key=lambda k: p[k])
        return {"kosong": False, "hijau": hijau, "kelas": KELAS[i], "keyakinan": p[i], "peluang": p}
