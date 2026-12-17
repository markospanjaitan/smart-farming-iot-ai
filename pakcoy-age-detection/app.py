import os, io, hmac, hashlib, datetime as dt
from pathlib import Path
import numpy as np
from PIL import Image, ImageOps
from fastapi import FastAPI, UploadFile, File, Form, Header, HTTPException
from fastapi.responses import FileResponse
from psycopg2.pool import SimpleConnectionPool

# ---- Pengaturan (nilai final diisi setelah training di Colab) ----
BASE = Path("/opt/ai-pakcoy")
FOTO = BASE / "data" / "foto"
MODEL_PATH = BASE / "model" / "model.tflite"
MODEL_VERSI = os.environ.get("MODEL_VERSI", "model-v1")
IMG_SIZE = 224                      # harus sama dengan saat training
MAX_BYTES = 5 * 1024 * 1024         # batas unggahan 5 MB
NAMA = ["Kelas 1 (0-8 HSP)", "Kelas 2 (9-16 HSP)",
        "Kelas 3 (17-24 HSP)", "Kelas 4 (25+ HSP, siap panen)"]
SISA = ["sekitar 17-35 hari lagi", "sekitar 9-26 hari lagi",
        "sekitar 1-18 hari lagi", "siap dipanen sekarang"]
WIB = dt.timezone(dt.timedelta(hours=7))
TOKEN = os.environ["UPLOAD_TOKEN"]

pool = SimpleConnectionPool(1, 3, host=os.environ["DB_HOST"],
    dbname=os.environ["DB_NAME"], user=os.environ["DB_USER"],
    password=os.environ["DB_PASS"])

interp = None
if MODEL_PATH.exists():
    from ai_edge_litert.interpreter import Interpreter
    interp = Interpreter(model_path=str(MODEL_PATH))
    interp.allocate_tensors()
else:
    MODEL_VERSI = "dummy-0"

app = FastAPI(title="AI Pakcoy")

def prediksi(img_bytes, img):
    if interp is None:   # DUMMY: acak tetap per foto, BUKAN hasil asli
        seed = int(hashlib.sha256(img_bytes).hexdigest()[:8], 16)
        return np.random.default_rng(seed).dirichlet(np.ones(4))
    x = np.asarray(img.resize((IMG_SIZE, IMG_SIZE)), dtype=np.float32)
    x = np.expand_dims(x, 0)
    i = interp.get_input_details()[0]; o = interp.get_output_details()[0]
    interp.set_tensor(i["index"], x); interp.invoke()
    p = interp.get_tensor(o["index"])[0].astype(np.float64)
    if abs(p.sum() - 1) > 0.01:
        e = np.exp(p - p.max()); p = e / e.sum()
    return p

def baris_ke_json(r):
    waktu, nama, kelas, p1, p2, p3, p4, hst, batch, ver = r
    return {"waktu_foto": waktu.astimezone(WIB).isoformat(), "nama_berkas": nama,
            "kelas": kelas, "nama_kelas": NAMA[kelas-1],
            "probabilitas": [p1, p2, p3, p4], "hst_tercatat": hst,
            "batch": batch, "estimasi_panen": SISA[kelas-1],
            "model_versi": ver, "dummy": ver.startswith("dummy") or "uji" in ver}

KOLOM = "waktu_foto,nama_berkas,kelas,p_kelas1,p_kelas2,p_kelas3,p_kelas4,hst_tercatat,batch,model_versi"

def query(sql, args=()):
    c = pool.getconn()
    try:
        with c.cursor() as cur:
            cur.execute(sql, args); rows = cur.fetchall()
        c.commit(); return rows
    finally:
        pool.putconn(c)

@app.get("/health")
def health():
    return {"ok": True, "model_versi": MODEL_VERSI, "dummy": interp is None or "uji" in MODEL_VERSI}

@app.post("/upload")
def upload(file: UploadFile = File(...), batch: str = Form(None),
           hst: int = Form(None), x_token: str = Header(None)):
    if not x_token or not hmac.compare_digest(x_token, TOKEN):
        raise HTTPException(401, "token salah")
    data = file.file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "foto terlalu besar (maks 5 MB)")
    try:
        img = Image.open(io.BytesIO(data)); img.load(); img = ImageOps.exif_transpose(img).convert("RGB")
    except Exception:
        raise HTTPException(400, "berkas bukan gambar yang valid")
    now = dt.datetime.now(WIB)
    folder = FOTO / f"{now:%Y-%m-%d}"; folder.mkdir(parents=True, exist_ok=True)
    nama = f"{now:%Y%m%d_%H%M%S}.jpg"
    img.save(folder / nama, "JPEG", quality=92)
    p = prediksi(data, img); kelas = int(np.argmax(p)) + 1
    query("INSERT INTO prediksi (waktu_foto,nama_berkas,kelas,p_kelas1,p_kelas2,"
          "p_kelas3,p_kelas4,hst_tercatat,batch,model_versi) "
          "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
          (now, f"{now:%Y-%m-%d}/{nama}", kelas, *[float(v) for v in p], hst, batch, MODEL_VERSI))
    return {"kelas": kelas, "nama_kelas": NAMA[kelas-1],
            "probabilitas": [round(float(v), 4) for v in p],
            "model_versi": MODEL_VERSI, "dummy": interp is None or "uji" in MODEL_VERSI}

@app.get("/hasil/terbaru")
def terbaru():
    r = query(f"SELECT {KOLOM} FROM prediksi ORDER BY waktu_foto DESC LIMIT 1")
    if not r: raise HTTPException(404, "belum ada prediksi")
    return baris_ke_json(r[0])

@app.get("/hasil/riwayat")
def riwayat(limit: int = 30):
    limit = max(1, min(limit, 365))
    r = query(f"SELECT {KOLOM} FROM prediksi ORDER BY waktu_foto DESC LIMIT %s", (limit,))
    return [baris_ke_json(x) for x in r]

@app.get("/foto/terbaru")
def foto_terbaru():
    r = query("SELECT nama_berkas FROM prediksi ORDER BY waktu_foto DESC LIMIT 1")
    if not r: raise HTTPException(404, "belum ada foto")
    f = (FOTO / r[0][0]).resolve()
    if FOTO.resolve() not in f.parents or not f.exists():
        raise HTTPException(404, "berkas tidak ada")
    return FileResponse(f, media_type="image/jpeg")
