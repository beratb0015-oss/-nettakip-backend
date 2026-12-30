"""
NET TAKİP - Bulut yedek sunucusu (FastAPI + Supabase)
Netler telefonda tutulur; bu sunucu yalnızca yedeğini saklar.

Render "Environment":
    SUPABASE_URL = https://xxxx.supabase.co
    SUPABASE_KEY = sb_secret_...   (gizli anahtar, uygulamaya ASLA konmaz)
"""
import json
import os
from datetime import datetime, timezone
from uuid import UUID

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

app = FastAPI(title="Net Takip API")

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().strip("\"'").rstrip("/")
if SUPABASE_URL.endswith("/rest/v1"):
    SUPABASE_URL = SUPABASE_URL[: -len("/rest/v1")]
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "").strip().strip("\"'")


class Yedek(BaseModel):
    kullanici_id: UUID
    universite: str = ""
    bolum: str = ""
    durum: dict


async def supabase(method: str, **kw):
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise HTTPException(500, "Supabase ayarlanmamış.")
    basliklar = {"apikey": SUPABASE_KEY}
    if SUPABASE_KEY.startswith("eyJ"):  # eski tip anahtar
        basliklar["Authorization"] = f"Bearer {SUPABASE_KEY}"
    basliklar.update(kw.pop("headers", {}))
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.request(method, f"{SUPABASE_URL}/rest/v1/yedek", headers=basliklar, **kw)
    except httpx.HTTPError as e:
        print("Supabase baglanti hatasi:", type(e).__name__)
        raise HTTPException(502, "Veritabanına ulaşılamadı.")
    if r.status_code >= 300:
        print("Supabase hatasi:", r.status_code, r.text[:300])  # yalnızca Render loguna
        raise HTTPException(502, "Veritabanı hatası.")
    return r


@app.get("/")
def kok():
    return {"durum": "calisiyor", "surum": 2}


@app.post("/yedek")
async def yedek_kaydet(y: Yedek):
    if len(json.dumps(y.durum)) > 500_000:
        raise HTTPException(413, "Yedek çok büyük.")
    await supabase(
        "POST",
        params={"on_conflict": "kullanici_id"},
        headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
        json={"kullanici_id": str(y.kullanici_id), "universite": y.universite[:200],
              "bolum": y.bolum[:200], "durum": y.durum,
              "guncellendi": datetime.now(timezone.utc).isoformat()},
    )
    return {"basarili": True}


@app.get("/yedek/{kullanici_id}")
async def yedek_getir(kullanici_id: UUID):
    r = await supabase("GET", params={"kullanici_id": f"eq.{kullanici_id}", "select": "durum"})
    if not r.json():
        raise HTTPException(404, "Yedek bulunamadı.")
    return r.json()[0]["durum"]
