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
import time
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
    hedef_net_elle: Optional[float] = None   # kullanıcı biliyorsa kendisi yazar


class NetKaydi(BaseModel):
    kullanici_id: str
    tarih: str      # YYYY-MM-DD
    ders: str
    net: float


class IlerlemeKaydi(BaseModel):
    kullanici_id: str
    yuzde: float


# ---------------------------------------------------------------------
# HEDEF SIRALAMA / NET ARAMA  (kaynak: miletakademi.net, YKS 2026 başarı sıralamaları)
# ---------------------------------------------------------------------
VARSAYILAN_HEDEF_NET = 120.0
SAYFA_ONBELLEK_SURESI = 6 * 3600
_SAYFA_ONBELLEK: dict = {}

TARAYICI_BASLIKLARI = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept-Language": "tr-TR,tr;q=0.9",
    "Accept": "text/html,application/xhtml+xml",
}

GENEL_KELIMELER = {"universitesi", "universite", "uni", "unv", "university"}

# Sık kullanılan kısaltmalar -> okulun sayfadaki adı
KISALTMALAR = {
    "odtu": "orta dogu teknik",
    "itu": "istanbul teknik",
    "ytu": "yildiz teknik",
    "ktu": "karadeniz teknik",
    "gtu": "gebze teknik",
    "deu": "dokuz eylul",
    "bilkent": "ihsan dogramaci bilkent",
    "ibu": "bolu abant izzet baysal",
    "comu": "canakkale onsekiz mart",
    "metu": "orta dogu teknik",
}

# Başarı sırası -> yaklaşık toplam net (TYT 120 + AYT 80 = 200 üzerinden).
# DİKKAT: Bunlar KABA tahmindir (sınav zorluğuna göre yıldan yıla +-10-15 net oynar).
# Gerçek netin biliniyorsa kullanıcı kendisi girer (hedef_net_elle).
NET_TABLOSU = [
    (100, 196.0), (1000, 190.0), (5000, 172.0), (10000, 160.0), (25000, 140.0),
    (50000, 122.0), (100000, 100.0), (200000, 78.0), (300000, 62.0), (500000, 45.0),
]


def slug_yap(metin: str) -> str:
    """'Bilgisayar Mühendisliği (İngilizce)' -> 'bilgisayar-muhendisligi' """
    metin = re.sub(r"\(.*?\)", " ", metin)
    metin = metin.replace("İ", "i").replace("I", "ı")
    metin = metin.lower().translate(str.maketrans("çğıöşüâîû", "cgiosuaiu"))
    return re.sub(r"[^a-z0-9]+", "-", metin).strip("-")


def metin_normallestir(s: str) -> str:
    s = s.replace("İ", "i").replace("I", "ı").lower()
    s = s.translate(str.maketrans("çğıöşüâîû", "cgiosuaiu"))
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def kelimeler(s: str) -> set:
    n = metin_normallestir(s)
    n = KISALTMALAR.get(n, n)
    return {k for k in n.split() if k not in GENEL_KELIMELER}


def siralamadan_net_tahmini(siralama: int) -> float:
    """Başarı sırasını, tablo üzerinde log ölçeğinde doğrusal ara değerleme ile nete çevirir."""
    if siralama <= NET_TABLOSU[0][0]:
        return NET_TABLOSU[0][1]
    if siralama >= NET_TABLOSU[-1][0]:
        return NET_TABLOSU[-1][1]
    for (r1, n1), (r2, n2) in zip(NET_TABLOSU, NET_TABLOSU[1:]):
        if r1 <= siralama <= r2:
            oran = (math.log10(siralama) - math.log10(r1)) / (math.log10(r2) - math.log10(r1))
            return round(n1 + (n2 - n1) * oran, 1)
    return VARSAYILAN_HEDEF_NET


def satirlari_ayikla(html: str) -> list:
    """Tablodaki her satırdan üniversite adı ve başarı sırasını çıkarır. 'Dolmadı' olanlar atlanır."""
    soup = BeautifulSoup(html, "html.parser")
    sonuc = []
    for tr in soup.find_all("tr"):
        hucreler = tr.find_all(["td", "th"])
        if len(hucreler) < 2:
            continue
        metinler = [h.get_text(" ", strip=True) for h in hucreler]
        sira_metni = metinler[-1].strip()
        if not re.fullmatch(r"\d{1,3}(?:\.\d{3})*", sira_metni):
            continue
        ad_hucresi = max(hucreler[:-1], key=lambda h: len(h.get_text(" ", strip=True)))
        baglanti = ad_hucresi.find("a")
        if baglanti and baglanti.get_text(strip=True):
            ad = baglanti.get_text(" ", strip=True)
        else:
            ad = re.split(r"\s*Loading", ad_hucresi.get_text(" ", strip=True))[0].strip()
        if not ad:
            continue
        sonuc.append({"ad": ad, "siralama": int(sira_metni.replace(".", ""))})
    return sonuc


