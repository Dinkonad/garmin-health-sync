#!/usr/bin/env python3
"""
Mali web backend oko garmin_sync.py - prima zahtjev s weba (Zdravlje stranica u
nagy_app), povuce svjeze podatke s Garmina i upise ih u Firestore (istu bazu koju
koristi Vue aplikacija).

Pokretanje lokalno:
    uvicorn garmin_backend:app --reload --port 8000

Deploy: Render.com (Web Service), start command:
    uvicorn garmin_backend:app --host 0.0.0.0 --port $PORT

Potrebne env varijable (postavi ih u Render dashboardu, NIKAD u git):
  GARMIN_EMAIL, GARMIN_PASSWORD   - isto kao za garmin_sync.py
  FIREBASE_CREDENTIALS_PATH       - putanja do service account JSON kljuca
                                     (lokalno: ./serviceAccountKey.json,
                                      na Renderu: putanja do "Secret File")
"""
import base64
import hashlib
import json
import os
import sqlite3
import time
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from zoneinfo import ZoneInfo

import firebase_admin
import recurring_ical_events
import requests
import webauthn
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from firebase_admin import auth as fb_auth
from firebase_admin import credentials, firestore
from icalendar import Calendar
from pywebpush import WebPushException, webpush
from webauthn.helpers import (
    parse_authentication_credential_json,
    parse_registration_credential_json,
)
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from garmin_sync import DB_PATH, init_db, login, sync_activities, sync_day
from youtube_sync import napravi_router as napravi_youtube_router
from linkovi_spremi import napravi_router as napravi_linkovi_router
from widget import napravi_router as napravi_widget_router
from turnir import napravi_router as napravi_turnir_router
from galerije import napravi_pohranu
from galerije import napravi_router as napravi_galerije_router
from potrosnja import napravi_router as napravi_potrosnja_router
from garmin_rute import napravi_zapis, je_ruta_tip, MIN_UDALJENOST_M

BASE_DIR = Path(__file__).resolve().parent
ADMIN_EMAIL = "naddinko@gmail.com"          # vlasnik: smije sve (Face ID, VAPID)
SURADNICI_EMAILI = {"nagyphoto7@gmail.com"}   # smiju samo u galerije i spremati linkove (isto u Vue appu: config/admin.js i firestore.rules)
WEBAUTHN_RP_ID = os.getenv("WEBAUTHN_RP_ID", "nagyphotos.netlify.app")
WEBAUTHN_RP_NAME = "Nagy Photos"

FIREBASE_CREDENTIALS_PATH = os.getenv("FIREBASE_CREDENTIALS_PATH", str(BASE_DIR / "serviceAccountKey.json"))
VAPID_PRIVATE_KEY_PATH = os.getenv("VAPID_PRIVATE_KEY_PATH", str(BASE_DIR / "vapid_private.pem"))
VAPID_SUBJECT = os.getenv("VAPID_SUBJECT", f"mailto:{ADMIN_EMAIL}")
CRON_SECRET = os.getenv("CRON_SECRET", "")
ICLOUD_KALENDARI = json.loads(os.getenv("ICLOUD_KALENDARI", "{}"))
VREME_LAT = os.getenv("VREME_LAT", "44.8666")
VREME_LON = os.getenv("VREME_LON", "13.8496")

cred = credentials.Certificate(FIREBASE_CREDENTIALS_PATH)
firebase_admin.initialize_app(cred)
db_fs = firestore.client()

app = FastAPI(title="Garmin -> Firestore sync")

