"""Widget za iPhone (Claude aplikacija): sažetak (zarada, Biznis baza, galerije, zdravlje, kalendar, bilješke)
koji widget čita izravno iz Firestorea.

Sigurnost:
  * Widget se ne može prijaviti, pa čita jedan jedini dokument  widget/{tajni-ključ}.
  * Pravila (firestore.rules) dopuštaju SAMO dohvat tog dokumenta po točnom imenu (get), bez popisa
    kolekcije (list) i bez pisanja. Tko ne zna ključ (40 nasumičnih znakova), ne može ništa ni pogoditi ni izlistati.
  * U dokumentu su samo zbrojevi, plus naziv idućeg termina, najaktivnije galerije i naslovi bilješki (bez kontakata, linkova galerija i sadržaja bilješki).
  * Ključ se čuva u  widget-tajne/kljuc  (to smije čitati samo vlasnik). Nova adresa briše staru odmah.

Osvježavanje: GitHub Actions svaki sat (/widget/osvjezi-cron) + app nakon svake promjene prihoda/Biznis baze.
"""
from __future__ import annotations

import secrets
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Header, HTTPException

ZAGREB = ZoneInfo("Europe/Zagreb")
APP_URL = "https://nagyphotos.netlify.app"
PROJEKT_ID = "blawda-6388c"
MJESECI = ["siječanj", "veljača", "ožujak", "travanj", "svibanj", "lipanj",
           "srpanj", "kolovoz", "rujan", "listopad", "studeni", "prosinac"]


