"""
Potrošnja aplikacije: koliko je ovaj mjesec potrošeno Firestorea, R2 pohrane i Rendera, da te ne iznenadi
(kao jednom 5 GB prometa na Renderu). Vidi ga samo vlasnik (isti Firebase token kao ostale admin rute).

Svaki dio je neovisan; ako jedan ne radi, ostali se i dalje prikazuju, a greška kaže što treba postaviti.

  * R2:        točno, zbroj veličina svih datoteka u bucketu (isti izvor kao kartica u Galerijama).
  * Firestore: Google Cloud Monitoring (broj čitanja / pisanja / brisanja). Treba da račun iz
               serviceAccountKey.json ima ulogu "Monitoring Viewer" (roles/monitoring.viewer) i da je
               uključen "Cloud Monitoring API". Kvote su dnevne (besplatni plan): 50 000 / 20 000 / 20 000.
  * Render:    Render API "bandwidth" po servisu. Treba env RENDER_API_KEY i RENDER_SERVICE_IDS
               (id-evi svih servisa na računu, odvojeni zarezom: srv-...). Zbraja se, pa je to procjena.
               Sati rada i "included usage" Render ne daje kroz API, to se vidi samo na njihovoj stranici.
"""
import os
import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Header, HTTPException

KVOTE_FIRESTORE_DNEVNO = {"citanja": 50000, "pisanja": 20000, "brisanja": 20000}
METRIKE_FIRESTORE = {
    "citanja": ["firestore.googleapis.com/document/read_count", "firestore.googleapis.com/document/read_ops_count"],
    "pisanja": ["firestore.googleapis.com/document/write_count", "firestore.googleapis.com/document/write_ops_count"],
    "brisanja": ["firestore.googleapis.com/document/delete_count", "firestore.googleapis.com/document/delete_ops_count"],
}
R2_BESPLATNO_GB = 10
RENDER_BESPLATNO_GB = 5
PAMTI_S = 300  # rezultat se 5 min pamti da se ne troše pozivi prema Googleu i Renderu

MONITORING_URL = "https://monitoring.googleapis.com/v3/projects/{projekt}/timeSeries"
MONITORING_OPSEG = "https://www.googleapis.com/auth/monitoring.read"
RENDER_URL = "https://api.render.com/v1/metrics/bandwidth"


def iso(d: datetime) -> str:
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def zbroji_tocke(odgovor: dict) -> int:
    """Zbroj svih točaka (int64Value) iz odgovora Cloud Monitoringa."""
    ukupno = 0
    for serija in (odgovor or {}).get("timeSeries", []):
        for tocka in serija.get("points", []):
            v = tocka.get("value", {})
            ukupno += int(v.get("int64Value") or v.get("doubleValue") or 0)
    return ukupno


def zbroji_render(odgovor) -> float:
    """Zbroj svih vrijednosti (GB) iz odgovora Render API-ja (lista serija)."""
    ukupno = 0.0
    for serija in odgovor if isinstance(odgovor, list) else []:
        for v in serija.get("values", []):
            try:
                ukupno += float(v.get("value") or 0)
            except (TypeError, ValueError):
                continue
    return ukupno


def razina(udio: float) -> str:
    return "kriticno" if udio >= 0.85 else ("pazi" if udio >= 0.6 else "uredu")


