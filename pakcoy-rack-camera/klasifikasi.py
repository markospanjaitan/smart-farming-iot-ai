"""
klasifikasi.py - SAKLAR mesin model untuk server rak.

RAK_MESIN di .env:
    torch   -> klasifikasi_torch.py  (PyTorch, model/model_torch.pt)
    lainnya -> klasifikasi_tflite.py (TFLite, model/model.tflite)  [bawaan]
Kembali ke TFLite: ubah RAK_MESIN=tflite di .env lalu restart rak-pakcoy.
"""
import os

MESIN = os.environ.get("RAK_MESIN", "tflite").strip().lower()

if MESIN == "torch":
    from klasifikasi_torch import *          # noqa: F401,F403
    from klasifikasi_torch import _bangun_model  # noqa: F401
else:
    MESIN = "tflite"
    from klasifikasi_tflite import *         # noqa: F401,F403

from klasifikasi_tflite import _kelas_interpreter, _ubah_ukuran  # noqa: F401,E402  (nama lama tetap tersedia)