def _broj(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def eura(iznos: float) -> str:
    """2450.5 -> '2.450,50 €' (hrvatski zapis); cijeli iznosi bez decimala."""
    zaokruzeno = round(iznos, 2)
    cijeli = abs(zaokruzeno - round(zaokruzeno)) < 0.005
    tekst = f"{abs(zaokruzeno):,.0f}" if cijeli else f"{abs(zaokruzeno):,.2f}"
    tekst = tekst.replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{'-' if zaokruzeno < 0 else ''}{tekst} €"


def _kraj_unosa(u: dict) -> datetime | None:
    """Kad radni dan iz Biznis baze završava (rad preko ponoći završava idući dan) - kao u appu."""
    try:
        g, m, d = (int(x) for x in str(u["datum"]).split("-"))
        zh, zm = (int(x) for x in str(u["zavrsnoVrijeme"]).split(":"))
        ph, pm = (int(x) for x in str(u["pocetnoVrijeme"]).split(":"))
    except (KeyError, ValueError):
        return None
    kraj = datetime(g, m, d, zh, zm, tzinfo=ZAGREB)
    if zh * 60 + zm <= ph * 60 + pm:
        kraj += timedelta(days=1)
    return kraj


def izracunaj_sazetak(prihodi: list[dict], unosi: list[dict], sada: datetime) -> dict:
    """Isti izračun kao u appu:
    Prihodi (po datumu snimanja):  neto = cijena - putni trošak - dano bratu
    Biznis baza (po datumu):       zarada i sati iz unosa; "do sada" = samo radni dani koji su završili."""
    kljuc = f"{sada.year}-{sada.month:02d}"
    prosli_g, prosli_m = (sada.year, sada.month - 1) if sada.month > 1 else (sada.year - 1, 12)
    kljuc_prosli = f"{prosli_g}-{prosli_m:02d}"

    neto = placeno = neplaceno = neto_prosli = 0.0
    broj = 0
    for p in prihodi:
        datum = str(p.get("datumSnimanja") or "")
        cijena, putni, brat = _broj(p.get("cijena")), _broj(p.get("putniTrosak")), _broj(p.get("danoBratu"))
        if datum.startswith(kljuc):
            broj += 1
            neto += cijena - putni - brat
            if p.get("placeno"):
                placeno += cijena - brat
            else:
                neplaceno += cijena - brat
        elif datum.startswith(kljuc_prosli):
            neto_prosli += cijena - putni - brat

    b_zarada = b_sati = b_zarada_sada = b_sati_sada = 0.0
    for u in unosi:
        if not str(u.get("datum") or "").startswith(kljuc):
            continue
        z, s = _broj(u.get("zarada")), _broj(u.get("satiRada"))
        b_zarada += z
        b_sati += s
        kraj = _kraj_unosa(u)
        if kraj and kraj <= sada:
            b_zarada_sada += z
            b_sati_sada += s

    promjena = round((neto - neto_prosli) / neto_prosli * 100) if neto_prosli > 0 else None
    return {
        "mjesec": f"{MJESECI[sada.month - 1]} {sada.year}",
        "mjesecKljuc": kljuc,
        "zaradaMjesec": round(neto, 2),
        "zaradaMjesecTekst": eura(neto),
        "placenoMjesec": round(placeno, 2),
        "neplacenoMjesec": round(neplaceno, 2),
        "neplacenoMjesecTekst": eura(neplaceno),
        "brojPoslovaMjesec": broj,
        "zaradaProsliMjesec": round(neto_prosli, 2),
        "zaradaProsliMjesecTekst": eura(neto_prosli),
        "promjenaPosto": promjena,
        "biznisZaradaMjesec": round(b_zarada, 2),
        "biznisZaradaMjesecTekst": eura(b_zarada),
        "biznisZaradenoDoSada": round(b_zarada_sada, 2),
        "biznisZaradenoDoSadaTekst": eura(b_zarada_sada),
        "biznisSatiMjesec": round(b_sati, 1),
        "biznisSatiDoSada": round(b_sati_sada, 1),
        "biznisPosto": min(100, round(b_zarada_sada * 100 / b_zarada)) if b_zarada > 0 else 0,
        "azurirano": sada.isoformat(timespec="seconds"),
        "azuriranoTekst": sada.strftime("%d.%m. %H:%M"),
        "linkPrihodi": f"{APP_URL}/admin/prihodi",
        "linkBiznis": f"{APP_URL}/admin/biznisbaza",
    }


KORAKA_CILJ = 10000
DANI = ["Pon", "Uto", "Sri", "Čet", "Pet", "Sub", "Ned"]


def _cijeli(v) -> int:
    try:
        return int(float(v or 0))
    except (TypeError, ValueError):
        return 0


def sazetak_galerija(galerije: dict[str, dict], pocetak_dana: dict[str, dict]) -> dict:
    """galerije: id -> dokument. pocetak_dana: id -> {"p": preuzimanja, "v": pregleda} u ponoć.
    "Danas" = sadašnji brojač minus stanje na početku dana (brojači u bazi samo rastu)."""
    preuzimanja = pregleda = srca = aktivne = 0
    danas_p = danas_v = 0
    najvise = ("", 0)
    for gid, g in galerije.items():
        st = g.get("statistika") or {}
        p = _cijeli(st.get("preuzimanja")) + _cijeli(st.get("zipova"))
        v = _cijeli(st.get("pregleda"))
        preuzimanja += p
        pregleda += v
        srca += _cijeli(st.get("srca"))
        if g.get("objavljena"):
            aktivne += 1
        baza = pocetak_dana.get(gid, {"p": 0, "v": 0})
        dp, dv = max(0, p - _cijeli(baza.get("p"))), max(0, v - _cijeli(baza.get("v")))
        danas_p += dp
        danas_v += dv
        if dp > najvise[1]:
            najvise = (str(g.get("naziv") or "")[:40], dp)
    return {
        "galerijePreuzimanjaDanas": danas_p,
        "galerijePreglediDanas": danas_v,
        "galerijePreuzimanjaUkupno": preuzimanja,
        "galerijePreglediUkupno": pregleda,
        "galerijeSrcaUkupno": srca,
        "galerijeAktivne": aktivne,
        "galerijaDanasNajvise": najvise[0],
    }


def preuzimanja_po_danima(povijest: dict[str, int], ukupno_sada: int, danas: date, dana: int = 7) -> list[int]:
    """povijest: datum -> ukupna preuzimanja na početku tog dana. Vraća preuzimanja po danu, zadnji je danas."""
    out = []
    for i in range(dana - 1, -1, -1):
        d = danas - timedelta(days=i)
        pocetak = povijest.get(d.isoformat())
        kraj = ukupno_sada if i == 0 else povijest.get((d + timedelta(days=1)).isoformat())
        out.append(max(0, kraj - pocetak) if pocetak is not None and kraj is not None else 0)
    return out


def stanje_galerija(galerije: dict[str, dict]) -> dict[str, dict]:
    out = {}
    for gid, g in galerije.items():
        st = g.get("statistika") or {}
        out[gid] = {"p": _cijeli(st.get("preuzimanja")) + _cijeli(st.get("zipova")), "v": _cijeli(st.get("pregleda"))}
    return out


def sazetak_zdravlja(danas: dict | None, jucer: dict | None) -> dict:
    d = danas or {}
    izvor = d if d.get("steps") is not None else (jucer or {})
    san = _cijeli(d.get("sleep_seconds")) or _cijeli((jucer or {}).get("sleep_seconds"))
    return {
        "korakaDanas": _cijeli(d.get("steps")),
        "korakaJucer": _cijeli((jucer or {}).get("steps")),
        "korakaCilj": KORAKA_CILJ,
        "korakaPosto": min(100, round(_cijeli(d.get("steps")) * 100 / KORAKA_CILJ)),
        "sanSinoc": f"{san // 3600} h {san % 3600 // 60:02d} min" if san else "",
        "sanOcjena": _cijeli(d.get("sleep_score")) or None,
        "bodyBattery": _cijeli(izvor.get("body_battery_high")) or None,
        "pulsMirovanje": _cijeli(izvor.get("resting_hr")) or None,
    }


def sazetak_kalendara(eventi: list[dict], sada: datetime) -> dict:
    """Idući termin (od sada) i broj termina u idućih 7 dana."""
    danas = sada.date()
    buduci = []
    za_tjedan = set()
    for e in eventi:
        try:
            pocetak = datetime.fromisoformat(str(e.get("pocetak")))
        except ValueError:
            continue
        cijeli = bool(e.get("cijeliDan"))
        if not cijeli and pocetak.tzinfo is None:
            pocetak = pocetak.replace(tzinfo=ZAGREB)
        if cijeli:
            dan = str(e.get("dan") or "")[:10]
            try:
                d = date.fromisoformat(dan)
            except ValueError:
                continue
            if d < danas:
                continue
            kljuc_vr = datetime(d.year, d.month, d.day, tzinfo=ZAGREB)
        else:
            if pocetak.astimezone(ZAGREB) < sada:
                continue
            kljuc_vr = pocetak.astimezone(ZAGREB)
            d = kljuc_vr.date()
        if (d - danas).days < 7:
            za_tjedan.add((str(e.get("naslov") or ""), str(e.get("pocetak"))))
        buduci.append((kljuc_vr, cijeli, e))
    def kada_tekst(kada: datetime, cijeli: bool) -> str:
        razlika = (kada.date() - danas).days
        dan = "Danas" if razlika == 0 else "Sutra" if razlika == 1 else f"{DANI[kada.weekday()]} {kada.strftime('%d.%m.')}"
        return dan if cijeli else f"{dan} {kada.strftime('%H:%M')}"

    buduci.sort(key=lambda x: x[0])
    iduci, vidjeni = [], set()
    for kada, cijeli, e in buduci:   # višednevni event je zapisan za svaki dan: prikaži ga jednom
        kljuc = (str(e.get("naslov") or ""), str(e.get("pocetak")))
        if kljuc in vidjeni:
            continue
        vidjeni.add(kljuc)
        iduci.append((kada, cijeli, e))
        if len(iduci) == 3:
            break
    out = {
        "sljedeciTermin": "", "sljedeciTerminKada": "", "terminaTjedan": len(za_tjedan),
        "terminaDanas": sum(1 for k, _, _ in buduci if k.date() == danas),
    }
    for n in range(1, 4):
        out[f"termin{n}Naslov"], out[f"termin{n}Kada"] = "", ""
    for n, (kada, cijeli, e) in enumerate(iduci, start=1):
        out[f"termin{n}Naslov"] = str(e.get("naslov") or "Termin")[:40]
        out[f"termin{n}Kada"] = kada_tekst(kada, cijeli)
    out["sljedeciTermin"], out["sljedeciTerminKada"] = out["termin1Naslov"], out["termin1Kada"]
    return out


def _vrijeme_biljeske(b: dict) -> float:
    for k in ("izmijenjeno", "datum"):
        v = b.get(k)
        if hasattr(v, "timestamp"):
            return v.timestamp()
        if isinstance(v, (int, float)):
            return float(v) / (1000 if v > 1e11 else 1)
    return 0.0


def _naslov_biljeske(b: dict) -> str:
    t = str(b.get("naslov") or "").strip() or str(b.get("sadrzaj") or "").strip().split("\n")[0]
    if not t and b.get("stavke"):
        t = str((b["stavke"][0] or {}).get("t") or "")
    t = " ".join(t.split())
    return (t[:37] + "...") if len(t) > 40 else t


def sazetak_biljeski(biljeske: list[dict]) -> dict:
    """Samo naslovi (prvi redak) i brojevi, nikad cijeli sadržaj bilješke."""
    aktivne = [b for b in biljeske if not b.get("realizovana")]
    aktivne.sort(key=_vrijeme_biljeske, reverse=True)
    prikvacene = [b for b in aktivne if b.get("prikvacena")]
    otvorenih = sum(1 for b in aktivne for st in (b.get("stavke") or []) if isinstance(st, dict) and not st.get("g"))
    naslovi = lambda lista: [n for n in (_naslov_biljeske(b) for b in lista) if n][:3]  # noqa: E731
    return {
        "biljeskeAktivne": len(aktivne),
        "biljeskePrikvaceneBroj": len(prikvacene),
        "biljeskePrikvacene": " · ".join(naslovi(prikvacene)),
        "biljeskeZadnje": " · ".join(naslovi(aktivne)),
        "biljeskeOtvorenihStavki": otvorenih,
    }


def _novi_kljuc() -> str:
    while True:
        k = secrets.token_urlsafe(30)  # 40 znakova A-Z a-z 0-9 - _
        if not k.startswith("__"):     # Firestore ne dopušta imena __...__
            return k


def adresa_za(kljuc: str) -> str:
    return f"https://firestore.googleapis.com/v1/projects/{PROJEKT_ID}/databases/(default)/documents/widget/{kljuc}"


def napravi_router(db_fs, provjeri_admina, cron_secret: str) -> APIRouter:
    router = APIRouter(prefix="/widget")
    tajna_ref = lambda: db_fs.collection("widget-tajne").document("kljuc")  # noqa: E731
    zadnje = {"t": 0.0}

    def kljuc(novi: bool = False) -> str:
        if not novi:
            k = (tajna_ref().get().to_dict() or {}).get("kljuc")
            if k:
                return k
        stari = (tajna_ref().get().to_dict() or {}).get("kljuc") if novi else None
        k = _novi_kljuc()
        tajna_ref().set({"kljuc": k, "napravljen": int(time.time())})
        if stari:
            db_fs.collection("widget").document(stari).delete()  # stara adresa odmah prestaje raditi
        return k

    def dio(ime, fn):
        """Svaki dio widgeta je zaseban: ako jedan pukne (npr. nema podataka), ostali se i dalje osvježe."""
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            print(f"Widget: dio '{ime}' nije uspio: {e}")
            return {}

    def galerije_dio(sada: datetime) -> dict:
        galerije = {d.id: d.to_dict() or {} for d in db_fs.collection("galerije").stream()}
        stanje_ref = db_fs.collection("widget-tajne").document("galerije-pocetak-dana")
        stanje = stanje_ref.get().to_dict() or {}
        danas = sada.date().isoformat()
        brojaci = stanje_galerija(galerije)
        ukupno = sum(x["p"] for x in brojaci.values())
        if stanje.get("datum") != danas:   # prvo osvježavanje u danu: zapamti brojače kao početak dana
            povijest = dict(stanje.get("povijest") or {})
            povijest[danas] = ukupno
            povijest = dict(sorted(povijest.items())[-9:])
            stanje = {"datum": danas, "galerije": brojaci, "povijest": povijest}
            stanje_ref.set(stanje)
        out = sazetak_galerija(galerije, stanje.get("galerije") or {})
        dani = preuzimanja_po_danima(stanje.get("povijest") or {}, ukupno, sada.date())
        out["galerijePreuzimanja7Dana"] = ",".join(str(x) for x in dani)
        out["galerijePreuzimanjaTjedan"] = sum(dani)
        return out

    def zdravlje_dio(sada: datetime) -> dict:
        kol = db_fs.collection("zdravlje-dani")
        danas = kol.document(sada.date().isoformat()).get().to_dict()
        jucer = kol.document((sada.date() - timedelta(days=1)).isoformat()).get().to_dict()
        return sazetak_zdravlja(danas, jucer)

    def kalendar_dio(sada: datetime) -> dict:
        od, do = sada.date().isoformat(), (sada.date() + timedelta(days=31)).isoformat()
        eventi = [d.to_dict() or {} for d in db_fs.collection("kalendar-eventi").where("dan", ">=", od).where("dan", "<=", do).stream()]
        return sazetak_kalendara(eventi, sada)

    def osvjezi() -> dict:
        sada = datetime.now(ZAGREB)
        prihodi = [d.to_dict() or {} for d in db_fs.collection("prihodi").stream()]
        unosi = [d.to_dict() or {} for d in db_fs.collection("raspored-aktivnosti").stream()]
        sazetak = izracunaj_sazetak(prihodi, unosi, sada)
        sazetak.update(dio("galerije", lambda: galerije_dio(sada)))
        sazetak.update(dio("zdravlje", lambda: zdravlje_dio(sada)))
        sazetak.update(dio("kalendar", lambda: kalendar_dio(sada)))
        sazetak.update(dio("biljeske", lambda: sazetak_biljeski(
            [d.to_dict() or {} for d in db_fs.collection("ideje").stream()]
            + [d.to_dict() or {} for d in db_fs.collection("ideje-privatne").stream()])))
        sazetak["linkBiljeske"] = f"{APP_URL}/admin/biljeske"
        sazetak["linkGalerije"] = f"{APP_URL}/admin/galerije"
        sazetak["linkZdravlje"] = f"{APP_URL}/admin/zdravlje"
        k = kljuc()
        db_fs.collection("widget").document(k).set(sazetak)
        zadnje["t"] = time.time()
        return {"ok": True, "adresa": adresa_za(k), "sazetak": sazetak}

    @router.get("/osvjezi-cron")
    def osvjezi_cron(x_cron_secret: str | None = Header(default=None)):
        if not cron_secret or x_cron_secret != cron_secret:
            raise HTTPException(status_code=401, detail="Neispravna tajna.")
        r = osvjezi()
        return {"ok": True, "azurirano": r["sazetak"]["azurirano"]}

    @router.post("/osvjezi")
    def osvjezi_rucno(authorization: str | None = Header(default=None)):
        """App zove nakon promjene prihoda/Biznis baze. Najviše jednom u 10 s (više promjena zaredom = jedno osvježavanje)."""
        provjeri_admina(authorization)
        if time.time() - zadnje["t"] < 10:
            return {"ok": True, "preskoceno": True}
        r = osvjezi()
        return {"ok": True, "azurirano": r["sazetak"]["azurirano"]}

    @router.get("/adresa")
    def adresa(authorization: str | None = Header(default=None)):
        provjeri_admina(authorization)
        return osvjezi()

    @router.post("/nova-adresa")
    def nova_adresa(authorization: str | None = Header(default=None)):
        provjeri_admina(authorization)
        kljuc(novi=True)
        return osvjezi()

    return router