def napravi_router(provjeri_admina, putanja_kljuca: str, pohrana_tvornica=None, firestore_dohvati=None, render_dohvati=None, sada=None):
    """
    firestore_dohvati(metrika, od, do) -> dict (odgovor Monitoringa); render_dohvati(od, do, servisi) -> list.
    Zadano koriste prave pozive; u testovima se zamjenjuju lažnima.
    """
    router = APIRouter()
    spremljeno = {"t": 0, "podaci": None}
    ssesija = {"s": None, "projekt": None}
    trenutno = sada or (lambda: datetime.now(timezone.utc))

    def monitoring_sesija():
        if ssesija["s"] is None:
            from google.auth.transport.requests import AuthorizedSession
            from google.oauth2 import service_account

            kredencijali = service_account.Credentials.from_service_account_file(putanja_kljuca, scopes=[MONITORING_OPSEG])
            ssesija["s"] = AuthorizedSession(kredencijali)
            ssesija["projekt"] = kredencijali.project_id
        return ssesija["s"], ssesija["projekt"]

    def zadano_firestore(metrika, od, do):
        sesija, projekt = monitoring_sesija()
        odgovor = sesija.get(
            MONITORING_URL.format(projekt=projekt),
            params={
                "filter": f'metric.type = "{metrika}"',
                "interval.startTime": iso(od), "interval.endTime": iso(do),
                "aggregation.alignmentPeriod": "86400s",
                "aggregation.perSeriesAligner": "ALIGN_SUM",
                "aggregation.crossSeriesReducer": "REDUCE_SUM",
                "view": "FULL",
            },
            timeout=20,
        )
        if odgovor.status_code != 200:
            try:
                poruka = odgovor.json().get("error", {}).get("message", "")
            except Exception:  # noqa: BLE001
                poruka = ""
            raise RuntimeError(f"{odgovor.status_code}: {poruka}")
        return odgovor.json()

    def zadano_render(od, do, servisi):
        import requests

        kljuc = os.getenv("RENDER_API_KEY", "").strip()
        odgovori = []
        for servis in servisi:
            r = requests.get(RENDER_URL, params={"startTime": iso(od), "endTime": iso(do), "resource": servis},
                             headers={"Authorization": f"Bearer {kljuc}", "Accept": "application/json"}, timeout=20)
            if r.status_code != 200:
                raise RuntimeError(f"{r.status_code}: {r.text[:120]}")
            odgovori.extend(r.json() if isinstance(r.json(), list) else [])
        return odgovori

    dohvati_fs = firestore_dohvati or zadano_firestore
    dohvati_render = render_dohvati or zadano_render

    # ------------------------------------------------------------ dijelovi
    def dio_r2() -> dict:
        try:
            p = pohrana_tvornica() if pohrana_tvornica else None
            if p is None:
                return {"postavljeno": False, "greska": "R2 nije postavljen na serveru."}
            z = p.zauzece()
            return {"postavljeno": True, "bajtova": z["bajtova"], "objekata": z["objekata"], "potpuno": z.get("potpuno", True),
                    "besplatnoGB": R2_BESPLATNO_GB}
        except Exception as e:  # noqa: BLE001
            return {"postavljeno": True, "greska": f"Zauzeće se ne može izračunati ({type(e).__name__})."}

    def dio_firestore(sada_) -> dict:
        if not putanja_kljuca or not os.path.isfile(putanja_kljuca) and firestore_dohvati is None:
            return {"postavljeno": False, "greska": "Nema Firebase ključa na serveru."}
        mjesec_od = sada_.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        zadnja_od = sada_ - timedelta(hours=24)
        mjesec, zadnja24 = {}, {}
        try:
            for naziv, metrike in METRIKE_FIRESTORE.items():
                m_ukupno = z_ukupno = 0
                for metrika in metrike:
                    odgovor_mjesec = dohvati_fs(metrika, mjesec_od, sada_)
                    if odgovor_mjesec.get("timeSeries"):
                        m_ukupno = zbroji_tocke(odgovor_mjesec)
                        z_ukupno = zbroji_tocke(dohvati_fs(metrika, zadnja_od, sada_))
                        break
                mjesec[naziv], zadnja24[naziv] = m_ukupno, z_ukupno
        except Exception as e:  # noqa: BLE001
            poruka = str(e)
            savjet = ""
            if poruka.startswith("403") or "PERMISSION" in poruka.upper():
                savjet = ("Račun iz serviceAccountKey.json nema pristup Monitoringu. U Google Cloud Console: IAM, daj tom računu ulogu "
                          "'Monitoring Viewer' i uključi 'Cloud Monitoring API'.")
            elif poruka.startswith("401"):
                savjet = "Ključ nije prihvaćen. Provjeri serviceAccountKey.json na Renderu."
            return {"postavljeno": True, "greska": savjet or f"Google nije vratio podatke ({poruka[:140]}).", "savjet": bool(savjet)}
        return {"postavljeno": True, "kvote": KVOTE_FIRESTORE_DNEVNO, "zadnja24h": zadnja24, "mjesec": mjesec}

    def dio_render(sada_) -> dict:
        kljuc = os.getenv("RENDER_API_KEY", "").strip()
        servisi = [s.strip() for s in os.getenv("RENDER_SERVICE_IDS", "").split(",") if s.strip()]
        if not kljuc or not servisi:
            return {"postavljeno": False, "greska": "Nije povezano. Na Renderu dodaj RENDER_API_KEY i RENDER_SERVICE_IDS."}
        try:
            od = sada_.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            gb = zbroji_render(dohvati_render(od, sada_, servisi))
            return {"postavljeno": True, "gb": round(gb, 3), "besplatnoGB": RENDER_BESPLATNO_GB}
        except Exception as e:  # noqa: BLE001
            return {"postavljeno": True, "greska": f"Render nije vratio podatke ({str(e)[:120]})."}

    # ------------------------------------------------------------ ruta
    @router.get("/status/potrosnja")
    def potrosnja(osvjezi: bool = False, authorization: str | None = Header(default=None)):
        provjeri_admina(authorization)
        t = time.time()
        if spremljeno["podaci"] and t - spremljeno["t"] < (20 if osvjezi else PAMTI_S):
            return spremljeno["podaci"]
        sada_ = trenutno()
        podaci = {"izracunato": iso(sada_), "r2": dio_r2(), "firestore": dio_firestore(sada_), "render": dio_render(sada_)}
        spremljeno["t"], spremljeno["podaci"] = t, podaci
        return podaci

    return router
