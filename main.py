
"""
NET TAKİP - Bulut Backend (FastAPI)
------------------------------------
Bu sunucu mobil (BeeWare) uygulamasının konuştuğu API'dir.
Tüm veriler Supabase (bulut Postgres) üzerinde saklanır - cihazda HİÇBİR
şey saklanmaz, uygulama internetsiz çalışmaz.

Çalıştırmadan önce ortam değişkenlerini ayarla (Render'da "Environment"
sekmesinden, yerelde .env dosyasından):
    SUPABASE_URL=...
    SUPABASE_KEY=...

Yerel test:
    pip install -r requirements.txt
    uvicorn main:app --reload
"""

import os
import re
import math
import socket
from urllib.parse import urlparse
from datetime import date
from typing import Optional

import httpx
from bs4 import BeautifulSoup
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from supabase import create_client, Client

app = FastAPI(title="Net Takip API")

# Mobil uygulama artık bir WebView (HTML/JS) içinden fetch() ile bu API'yi
# çağırıyor - bu yüzden CORS'a izin vermemiz gerekiyor.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

def _temizle_url(url: str) -> str:
    """Başta/sonda boşluk, tırnak, / ve /rest/v1 fazlalıklarını temizler."""
    url = url.strip().strip('"').strip("'").strip()
    url = url.rstrip("/")
    if url.endswith("/rest/v1"):
        url = url[: -len("/rest/v1")]
    return url.rstrip("/")


SUPABASE_URL = _temizle_url(os.environ.get("SUPABASE_URL", ""))
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "").strip().strip('"').strip("'").strip()
supabase: Optional[Client] = None
if SUPABASE_URL and SUPABASE_KEY:
    supabase = create_client(SUPABASE_URL, SUPABASE_KEY)


# ---------------------------------------------------------------------
# VERİ MODELLERİ
# ---------------------------------------------------------------------
class ProfilOlustur(BaseModel):
    kullanici_id: str          # cihazda üretilen sabit bir kimlik (örn. UUID)
    universite: str
    bolum: str
    aktif_gunler: str = "Her gün"


class NetKaydi(BaseModel):
    kullanici_id: str
    tarih: str      # YYYY-MM-DD
    ders: str
    net: float


class IlerlemeKaydi(BaseModel):
    kullanici_id: str
    yuzde: float


# ---------------------------------------------------------------------
# YKSATLAS.COM ÜZERİNDEN HEDEF SIRALAMA/NET ARAMA
# ---------------------------------------------------------------------
def slug_yap(metin: str) -> str:
    """'Bilgisayar Mühendisliği' -> 'bilgisayar-muhendisligi' """
    tr_harfler = str.maketrans("çğıöşüÇĞİÖŞÜ", "cgiosuCGIOSU")
    metin = metin.translate(tr_harfler).lower()
    metin = re.sub(r"[^a-z0-9]+", "-", metin).strip("-")
    return metin


def siralamadan_net_tahmini(siralama: int) -> float:
    """Aynı sezgisel formül: sıralama -> yaklaşık toplam net (0-138 aralığı)."""
    if siralama <= 0:
        return 80.0
    net = 130.0 - 22.0 * math.log10(siralama)
    return max(20.0, min(138.0, net))


async def hedef_bilgisi_bul(universite: str, bolum: str) -> dict:
    """
    yksatlas.com/bolum/{slug} sayfasını çeker, verilen üniversite adını
    içeren satırı bulup başarı sırasını okur. Bulamazsa None döner.
    NOT: Bu bir web kazıma (scraping) işlemidir; hedef site tasarımını
    değiştirirse bu fonksiyonun güncellenmesi gerekir.
    """
    bolum_slug = slug_yap(bolum)
    url = f"https://yksatlas.com/bolum/{bolum_slug}"

    async with httpx.AsyncClient(timeout=10, headers={"User-Agent": "Mozilla/5.0"}) as client:
        try:
            r = await client.get(url)
            r.raise_for_status()
        except Exception:
            return {"bulundu": False, "hedef_net": siralamadan_net_tahmini(0), "kaynak": "varsayilan"}

    soup = BeautifulSoup(r.text, "html.parser")
    metin = soup.get_text(" ", strip=True)

    # Üniversite adını sayfa metninde ara, yakınındaki sayıyı sıralama olarak al.
    uni_kelimeler = universite.upper().split()
    en_iyi_sira = None
    for satir in metin.split("  "):
        if any(k in satir.upper() for k in uni_kelimeler if len(k) > 3):
            sayilar = re.findall(r"\b\d{1,3}(?:\.\d{3})*\b", satir)
            if sayilar:
                aday = int(sayilar[-1].replace(".", ""))
                if 1 <= aday <= 3_000_000:
                    en_iyi_sira = aday
                    break

    if en_iyi_sira is None:
        return {"bulundu": False, "hedef_net": siralamadan_net_tahmini(0), "kaynak": "varsayilan"}

    return {
        "bulundu": True,
        "hedef_siralama": en_iyi_sira,
        "hedef_net": round(siralamadan_net_tahmini(en_iyi_sira), 1),
        "kaynak": url,
    }


# ---------------------------------------------------------------------
# ENDPOINT'LER
# ---------------------------------------------------------------------
@app.post("/profil")
async def profil_olustur(p: ProfilOlustur):
    if not supabase:
        raise HTTPException(500, "Supabase bağlantısı yapılandırılmamış.")

    hedef = await hedef_bilgisi_bul(p.universite, p.bolum)

    kayit = {
        "kullanici_id": p.kullanici_id,
        "universite": p.universite,
        "bolum": p.bolum,
        "hedef_siralama": hedef.get("hedef_siralama", 0),
        "hedef_net": hedef["hedef_net"],
        "aktif_gunler": p.aktif_gunler,
        "veri_kaynagi": hedef["kaynak"],
        "veri_bulundu": hedef["bulundu"],
    }
    supabase.table("profile").upsert(kayit, on_conflict="kullanici_id").execute()
    return kayit


