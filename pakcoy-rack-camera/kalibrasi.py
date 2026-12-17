"""
kalibrasi.py - mencari letak semua net pot di foto rak secara otomatis.

Net pot hitam di atas styrofoam putih mudah dikenali, jadi kamera TIDAK perlu
dipasang lurus sempurna. Skrip ini mencari tiap pot, lalu menyimpan letaknya.

Cara pakai:
    python kalibrasi.py foto_rak\\rak_s01_....jpg
    python kalibrasi.py foto_rak\\rak_s01_....jpg 32      (kalau jumlah pot bukan 32)

Hasil:
    koordinat.json      - letak tiap pot, dipakai oleh potong.py
    cek_koordinat.jpg   - foto dengan kotak bernomor. BUKA DAN PERIKSA.

Cukup dijalankan SEKALI, selama kamera tidak digeser.
Kalau kamera bergeser, jalankan lagi dengan foto baru.
"""

import json
import sys
from PIL import Image, ImageDraw, ImageFilter

LEBAR_KERJA = 960        # foto dikecilkan dulu supaya cepat
BATAS_GELAP = 75         # lebih gelap dari ini = calon net pot
BATAS_TERANG = 150       # sekeliling pot harus lebih terang dari ini (styrofoam)
KALI_KOTAK = 2.3         # sisi kotak potong = sekian kali garis tengah pot


def komponen(mask, w, h):
    """Mencari gumpalan piksel menyala. Mengembalikan daftar (luas, x0, y0, x1, y1)."""
    px = mask.load()
    dilihat = bytearray(w * h)
    hasil = []
    for sy in range(h):
        for sx in range(w):
            if dilihat[sy * w + sx] or not px[sx, sy]:
                continue
            tumpuk = [(sx, sy)]
            dilihat[sy * w + sx] = 1
            luas, x0, y0, x1, y1 = 0, sx, sy, sx, sy
            while tumpuk:
                x, y = tumpuk.pop()
                luas += 1
                if x < x0: x0 = x
                if x > x1: x1 = x
                if y < y0: y0 = y
                if y > y1: y1 = y
                for nx, ny in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                    if 0 <= nx < w and 0 <= ny < h and not dilihat[ny * w + nx] and px[nx, ny]:
                        dilihat[ny * w + nx] = 1
                        tumpuk.append((nx, ny))
            hasil.append((luas, x0, y0, x1, y1))
    return hasil


