"""Turnir: uvoz rasporeda utakmica sa stranice turnira (mnklapovci.hr) za stranicu Turnir u aplikaciji.

Preglednik ne može izravno čitati tuđu stranicu (CORS), pa backend dohvati raspored za jedan dan i vrati
čiste podatke. Adresa je fiksna (samo mnklapovci.hr), a datum se provjerava, pa se ruta ne može iskoristiti
za dohvaćanje drugih stranica.
"""

import html
import re

import requests
from fastapi import APIRouter, Header, HTTPException

IZVOR = "https://mnklapovci.hr/raspored.php"
_DATUM = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_UTAKMICA = re.compile(r'<details class="fixture[^"]*"\s+data-match-id="(\d+)">(.*?)</details>', re.S)
_VRIJEME = re.compile(r'class="fx-time">\s*(\d{1,2}:\d{2})')
_PAR = re.compile(r'class="fx-pair">(.*?)<small>(.*?)</small>', re.S)
_EKIPA = re.compile(r'<a href="/ekipa\.php\?id=(\d+)">(.*?)</a>', re.S)
_DETALJ = re.compile(r'class="fx-detail">\s*<small>(.*?)</small>', re.S)
_DAN = re.compile(r'raspored\.php\?date=(\d{4}-\d{2}-\d{2})')


def _cisto(t: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", t or ""))).strip()


def procitaj_raspored(stranica: str) -> dict:
    """Iz HTML-a stranice rasporeda izvuče dane turnira i utakmice odabranog dana."""
    dani = sorted(set(_DAN.findall(stranica)))
    utakmice = []
    for izvor_id, blok in _UTAKMICA.findall(stranica):
        vrijeme = _VRIJEME.search(blok)
        ekipe = [_cisto(n) for _, n in _EKIPA.findall(blok)]
        par = _PAR.search(blok)
        kategorija = _cisto(par.group(2)) if par else ""
        if len(ekipe) < 2 and par:
            # rezerva: bez poveznica na ekipe, razdvoji "A – B" (ime ekipe može i samo imati crticu)
            dijelovi = _cisto(par.group(1)).rsplit(" – ", 1)
            ekipe = dijelovi if len(dijelovi) == 2 else [dijelovi[0], ""]
        detalj = _DETALJ.search(blok)
        teren = ""
        if detalj:
            dijelovi = [d.strip() for d in _cisto(detalj.group(1)).split("·")]
            if len(dijelovi) >= 3:
                teren = dijelovi[-1]
        utakmice.append({
            "izvorId": izvor_id,
            "vrijeme": vrijeme.group(1).zfill(5) if vrijeme else "",
            "ekipaA": ekipe[0] if ekipe else "",
            "ekipaB": ekipe[1] if len(ekipe) > 1 else "",
            "kategorija": kategorija,
            "teren": teren,
        })
    return {"dani": dani, "utakmice": utakmice}


def napravi_router(provjeri_admina) -> APIRouter:
    router = APIRouter(prefix="/turnir")

    @router.get("/raspored")
    def raspored(datum: str, authorization: str | None = Header(default=None)):
        provjeri_admina(authorization)
        if not _DATUM.match(datum or ""):
            raise HTTPException(status_code=400, detail="Neispravan datum.")
        try:
            odgovor = requests.get(IZVOR, params={"date": datum}, timeout=20,
                                   headers={"User-Agent": "Mozilla/5.0 (raspored za fotografa)"})
            odgovor.raise_for_status()
            odgovor.encoding = "utf-8"  # stranica je u UTF-8 (š, č, ž...)
        except requests.RequestException as e:
            raise HTTPException(status_code=502, detail=f"Stranica turnira se ne može otvoriti: {e}")
        podaci = procitaj_raspored(odgovor.text)
        podaci["datum"] = datum
        return podaci

    return router