def en_iyi_eslesme(satirlar: list, universite: str):
    """Önce tam ad eşleşmesi, yoksa içeren eşleşme arar. Birden çok program varsa en iyi sıralıyı seçer."""
    aranan = kelimeler(universite)
    if not aranan:
        return None, None
    tam = [s for s in satirlar if kelimeler(s["ad"]) == aranan]
    if tam:
        return min(tam, key=lambda s: s["siralama"]), "tam"
    iceren = [s for s in satirlar if aranan <= kelimeler(s["ad"])]
    if iceren:
        return min(iceren, key=lambda s: (len(kelimeler(s["ad"]) - aranan), s["siralama"])), "yaklasik"
    return None, None


async def sayfayi_getir(slug: str):
    simdi = time.time()
    onbellekte = _SAYFA_ONBELLEK.get(slug)
    if onbellekte and simdi - onbellekte[0] < SAYFA_ONBELLEK_SURESI:
        return onbellekte[1], 200, None
    url = f"https://miletakademi.net/{slug}-taban-puanlari"
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers=TARAYICI_BASLIKLARI) as client:
            r = await client.get(url)
        if r.status_code == 200:
            _SAYFA_ONBELLEK[slug] = (simdi, r.text)
            return r.text, 200, None
        return None, r.status_code, f"HTTP {r.status_code}"
    except Exception as e:
        return None, None, f"{type(e).__name__}: {e}"


async def hedef_bilgisi_bul(universite: str, bolum: str) -> dict:
    """Bölümün sayfasından üniversitenin başarı sırasını bulur, tahmini nete çevirir."""
    slug = slug_yap(bolum)
    html, durum, hata = await sayfayi_getir(slug)
    ayrinti = {"sayfa": f"https://miletakademi.net/{slug}-taban-puanlari", "http_durumu": durum, "hata": hata}
    yedek = {"bulundu": False, "hedef_siralama": 0, "hedef_net": VARSAYILAN_HEDEF_NET,
             "kaynak": "varsayilan", "ayrinti": ayrinti}
    if not html:
        return yedek

    satirlar = satirlari_ayikla(html)
    ayrinti["okunan_satir_sayisi"] = len(satirlar)
    if not satirlar:
        ayrinti["sayfa_basi"] = BeautifulSoup(html, "html.parser").get_text(" ", strip=True)[:300]
        return yedek

    secilen, tur = en_iyi_eslesme(satirlar, universite)
    if not secilen:
        ayrinti["ilk_uc_satir"] = satirlar[:3]
        ayrinti["not"] = "Bu bölüm sayfasında üniversite adı eşleşmedi."
        return yedek

    ayrinti["eslesen_ad"] = secilen["ad"]
    ayrinti["eslesme_turu"] = tur
    return {
        "bulundu": True,
        "hedef_siralama": secilen["siralama"],
        "hedef_net": siralamadan_net_tahmini(secilen["siralama"]),
        "kaynak": f"miletakademi.net | {secilen['ad']} | sıra {secilen['siralama']} | tahmini net",
        "ayrinti": ayrinti,
    }


# ---------------------------------------------------------------------
# ENDPOINT'LER
# ---------------------------------------------------------------------
@app.post("/profil")
async def profil_olustur(p: ProfilOlustur):
    if not supabase:
        raise HTTPException(500, "Supabase bağlantısı yapılandırılmamış.")

    hedef = await hedef_bilgisi_bul(p.universite, p.bolum)

    hedef_net = hedef["hedef_net"]
    kaynak = hedef["kaynak"]
    if p.hedef_net_elle and p.hedef_net_elle > 0:
        hedef_net = round(p.hedef_net_elle, 1)
        kaynak = "kullanici girdi"

    kayit = {
        "kullanici_id": p.kullanici_id,
        "universite": p.universite,
        "bolum": p.bolum,
        "hedef_siralama": hedef.get("hedef_siralama", 0),
        "hedef_net": hedef_net,
        "aktif_gunler": p.aktif_gunler,
        "veri_kaynagi": kaynak,
        "veri_bulundu": hedef["bulundu"] or kaynak == "kullanici girdi",
    }
    supabase.table("profile").upsert(kayit, on_conflict="kullanici_id").execute()
    return kayit


@app.get("/hedef-ara")
async def hedef_ara(universite: str, bolum: str):
    """Profil kaydetmeden, aramanın ne bulduğunu gösterir (test için)."""
    return await hedef_bilgisi_bul(universite, bolum)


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