def terang_sekeliling(abu, x0, y0, x1, y1, w, h):
    """Bagian dari bingkai tipis sekeliling gumpalan yang berupa styrofoam terang (0..1)."""
    m = max(3, (x1 - x0) // 4)
    ax0, ay0, ax1, ay1 = max(0, x0 - m), max(0, y0 - m), min(w - 1, x1 + m), min(h - 1, y1 + m)
    px = abu.load()
    terang = n = 0
    for x in range(ax0, ax1 + 1):
        for y in (ay0, ay1):
            terang += px[x, y] >= BATAS_TERANG; n += 1
    for y in range(ay0, ay1 + 1):
        for x in (ax0, ax1):
            terang += px[x, y] >= BATAS_TERANG; n += 1
    return terang / max(1, n)


def saring(gumpalan, abu, w, h, skala, ukuran_acuan=None):
    """Membuang gumpalan yang bukan pot (ukuran, bentuk, kepadatan, dan latar styrofoam terang)."""
    calon = []
    for luas, x0, y0, x1, y1 in gumpalan:
        bw, bh = x1 - x0 + 1, y1 - y0 + 1
        if bw < 12 or bh < 12 or bw > w // 6 or bh > h // 3:
            continue
        if not 0.55 <= bw / bh <= 1.8:
            continue
        if luas < 0.35 * bw * bh:
            continue
        if terang_sekeliling(abu, x0, y0, x1, y1, w, h) < 0.45:
            continue
        calon.append(((x0 + x1) / 2 / skala, (y0 + y1) / 2 / skala, (bw + bh) / 2 / skala))
    if not calon:
        return []
    if ukuran_acuan:
        return [c for c in calon if 0.5 * ukuran_acuan <= c[2] <= 1.6 * ukuran_acuan]
    d = sorted(c[2] for c in calon)
    tengah = d[len(d) // 2]
    return [c for c in calon if 0.6 * tengah <= c[2] <= 1.6 * tengah]


def cari_pot(foto):
    """Mencari semua net pot di foto dalam dua putaran; mengembalikan daftar (x tengah, y tengah, garis tengah)."""
    W, H = foto.size
    skala = LEBAR_KERJA / W
    w, h = LEBAR_KERJA, int(H * skala)
    abu = foto.convert("L").resize((w, h), Image.BILINEAR)
    dasar = abu.point(lambda v: 255 if v < BATAS_GELAP else 0)

    # Putaran 1: pot yang berdiri sendiri di tengah styrofoam, untuk tahu ukurannya.
    gelap = dasar.filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.MinFilter(3))
    awal = saring(komponen(gelap, w, h), abu, w, h, skala)
    if not awal:
        return []
    d = sorted(c[2] for c in awal)
    garis_tengah = d[len(d) // 2] * skala

    # Putaran 2: pot di tepi papan atau dekat pipa sering menempel ke bagian gelap
    # di sekitarnya. Sambungan sempit itu diputus dengan beberapa ukuran,
    # lalu pot yang belum ketemu ditambahkan.
    hasil = list(awal)
    tengah = d[len(d) // 2]
    ukuran_k = sorted({max(5, min(25, int(garis_tengah * f) | 1)) for f in (0.15, 0.2, 0.25, 0.3)})
    for k in ukuran_k:
        lepas = dasar.filter(ImageFilter.MinFilter(k)).filter(ImageFilter.MaxFilter(k))
        for c in saring(komponen(lepas, w, h), abu, w, h, skala, ukuran_acuan=tengah):
            if all((c[0] - p[0]) ** 2 + (c[1] - p[1]) ** 2 > (0.6 * tengah) ** 2 for p in hasil):
                hasil.append((c[0], c[1], tengah))
    return hasil


def urutkan(pot):
    """Mengelompokkan jadi baris (atas ke bawah), tiap baris kiri ke kanan."""
    pot = sorted(pot, key=lambda c: c[1])
    baris, sekarang = [], [pot[0]]
    for c in pot[1:]:
        if c[1] - sekarang[-1][1] > 0.8 * c[2]:
            baris.append(sekarang)
            sekarang = [c]
        else:
            sekarang.append(c)
    baris.append(sekarang)
    return [sorted(b, key=lambda c: c[0]) for b in baris]


def garis_lurus(xs, ys):
    """Kecocokan garis lurus y = a + b*x."""
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return my, 0.0
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    return my - b * mx, b


def koordinat(foto):
    """Mencari pot di foto (PIL). Mengembalikan daftar pot bernomor, atau [] kalau tidak ada.
    Dipakai juga oleh server di VPS."""
    pot = cari_pot(foto)
    if not pot:
        return [], 0
    baris = urutkan(pot)

    # Pot di bagian bawah foto tampak lebih besar kalau kamera miring.
    # Ukuran kotak mengikuti ukuran pot setempat, supaya skala tanaman tetap setara.
    a, b = garis_lurus([c[1] for c in pot], [c[2] for c in pot])

    daftar, no = [], 0
    for ib, isi in enumerate(baris):
        for cx, cy, _ in isi:
            no += 1
            sisi = KALI_KOTAK * (a + b * cy)
            daftar.append({
                "no": no, "baris": ib + 1,
                "x": int(round(cx - sisi / 2)), "y": int(round(cy - sisi / 2)),
                "sisi": int(round(sisi)),
            })
    return daftar, len(baris)


def main():
    """Versi baris perintah: mencari pot, menulis koordinat.json dan cek_koordinat.jpg, lalu mencetak ringkasan."""
    if len(sys.argv) < 2:
        print(__doc__)
        return
    jalur = sys.argv[1]
    harap = int(sys.argv[2]) if len(sys.argv) > 2 else 32

    foto = Image.open(jalur).convert("RGB")
    W, H = foto.size
    daftar, jml_baris = koordinat(foto)
    if not daftar:
        print("Tidak ada net pot yang ditemukan. Foto terlalu gelap atau terlalu jauh?")
        return
    isi_baris = [sum(1 for p in daftar if p["baris"] == i + 1) for i in range(jml_baris)]

    with open("koordinat.json", "w") as f:
        json.dump({"foto_acuan": jalur, "lebar": W, "tinggi": H, "pot": daftar}, f, indent=1)

    cek = foto.copy()
    g = ImageDraw.Draw(cek)
    tebal = max(2, W // 700)
    for p in daftar:
        g.rectangle([p["x"], p["y"], p["x"] + p["sisi"], p["y"] + p["sisi"]],
                    outline=(0, 230, 120), width=tebal)
        g.rectangle([p["x"], p["y"], p["x"] + 34 * tebal // 2, p["y"] + 20 * tebal // 2], fill=(0, 0, 0))
        g.text((p["x"] + 4, p["y"] + 2), "%02d" % p["no"], fill=(255, 255, 255))
    cek.save("cek_koordinat.jpg", quality=88)

    kecil = min(p["sisi"] for p in daftar)
    print("Ditemukan %d net pot dalam %d baris: %s" %
          (len(daftar), jml_baris, " + ".join(str(n) for n in isi_baris)))
    print("Ukuran potongan: %d sampai %d piksel" % (kecil, max(p["sisi"] for p in daftar)))
    print("Tersimpan: koordinat.json dan cek_koordinat.jpg")
    if len(daftar) != harap:
        print("\nPERHATIAN: yang diharapkan %d pot, yang ditemukan %d." % (harap, len(daftar)))
        print("Buka cek_koordinat.jpg dan lihat pot mana yang terlewat atau salah.")
    else:
        print("\nJumlahnya cocok. Tetap buka cek_koordinat.jpg dan pastikan tiap kotak berisi satu pot.")
    if kecil < 200:
        print("Catatan: potongan terkecil di bawah 200 piksel. Dekatkan kamera kalau bisa.")


if __name__ == "__main__":
    main()