DOZVOLJENI_ORIGINI = [
    "http://localhost:5173",
    "http://localhost:5174",
    "http://localhost:5175",
    "http://localhost:5176",
    "https://nagyphotos.netlify.app",
]
# adresa(e) klijentske galerije (zasebna stranica), zarezom odvojeno, npr. https://galerija-nagy.netlify.app
DOZVOLJENI_ORIGINI += [o.strip().rstrip("/") for o in os.getenv("GALERIJA_ORIGINI", "").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=DOZVOLJENI_ORIGINI,
    # Vite dev server mijenja port kad je prethodni zauzet (5173, 5174, ...) -
    # umjesto nabrajanja svakog, dopusti bilo koji localhost port za dev.
    allow_origin_regex=r"http://localhost:\d+",
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


def _dekodiraj_token(authorization: str | None) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Nedostaje Authorization token.")
    token = authorization.split(" ", 1)[1]
    try:
        decoded = fb_auth.verify_id_token(token)
    except Exception:
        raise HTTPException(status_code=401, detail="Neispravan ili istekao token.")
    return decoded


def _je_vlasnik(decoded: dict) -> bool:
    # prijava lozinkom/Googleom nosi email; Face ID prijava nosi oznaku "vlasnik" koju backend upisuje
    # u prilagođeni token SAMO nakon uspješne provjere uređaja (običan korisnik je ne može dobiti)
    return str(decoded.get("email") or "").lower() == ADMIN_EMAIL or decoded.get("vlasnik") is True


def provjeri_admina(authorization: str | None):
    """Samo vlasnik (sve rute osim galerija)."""
    if not _je_vlasnik(_dekodiraj_token(authorization)):
        raise HTTPException(status_code=403, detail="Nemaš pristup.")


def provjeri_galerije(authorization: str | None):
    """Galerije i spremanje linkova: vlasnik ili suradnik."""
    decoded = _dekodiraj_token(authorization)
    if not _je_vlasnik(decoded) and str(decoded.get("email") or "").lower() not in SURADNICI_EMAILI:
        raise HTTPException(status_code=403, detail="Nemaš pristup.")


# YouTube pregledi (Google OAuth + sinkronizacija u Firestore) - vidi youtube_sync.py
app.include_router(napravi_youtube_router(db_fs, provjeri_admina, CRON_SECRET, posalji_push=lambda n, t: posalji_push_svima(n, t)))

# Linkovi: spremanje videa s Instagrama/Facebooka/TikToka... jednim dodirom (iOS Prečac) - vidi linkovi_spremi.py
app.include_router(napravi_linkovi_router(db_fs, provjeri_admina, provjeri_galerije))  # suradnik smije spremati linkove

# iPhone widget (Claude aplikacija): sažetak zarade na tajnoj adresi - vidi widget.py
app.include_router(napravi_widget_router(db_fs, provjeri_admina, CRON_SECRET))

# Turnir: uvoz rasporeda utakmica sa stranice turnira - vidi turnir.py
app.include_router(napravi_turnir_router(provjeri_admina))

# Galerije za klijente (privatni R2 + javni linkovi po tokenu) - vidi galerije.py
app.include_router(napravi_galerije_router(db_fs, provjeri_galerije))

# Potrošnja aplikacije (Firestore, R2, Render) za pregled na dashboardu - vidi potrosnja.py
app.include_router(napravi_potrosnja_router(provjeri_admina, FIREBASE_CREDENTIALS_PATH, pohrana_tvornica=napravi_pohranu))


def posalji_dan_u_firestore(conn, dan: str):
    """Pošalje jedan dan iz SQLite u Firestore odmah - tako se napredak sprema
    postupno, čak i ako dugo povlačenje povijesti negdje usput zapne."""
    cur = conn.execute("SELECT * FROM daily WHERE day = ?", (dan,))
    cols = [c[0] for c in cur.description]
    row = cur.fetchone()
    if not row:
        return False
    podaci = dict(zip(cols, row))
    podaci.pop("day")
    podaci["dan"] = dan
    podaci["azurirano"] = firestore.SERVER_TIMESTAMP
    db_fs.collection("zdravlje-dani").document(dan).set(podaci, merge=True)
    return True


def posalji_aktivnosti_u_firestore(conn, start: date, end: date):
    cur = conn.execute(
        "SELECT * FROM activities WHERE start_time >= ? AND start_time < ? ORDER BY start_time",
        (start.isoformat(), (end + timedelta(days=1)).isoformat()),
    )
    cols = [c[0] for c in cur.description]
    broj = 0
    for row in cur.fetchall():
        podaci = dict(zip(cols, row))
        activity_id = podaci.pop("activity_id")
        podaci.pop("json", None)  # prevelik/nepotreban u Firestoreu
        podaci["azurirano"] = firestore.SERVER_TIMESTAMP
        db_fs.collection("zdravlje-aktivnosti").document(str(activity_id)).set(podaci, merge=True)
        broj += 1
    return broj


# ==================== GPS RUTE (Zdravlje > Rute) ====================
# Za svaku aktivnost hodanja/trčanja povuče se GPS ruta s Garmin Connecta, pojednostavi i spremi u
# Firestore "zdravlje-rute/{activity_id}" (vidi garmin_rute.py). Rute se spremaju CIJELE; ako ikad poželiš
# odsjeći početak i kraj (privatnost pri dijeljenju ekrana), postavi ZDRAVLJE_RUTE_ODSIJECI_METARA=200.
# Aktivnosti bez GPS-a dobiju bezRute=True da se ne traže iznova.
RUTE_ODSIJECI_METARA = int(os.getenv("ZDRAVLJE_RUTE_ODSIJECI_METARA", "0"))


def povuci_rute(api, max_novih: int | None = None, od: str | None = None, do: str | None = None) -> dict:
    """Povuče rute za aktivnosti u Firestoreu koje ih još nemaju. Vraća {povuceno, preostalo, greske}."""
    upit = db_fs.collection("zdravlje-aktivnosti")
    if od:
        upit = upit.where("start_time", ">=", od)
    if do:
        upit = upit.where("start_time", "<", do)

    imaju = {d.id for d in db_fs.collection("zdravlje-rute").select([]).stream()}
    kandidati = []
    for d in upit.stream():
        a = d.to_dict() or {}
        if d.id in imaju or not je_ruta_tip(a.get("type")) or (a.get("distance_m") or 0) < MIN_UDALJENOST_M:
            continue
        kandidati.append((a.get("start_time") or "", d.id, a))
    kandidati.sort(reverse=True)  # najnovije prve

    povuceno = greske = zaredom = 0
    for _, activity_id, a in kandidati:
        if max_novih is not None and povuceno >= max_novih:
            break
        try:
            detalji = api.get_activity_details(int(activity_id), maxchart=1, maxpoly=1500)
            zapis = napravi_zapis(detalji, a, RUTE_ODSIJECI_METARA)
            zapis["azurirano"] = firestore.SERVER_TIMESTAMP
            db_fs.collection("zdravlje-rute").document(activity_id).set(zapis)
            povuceno += 1
            zaredom = 0
        except Exception as e:  # noqa: BLE001
            greske += 1
            zaredom += 1
            print(f"Ruta {activity_id} nije povučena: {e}")
            if zaredom >= 3:  # vjerojatno ograničenje Garmina - prekini, nastavit će se kasnije
                break
        time.sleep(1)

    return {"povuceno": povuceno, "preostalo": max(0, len(kandidati) - povuceno), "greske": greske}


def obavi_povlacenje_ruta():
    meta_ref = db_fs.collection("zdravlje-meta").document("rute")
    meta_ref.set({"uTijeku": True, "pocetak": firestore.SERVER_TIMESTAMP, "povuceno": 0, "greska": firestore.DELETE_FIELD}, merge=True)
    ukupno = 0
    preostalo = None
    try:
        api = login()
        while True:
            rez = povuci_rute(api, max_novih=25)
            ukupno += rez["povuceno"]
            preostalo = rez["preostalo"]
            meta_ref.set({"povuceno": ukupno, "preostalo": preostalo}, merge=True)
            if rez["povuceno"] == 0 or preostalo == 0:
                break
        meta_ref.set({"uTijeku": False, "vrijeme": firestore.SERVER_TIMESTAMP, "povuceno": ukupno, "preostalo": preostalo}, merge=True)
        if preostalo:
            meta_ref.set({"greska": f"Preostalo je još {preostalo} ruta (Garmin je privremeno odbio zahtjeve) - pokušaj ponovno za nekoliko minuta."}, merge=True)
    except Exception as e:  # noqa: BLE001
        meta_ref.set({"uTijeku": False, "greska": str(e), "vrijeme": firestore.SERVER_TIMESTAMP, "povuceno": ukupno}, merge=True)


def obavi_sync(start: date, end: date):
    meta_ref = db_fs.collection("zdravlje-meta").document("zadnji-sync")
    meta_ref.set({
        "uTijeku": True,
        "pocetak": firestore.SERVER_TIMESTAMP,
        "od": start.isoformat(),
        "do": end.isoformat(),
    }, merge=True)

    conn = sqlite3.connect(DB_PATH)
    init_db(conn)
    broj = 0
    broj_aktivnosti = 0

    try:
        api = login()

        pocetak_komada = start
        day = start
        while day <= end:
            sync_day(api, conn, day)
            if posalji_dan_u_firestore(conn, day.isoformat()):
                broj += 1
            day += timedelta(days=1)
            time.sleep(1)

            # aktivnosti se salju u komadima od ~30 dana tijekom sinkronizacije (ne tek
            # na kraju) - tako da duga povlacenja povijesti ne izgube sve ako se negdje
            # prekinu (npr. Render ugasi pozadinski proces usred posla)
            kraj_komada = min(day - timedelta(days=1), end)
            if (kraj_komada - pocetak_komada).days >= 29 or day > end:
                sync_activities(api, conn, pocetak_komada, kraj_komada)
                broj_aktivnosti += posalji_aktivnosti_u_firestore(conn, pocetak_komada, kraj_komada)
                try:
                    povuci_rute(api, max_novih=40, od=pocetak_komada.isoformat(), do=(kraj_komada + timedelta(days=1)).isoformat())
                except Exception as e:  # noqa: BLE001
                    print(f"Povlačenje ruta nije uspjelo (sync nastavlja): {e}")
                pocetak_komada = day
                meta_ref.set({"dana": broj, "aktivnosti": broj_aktivnosti}, merge=True)

        meta_ref.set({
            "vrijeme": firestore.SERVER_TIMESTAMP,
            "dana": broj,
            "aktivnosti": broj_aktivnosti,
            "uTijeku": False,
            "greska": firestore.DELETE_FIELD,
        }, merge=True)
    except Exception as e:
        # Bilo koja greška usred sinkronizacije (mreža, Garmin API, itd.) - uvijek
        # resetiraj "uTijeku" da se status ne zaglavi zauvijek.
        meta_ref.set({
            "uTijeku": False,
            "greska": str(e),
            "vrijeme": firestore.SERVER_TIMESTAMP,
            "dana": broj,
            "aktivnosti": broj_aktivnosti,
        }, merge=True)
    finally:
        conn.close()


@app.get("/health")
def health():
    return {"ok": True}


@app.post("/sync")
def sync(background_tasks: BackgroundTasks, days: int = 3, since: str | None = None,
          authorization: str | None = Header(default=None)):
    provjeri_admina(authorization)

    end = date.today()
    start = date.fromisoformat(since) if since else end - timedelta(days=max(days, 1) - 1)
    if start > end:
        raise HTTPException(status_code=400, detail="'since' mora biti prije danas.")

    background_tasks.add_task(obavi_sync, start, end)

    return {"ok": True, "pokrenuto": True, "od": start.isoformat(), "do": end.isoformat()}


@app.post("/zdravlje/rute/povuci")
def zdravlje_rute_povuci(background_tasks: BackgroundTasks, authorization: str | None = Header(default=None)):
    """Povuče GPS rute za sve aktivnosti koje ih još nemaju (jednom, za staru povijest)."""
    provjeri_admina(authorization)
    meta = db_fs.collection("zdravlje-meta").document("rute").get().to_dict() or {}
    if meta.get("uTijeku"):
        raise HTTPException(status_code=409, detail="Povlačenje ruta je već u tijeku.")
    background_tasks.add_task(obavi_povlacenje_ruta)
    return {"ok": True, "pokrenuto": True}


@app.post("/zdravlje/rute/reset")
def zdravlje_rute_reset(authorization: str | None = Header(default=None)):
    """Izlaz iz nužde ako je status ostao na 'u tijeku' (npr. Render je ugasio proces usred posla)."""
    provjeri_admina(authorization)
    db_fs.collection("zdravlje-meta").document("rute").set({"uTijeku": False, "greska": "Ručno resetirano."}, merge=True)
    return {"ok": True}


@app.post("/sync/reset")
def sync_reset(authorization: str | None = Header(default=None)):
    """Ručni izlaz iz nužde ako je status ostao zaglavljen na 'u tijeku' - npr.
    zato što je Render ugasio proces (redeploy) usred sinkronizacije."""
    provjeri_admina(authorization)
    db_fs.collection("zdravlje-meta").document("zadnji-sync").set(
        {"uTijeku": False, "greska": "Ručno resetirano."}, merge=True
    )
    return {"ok": True}


# ==================== FACE ID (WebAuthn) ====================
# Prava WebAuthn registracija/prijava - backend čuva javni ključ svakog uređaja i
# provjerava kriptografski potpis, baš kao svaka ozbiljna "Prijavi se Face ID-om"
# mogućnost. Nakon uspješne potvrde izdaje se prava Firebase prijava (custom token).

def b64url_decode(s: str) -> bytes:
    dopuna = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + dopuna)