@app.get("/profil/{kullanici_id}")
def profil_getir(kullanici_id: str):
    if not supabase:
        raise HTTPException(500, "Supabase bağlantısı yapılandırılmamış.")
    res = supabase.table("profile").select("*").eq("kullanici_id", kullanici_id).execute()
    if not res.data:
        raise HTTPException(404, "Profil bulunamadı.")
    return res.data[0]


@app.post("/net")
def net_kaydet(n: NetKaydi):
    if not supabase:
        raise HTTPException(500, "Supabase bağlantısı yapılandırılmamış.")
    supabase.table("nets").insert({
        "kullanici_id": n.kullanici_id,
        "tarih": n.tarih,
        "ders": n.ders,
        "net": n.net,
    }).execute()
    return {"basarili": True}


@app.get("/net/{kullanici_id}")
def netleri_getir(kullanici_id: str):
    if not supabase:
        raise HTTPException(500, "Supabase bağlantısı yapılandırılmamış.")
    res = supabase.table("nets").select("*").eq("kullanici_id", kullanici_id).order("tarih").execute()
    return res.data


@app.get("/grafik/{kullanici_id}")
def haftalik_grafik(kullanici_id: str):
    """Haftalık ortalama net -> grafik verisini backend'de hazır hesaplar."""
    if not supabase:
        raise HTTPException(500, "Supabase bağlantısı yapılandırılmamış.")
    res = supabase.table("nets").select("*").eq("kullanici_id", kullanici_id).order("tarih").execute()
    gunluk = {}
    for row in res.data:
        gunluk[row["tarih"]] = gunluk.get(row["tarih"], 0) + row["net"]

    haftalik = {}
    for tarih_str, toplam in gunluk.items():
        y, m, d = map(int, tarih_str.split("-"))
        hafta_no = date(y, m, d).isocalendar()[1]
        yil = date(y, m, d).isocalendar()[0]
        anahtar = f"{yil}-W{hafta_no:02d}"
        if anahtar not in haftalik:
            haftalik[anahtar] = {"toplam": 0, "gun": 0}
        haftalik[anahtar]["toplam"] += toplam
        haftalik[anahtar]["gun"] += 1

    sonuc = [
        {"hafta": k, "ortalama_net": round(v["toplam"] / v["gun"], 2)}
        for k, v in sorted(haftalik.items())
    ]
    return sonuc


@app.post("/ilerleme")
def ilerleme_kaydet(i: IlerlemeKaydi):
    if not supabase:
        raise HTTPException(500, "Supabase bağlantısı yapılandırılmamış.")
    supabase.table("ilerleme").insert({
        "kullanici_id": i.kullanici_id,
        "tarih": date.today().isoformat(),
        "yuzde": i.yuzde,
    }).execute()
    return {"basarili": True}


@app.get("/ilerleme/{kullanici_id}")
def ilerleme_getir(kullanici_id: str):
    if not supabase:
        raise HTTPException(500, "Supabase bağlantısı yapılandırılmamış.")

    profil = supabase.table("profile").select("*").eq("kullanici_id", kullanici_id).execute()
    if not profil.data:
        raise HTTPException(404, "Profil bulunamadı.")
    hedef_net = profil.data[0]["hedef_net"] or 100

    nets = supabase.table("nets").select("*").eq("kullanici_id", kullanici_id).order("tarih", desc=True).execute()
    gunluk = {}
    for row in nets.data:
        gunluk[row["tarih"]] = gunluk.get(row["tarih"], 0) + row["net"]
    son_7 = list(gunluk.values())[:7]
    otomatik_ortalama = sum(son_7) / len(son_7) if son_7 else 0
    otomatik_yuzde = min(100, max(0, (otomatik_ortalama / hedef_net) * 100))

    manuel = supabase.table("ilerleme").select("*").eq("kullanici_id", kullanici_id).order("tarih", desc=True).limit(1).execute()
    manuel_yuzde = manuel.data[0]["yuzde"] if manuel.data else 0

    return {
        "otomatik_yuzde": round(otomatik_yuzde, 1),
        "manuel_yuzde": manuel_yuzde,
        "hedef_net": hedef_net,
    }


@app.get("/")
def kok():
    return {"durum": "calisiyor", "mesaj": "Net Takip API ayakta"}


@app.get("/debug")
def debug():
    """Sunucunun gerçekte hangi Supabase ayarlarını gördüğünü gösterir.
    Anahtarın kendisini göstermez, sadece uzunluk ve ilk 3 harfini yazar."""
    ham_url = os.environ.get("SUPABASE_URL", "")
    ham_key = os.environ.get("SUPABASE_KEY", "")
    host = urlparse(SUPABASE_URL).hostname
    try:
        dns = "cozuldu: " + socket.gethostbyname(host) if host else "host bos"
    except Exception as e:
        dns = f"COZULEMEDI: {e}"
    return {
        "url_ham_deger": repr(ham_url),
        "url_temizlenmis": SUPABASE_URL,
        "host": host,
        "dns": dns,
        "key_uzunluk": len(SUPABASE_KEY),
        "key_ilk_3_harf": SUPABASE_KEY[:3],
        "key_basinda_sonunda_bosluk_vardi": ham_key != ham_key.strip(),
        "supabase_istemcisi_hazir": supabase is not None,
    }