def b64url_encode(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def spremi_izazov(challenge: bytes):
    db_fs.collection("security").document("faceid-izazov").set({
        "izazov": b64url_encode(challenge),
        "vrijeme": firestore.SERVER_TIMESTAMP,
    })


def dohvati_izazov() -> bytes:
    snap = db_fs.collection("security").document("faceid-izazov").get()
    if not snap.exists:
        raise HTTPException(status_code=400, detail="Nema aktivnog izazova - pokušaj ponovno.")
    return b64url_decode(snap.to_dict()["izazov"])


def dohvati_credentiale() -> list:
    snap = db_fs.collection("security").document("webauthn-credentials").get()
    return (snap.to_dict() or {}).get("credentials", []) if snap.exists else []


@app.get("/faceid/register-options")
def faceid_register_options(authorization: str | None = Header(default=None)):
    provjeri_admina(authorization)
    user = fb_auth.get_user_by_email(ADMIN_EMAIL)
    postojeci = dohvati_credentiale()

    opcije = webauthn.generate_registration_options(
        rp_id=WEBAUTHN_RP_ID,
        rp_name=WEBAUTHN_RP_NAME,
        user_name=ADMIN_EMAIL,
        user_id=user.uid.encode(),
        exclude_credentials=[
            PublicKeyCredentialDescriptor(id=b64url_decode(c["id"])) for c in postojeci
        ],
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
    )
    spremi_izazov(opcije.challenge)
    return json.loads(webauthn.options_to_json(opcije))


@app.post("/faceid/register-verify")
async def faceid_register_verify(request: Request, authorization: str | None = Header(default=None)):
    provjeri_admina(authorization)
    tijelo = await request.json()
    expected_challenge = dohvati_izazov()

    try:
        credential = parse_registration_credential_json(tijelo["credential"])
        rezultat = webauthn.verify_registration_response(
            credential=credential,
            expected_challenge=expected_challenge,
            expected_rp_id=WEBAUTHN_RP_ID,
            expected_origin=DOZVOLJENI_ORIGINI,
        )
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Registracija nije uspjela: {e}")

    zapis = {
        "id": b64url_encode(rezultat.credential_id),
        "javniKljuc": b64url_encode(rezultat.credential_public_key),
        "brojPotpisa": rezultat.sign_count,
        "naziv": tijelo.get("naziv") or "Uređaj",
    }
    postojeci = dohvati_credentiale()
    postojeci.append(zapis)
    db_fs.collection("security").document("webauthn-credentials").set({"credentials": postojeci}, merge=True)

    return {"ok": True}


@app.get("/faceid/login-options")
def faceid_login_options():
    postojeci = dohvati_credentiale()
    if not postojeci:
        raise HTTPException(status_code=404, detail="Face ID nije registriran ni na jednom uređaju.")

    opcije = webauthn.generate_authentication_options(
        rp_id=WEBAUTHN_RP_ID,
        allow_credentials=[PublicKeyCredentialDescriptor(id=b64url_decode(c["id"])) for c in postojeci],
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    spremi_izazov(opcije.challenge)
    return json.loads(webauthn.options_to_json(opcije))


@app.post("/faceid/login-verify")
async def faceid_login_verify(request: Request):
    tijelo = await request.json()
    expected_challenge = dohvati_izazov()

    postojeci = dohvati_credentiale()
    poslani_id = tijelo["credential"]["id"]
    zapis = next((c for c in postojeci if c["id"] == poslani_id), None)
    if not zapis:
        raise HTTPException(status_code=401, detail="Nepoznat Face ID uređaj.")

    try:
        credential = parse_authentication_credential_json(tijelo["credential"])
        rezultat = webauthn.verify_authentication_response(
            credential=credential,
            expected_challenge=expected_challenge,
            expected_rp_id=WEBAUTHN_RP_ID,
            expected_origin=DOZVOLJENI_ORIGINI,
            credential_public_key=b64url_decode(zapis["javniKljuc"]),
            credential_current_sign_count=zapis.get("brojPotpisa", 0),
        )
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Face ID potvrda nije uspjela: {e}")

    azurirani = [
        {**c, "brojPotpisa": rezultat.new_sign_count} if c["id"] == poslani_id else c
        for c in postojeci
    ]
    db_fs.collection("security").document("webauthn-credentials").set({"credentials": azurirani})

    user = fb_auth.get_user_by_email(ADMIN_EMAIL)
    # "vlasnik": Firestore pravila i provjeri_admina po tome prepoznaju Face ID prijavu
    token = fb_auth.create_custom_token(user.uid, {"vlasnik": True})
    return {"token": token.decode() if isinstance(token, bytes) else token}


# ==================== PUSH NOTIFIKACIJE (Web Push) ====================
# Pretplate (po uređaju) sprema sam Vue app direktno u Firestore
# security/push-subscriptions (isti obrazac kao webauthn-credentials).
# Backend samo čita tu listu i šalje push preko standardnog, besplatnog
# Web Push protokola (VAPID) - bez ikakvog plaćenog servisa.

def dohvati_push_pretplate() -> list:
    snap = db_fs.collection("security").document("push-subscriptions").get()
    return (snap.to_dict() or {}).get("pretplate", []) if snap.exists else []


def ukloni_push_pretplatu(endpoint: str):
    trenutne = dohvati_push_pretplate()
    filtrirane = [p for p in trenutne if p.get("endpoint") != endpoint]
    db_fs.collection("security").document("push-subscriptions").set({"pretplate": filtrirane}, merge=True)


def posalji_push_svima(naslov: str, tijelo: str) -> int:
    if not Path(VAPID_PRIVATE_KEY_PATH).is_file():
        raise RuntimeError(
            f"VAPID privatni ključ nije pronađen na serveru (očekivana putanja: {VAPID_PRIVATE_KEY_PATH}). "
            "Provjeri Secret File i VAPID_PRIVATE_KEY_PATH na Renderu."
        )

    poslano = 0
    for pretplata in dohvati_push_pretplate():
        try:
            webpush(
                subscription_info=pretplata,
                data=json.dumps({"naslov": naslov, "tijelo": tijelo}),
                vapid_private_key=VAPID_PRIVATE_KEY_PATH,
                vapid_claims={"sub": VAPID_SUBJECT},
            )
            poslano += 1
        except WebPushException as e:
            status = getattr(e.response, "status_code", None)
            if status in (404, 410):
                ukloni_push_pretplatu(pretplata.get("endpoint"))
            else:
                print(f"Push greška: {e}")
        except Exception as e:
            print(f"Push greška (neočekivano): {e}")
    return poslano


@app.get("/push/provjeri-kilometrazu")
def provjeri_kilometrazu(x_cron_secret: str | None = Header(default=None)):
    """Poziva se jednom dnevno (GitHub Actions cron). Ako je blizu kraja mjeseca
    i još nema upisa kilometraže za tekući mjesec, pošalje podsjetnik."""
    if CRON_SECRET and x_cron_secret != CRON_SECRET:
        raise HTTPException(status_code=401, detail="Neispravna tajna.")

    danas = date.today()
    if danas.day < 27:
        return {"ok": True, "poslano": False, "razlog": "nije još 27. u mjesecu"}

    mjesec_str = f"{danas.year}-{danas.month:02d}"
    upisi = list(
        db_fs.collection("auto")
        .where("tip", "==", "ocitanje-km")
        .where("mjesec", "==", mjesec_str)
        .limit(1)
        .stream()
    )
    if upisi:
        return {"ok": True, "poslano": False, "razlog": "već upisano"}

    nazivi_mjeseci = [
        "siječanj", "veljača", "ožujak", "travanj", "svibanj", "lipanj",
        "srpanj", "kolovoz", "rujan", "listopad", "studeni", "prosinac",
    ]
    mjesec_citljivo = f"{nazivi_mjeseci[danas.month - 1]} {danas.year}"

    try:
        broj = posalji_push_svima(
            "Upiši kilometražu",
            f"Još nisi upisao stanje kilometara za {mjesec_citljivo}. Otvori Auto prije kraja mjeseca.",
        )
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"ok": True, "poslano": broj > 0, "broj_uredjaja": broj}


@app.post("/push/test")
def push_test(authorization: str | None = Header(default=None)):
    """Ručno testiranje push notifikacija iz app-a - privremeni endpoint."""
    provjeri_admina(authorization)
    try:
        broj = posalji_push_svima("Test notifikacija", "Ako ovo vidiš, push notifikacije rade!")
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    return {"ok": True, "broj_uredjaja": broj}


# ==================== KALENDAR (iCloud "Public Calendar" uvoz) ====================
# Svaki kalendar u ICLOUD_KALENDARI (naziv -> webcal link, pretvoren u https) se
# periodicki povuce i njegovi dogadaji (ukljucujuci ponavljajuce, npr. raspored
# predavanja) se spreme u Firestore kolekciju "kalendar-eventi".

def obrisi_nestale_evente(naziv, vidjeni_idevi, od_dana, do_dana):
    """Brise iz Firestorea evente koje je korisnik obrisao u kalendaru: iste kalendar-a,
    u rasponu koji se sinkronizira, a nisu se pojavili u zadnjem preuzimanju."""
    brisi = [
        d.reference for d in db_fs.collection("kalendar-eventi").where("kalendar", "==", naziv).stream()
        if d.id not in vidjeni_idevi and od_dana <= (d.to_dict().get("dan") or "") <= do_dana
    ]
    for i in range(0, len(brisi), 400):
        batch = db_fs.batch()
        for ref in brisi[i:i + 400]:
            batch.delete(ref)
        batch.commit()
    return len(brisi)


def dohvati_i_spremi_kalendare():
    if not ICLOUD_KALENDARI:
        return {"ok": False, "razlog": "ICLOUD_KALENDARI nije postavljen."}

    pocetak_raspona = datetime.now() - timedelta(days=14)
    kraj_raspona = datetime.now() + timedelta(days=120)

    ukupno = 0
    for naziv, webcal_link in ICLOUD_KALENDARI.items():
        https_link = webcal_link.replace("webcal://", "https://")
        try:
            odgovor = requests.get(https_link, timeout=20)
            odgovor.raise_for_status()
            kalendar = Calendar.from_ical(odgovor.content)
            dogadjaji = recurring_ical_events.of(kalendar).between(pocetak_raspona, kraj_raspona)
        except Exception as e:
            print(f"Greška pri dohvaćanju kalendara '{naziv}': {e}")
            continue

        batch = db_fs.batch()
        u_batchu = 0
        vidjeni_idevi = set()
        for dogadjaj in dogadjaji:
            naslov = str(dogadjaj.get("SUMMARY", "") or "Bez naziva")
            opis = str(dogadjaj.get("DESCRIPTION", "") or "")
            lokacija = str(dogadjaj.get("LOCATION", "") or "")
            dtstart = dogadjaj["DTSTART"].dt
            dtend = dogadjaj["DTEND"].dt if dogadjaj.get("DTEND") else dtstart
            cijeli_dan = not isinstance(dtstart, datetime)
            pocetak_iso = dtstart.isoformat()
            sirovi_uid_base = f"{naziv}|{dogadjaj.get('UID', '')}|{pocetak_iso}"

            # dani koje event pokriva - vise-dnevni event (npr. studio rezervacija
            # 6.-9.11.) mora se prikazati SVAKI od tih dana, ne samo prvi
            if cijeli_dan:
                prvi_dan = dtstart
                # DTEND kod cijelodnevnih eventa je ekskluzivan (dan nakon zadnjeg) po iCal standardu
                zadnji_dan = (dtend - timedelta(days=1)) if dtend > dtstart else dtstart
            else:
                prvi_dan = dtstart.date()
                # ako event zavrsava tocno u ponoc, ne racuna se kao da "ulazi" u taj dan
                # (npr. rodjendan 23:00-00:00 je jedan dan, ne dva)
                if dtend.time() == dt_time(0, 0) and dtend.date() > dtstart.date():
                    zadnji_dan = (dtend - timedelta(days=1)).date()
                else:
                    zadnji_dan = dtend.date()

            dani_pokriveni = []
            tekuci_dan = prvi_dan
            brojac = 0
            while tekuci_dan <= zadnji_dan and brojac < 60:
                dani_pokriveni.append(tekuci_dan.isoformat())
                tekuci_dan += timedelta(days=1)
                brojac += 1
            if not dani_pokriveni:
                dani_pokriveni = [prvi_dan.isoformat()]

            for dan_str in dani_pokriveni:
                doc_id = hashlib.sha1(f"{sirovi_uid_base}|{dan_str}".encode()).hexdigest()[:24]
                vidjeni_idevi.add(doc_id)
                ref = db_fs.collection("kalendar-eventi").document(doc_id)
                batch.set(ref, {
                    "kalendar": naziv,
                    "naslov": naslov,
                    "opis": opis,
                    "lokacija": lokacija,
                    "pocetak": pocetak_iso,
                    "kraj": dtend.isoformat(),
                    "cijeliDan": cijeli_dan,
                    "dan": dan_str,
                    "visednevni": len(dani_pokriveni) > 1,
                    "azurirano": firestore.SERVER_TIMESTAMP,
                })
                ukupno += 1
                u_batchu += 1
                if u_batchu >= 400:
                    batch.commit()
                    batch = db_fs.batch()
                    u_batchu = 0
        batch.commit()

        # preuzimanje je uspjelo pa je popis potpun - sve sto je u bazi a nije u kalendaru je obrisano
        try:
            obrisano = obrisi_nestale_evente(
                naziv, vidjeni_idevi, pocetak_raspona.date().isoformat(), kraj_raspona.date().isoformat()
            )
            if obrisano:
                print(f"Kalendar '{naziv}': obrisano {obrisano} nestalih eventa.")
        except Exception as e:
            print(f"Greška pri brisanju nestalih eventa kalendara '{naziv}': {e}")

    db_fs.collection("kalendar-meta").document("zadnja-sinkronizacija").set({
        "vrijeme": firestore.SERVER_TIMESTAMP,
        "ukupnoEventa": ukupno,
    }, merge=True)
    return {"ok": True, "ukupnoEventa": ukupno}


@app.get("/kalendar/osvjezi")
def kalendar_osvjezi(x_cron_secret: str | None = Header(default=None)):
    """Poziva se jednom dnevno (GitHub Actions cron) - povuce sve iCloud kalendare."""
    if CRON_SECRET and x_cron_secret != CRON_SECRET:
        raise HTTPException(status_code=401, detail="Neispravna tajna.")
    return dohvati_i_spremi_kalendare()


@app.post("/kalendar/osvjezi-rucno")
def kalendar_osvjezi_rucno(authorization: str | None = Header(default=None)):
    """Ručno osvježavanje iz app-a (gumb)."""
    provjeri_admina(authorization)
    return dohvati_i_spremi_kalendare()


# ==================== VRIJEME (Met.no/Yr, besplatno bez ključa) ====================
# Open-Meteo je ranije koristen, ali dijeli IP s puno drugih Render app-ova pa je
# brzo udario u njihov dnevni limit (429). Met.no limitira po User-Agentu, ne po IP-u.
SYMBOL_OPISI = {
    "clearsky": "Vedro ☀️", "fair": "Pretežno vedro 🌤️", "partlycloudy": "Djelomično oblačno ⛅",
    "cloudy": "Oblačno ☁️", "fog": "Magla 🌫️",
    "lightrainshowers": "Slabi pljuskovi 🌦️", "rainshowers": "Pljuskovi 🌦️", "heavyrainshowers": "Jaki pljuskovi 🌧️",
    "lightrainshowersandthunder": "Slabi pljuskovi s grmljavinom ⛈️", "rainshowersandthunder": "Pljuskovi s grmljavinom ⛈️",
    "heavyrainshowersandthunder": "Jaki pljuskovi s grmljavinom ⛈️",
    "lightsleetshowers": "Slaba susnježica 🌨️", "sleetshowers": "Susnježica 🌨️", "heavysleetshowers": "Jaka susnježica 🌨️",
    "lightsnowshowers": "Slab snijeg 🌨️", "snowshowers": "Snježni pljuskovi 🌨️", "heavysnowshowers": "Jak snijeg ❄️",
    "lightrain": "Slaba kiša 🌦️", "rain": "Kiša 🌧️", "heavyrain": "Jaka kiša 🌧️",
    "lightrainandthunder": "Slaba kiša s grmljavinom ⛈️", "rainandthunder": "Kiša s grmljavinom ⛈️",
    "heavyrainandthunder": "Jaka kiša s grmljavinom ⛈️",
    "lightsleet": "Slaba susnježica 🌨️", "sleet": "Susnježica 🌨️", "heavysleet": "Jaka susnježica 🌨️",
    "lightsnow": "Slab snijeg 🌨️", "snow": "Snijeg ❄️", "heavysnow": "Jak snijeg ❄️",
    "sleetshowersandthunder": "Susnježica s grmljavinom ⛈️", "snowshowersandthunder": "Snježni pljuskovi s grmljavinom ⛈️",
    "snowandthunder": "Snijeg s grmljavinom ⛈️",
}


def dohvati_vrijeme_sutra():
    try:
        odgovor = requests.get(
            "https://api.met.no/weatherapi/locationforecast/2.0/compact",
            params={"lat": VREME_LAT, "lon": VREME_LON},
            headers={"User-Agent": "NagyPhotosApp/1.0 naddinko@gmail.com"},
            timeout=15,
        )
        odgovor.raise_for_status()
        podaci = odgovor.json()["properties"]["timeseries"]

        zagreb = ZoneInfo("Europe/Zagreb")
        sutra = (datetime.now(zagreb) + timedelta(days=1)).date()

        temperature = []
        kisa_mm = 0.0
        simbol_podne = None
        najmanja_razlika = None

        for stavka in podaci:
            vrijeme_lokalno = datetime.fromisoformat(stavka["time"].replace("Z", "+00:00")).astimezone(zagreb)
            if vrijeme_lokalno.date() != sutra:
                continue
            temperature.append(stavka["data"]["instant"]["details"]["air_temperature"])

            next_1h = stavka["data"].get("next_1_hours")
            if next_1h:
                kisa_mm += next_1h.get("details", {}).get("precipitation_amount") or 0

            razlika = abs(vrijeme_lokalno.hour - 12)
            if najmanja_razlika is None or razlika < najmanja_razlika:
                najmanja_razlika = razlika
                sazetak = stavka["data"].get("next_6_hours") or stavka["data"].get("next_1_hours")
                if sazetak:
                    simbol_podne = sazetak["summary"]["symbol_code"]

        if not temperature:
            return None

        tmin = round(min(temperature))
        tmax = round(max(temperature))
        osnovni_kod = (simbol_podne or "cloudy").replace("_day", "").replace("_night", "").replace("_polartwilight", "")
        opis = SYMBOL_OPISI.get(osnovni_kod, "Vrijeme ☁️")
        return f"{opis} {tmin}°C-{tmax}°C, {round(kisa_mm, 1)}mm kiše"
    except Exception as e:
        print(f"Greška pri dohvaćanju vremena: {e}")
        return None


@app.get("/push/vrijeme-debug")
def push_vrijeme_debug():
    """PRIVREMENO - dijagnostika prognoze, bez slanja push notifikacije."""
    return {"lat": VREME_LAT, "lon": VREME_LON, "rezultat": dohvati_vrijeme_sutra()}


# ==================== VEČERNJI PREGLED (push u 21h) ====================
@app.get("/push/vecernji-pregled")
def push_vecernji_pregled(cron: bool = False, x_cron_secret: str | None = Header(default=None)):
    """Šalje push sa sutrašnjim eventima iz svih povezanih kalendara i prognozom.

    Bez parametra (?cron=0) šalje odmah, uvijek - za ručno testiranje.
    S ?cron=1 (GitHub Actions poziva češće tijekom večeri) šalje TEK kad je
    zagrebački sat >= 21:00 i samo JEDNOM dnevno - tako ne ovisi o tome u koliko
    sati GitHub stvarno pokrene posao, i ne propušta dan ako jedan poziv zakasni."""
    if CRON_SECRET and x_cron_secret != CRON_SECRET:
        raise HTTPException(status_code=401, detail="Neispravna tajna.")

    zagreb = ZoneInfo("Europe/Zagreb")
    sada = datetime.now(zagreb)
    danas_str = sada.date().isoformat()
    zapis_ref = db_fs.collection("security").document("push-vecernji-pregled")

    if cron:
        if sada.hour < 21:
            return {"ok": True, "preskoceno": "prerano", "zagreb": sada.strftime("%H:%M")}
        zapis = zapis_ref.get()
        if zapis.exists and zapis.to_dict().get("zadnjiDatum") == danas_str:
            return {"ok": True, "preskoceno": "vec poslano danas", "zagreb": sada.strftime("%H:%M")}

    sutra = sada.date() + timedelta(days=1)
    sutra_str = sutra.isoformat()

    eventi_dok = list(db_fs.collection("kalendar-eventi").where("dan", "==", sutra_str).stream())
    eventi = sorted(
        [d.to_dict() for d in eventi_dok],
        key=lambda e: e.get("pocetak", "")
    )

    # radni dan iz Biznis baze (+ teren ako je oznacen) - to je izvor istine za posao
    raspored = sorted(
        [d.to_dict() for d in db_fs.collection("raspored-aktivnosti").where("datum", "==", sutra_str).stream()],
        key=lambda r: r.get("pocetnoVrijeme", "")
    )
    stavke_rasporeda = []
    for r in raspored:
        redak = f"💼 Rad {r.get('pocetnoVrijeme', '')}-{r.get('zavrsnoVrijeme', '')}"
        if r.get("opis"):
            redak += f" ({r['opis']})"
        stavke_rasporeda.append(redak)
        if r.get("terenSat"):
            teren = f"📍 Teren {r['terenSat']}"
            if r.get("terenNapomena"):
                teren += f" - {r['terenNapomena']}"
            stavke_rasporeda.append(teren)

    # dani izvezeni iz Biznis baze u iPhone kalendar "Biznis baza" ne smiju se ispisati dvaput
    pocetci_rasporeda = {r.get("pocetnoVrijeme") for r in raspored}
    eventi = [
        e for e in eventi
        if not (e.get("kalendar") == "Biznis baza" and not e.get("cijeliDan") and e.get("pocetak", "")[11:16] in pocetci_rasporeda)
    ]

    vrijeme_tekst = dohvati_vrijeme_sutra()

    if stavke_rasporeda or eventi:
        stavke = []
        for e in eventi:
            if e.get("cijeliDan"):
                stavke.append(e["naslov"])
            else:
                vrijeme_poc = e["pocetak"][11:16] if len(e["pocetak"]) > 16 else ""
                stavke.append(f"{vrijeme_poc} {e['naslov']}".strip())
        tijelo = "\n".join(stavke_rasporeda + [f"📅 {s}" for s in stavke])
    else:
        tijelo = "Nemaš ništa zakazano. Uživaj u sutrašnjem danu! 😊"

    if vrijeme_tekst:
        tijelo += f"\n🌤️ {vrijeme_tekst}"

    try:
        broj = posalji_push_svima("Sutra", tijelo)
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))

    if cron:
        zapis_ref.set({"zadnjiDatum": danas_str, "poslanoU": sada.strftime("%H:%M")})
    return {"ok": True, "broj_uredjaja": broj, "broj_eventa": len(eventi), "broj_radnih_dana": len(raspored), "vrijeme_debug": vrijeme_tekst, "zagreb": sada.strftime("%H:%M")}
