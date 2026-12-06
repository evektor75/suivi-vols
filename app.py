import csv
import io
import json
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import _strptime  # noqa: F401  (évite la race condition de strptime entre threads)
import requests
from flask import Flask, jsonify, render_template_string
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

# Pré-charge _strptime AVANT de lancer le moindre thread
datetime.strptime("2000-01-01", "%Y-%m-%d")

SCOPES = ["https://www.googleapis.com/auth/calendar.readonly"]

# ---------- Config via variables d'environnement ----------
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
GOOGLE_TOKEN_JSON = os.environ.get("GOOGLE_TOKEN_JSON", "").strip()  # contenu de token.json
CHECK_INTERVAL = int(os.environ.get("CHECK_INTERVAL", "60"))  # secondes
ENABLE_WATCHER = os.environ.get("ENABLE_WATCHER", "1") == "1"

# Code IATA (2 caractères) -> code ICAO (3 lettres) utilisé par l'ADS-B
IATA_TO_ICAO = {
    "AF": "AFR", "BA": "BAW", "LH": "DLH", "KL": "KLM", "IB": "IBE",
    "U2": "EZY", "FR": "RYR", "VY": "VLG", "TO": "TVF", "SN": "BEL",
    "LX": "SWR", "OS": "AUA", "TP": "TAP", "AZ": "ITY", "EK": "UAE",
    "QR": "QTR", "TK": "THY", "DL": "DAL", "UA": "UAL", "AA": "AAL",
    "AC": "ACA", "AT": "RAM", "TU": "TAR", "SK": "SAS", "AY": "FIN",
    "3V": "TAY",  # ASL Airlines Belgium (TNT)
}

# ---------- Aéroports (base OurAirports, téléchargée au démarrage si absente) ----------
HOME = "CDG"
AIRPORTS_URL = "https://davidmegginson.github.io/ourairports-data/airports.csv"
AIRPORTS_FILE = "airports.json"

def load_airports():
    """Charge tous les aéroports (code IATA -> (lat, lon))."""
    if os.path.exists(AIRPORTS_FILE):
        with open(AIRPORTS_FILE, "r", encoding="utf-8") as f:
            return {k: tuple(v) for k, v in json.load(f).items()}

    print("Téléchargement de la base des aéroports...")
    r = requests.get(AIRPORTS_URL, timeout=60)
    r.raise_for_status()
    airports = {}
    for row in csv.DictReader(io.StringIO(r.content.decode("utf-8"))):
        iata = (row.get("iata_code") or "").strip().upper()
        if not iata or row.get("type") == "closed":
            continue
        try:
            airports[iata] = (float(row["latitude_deg"]), float(row["longitude_deg"]))
        except (ValueError, KeyError):
            continue

    try:
        with open(AIRPORTS_FILE, "w", encoding="utf-8") as f:
            json.dump(airports, f)
    except OSError:
        pass
    print(f"{len(airports)} aéroports chargés")
    return airports

try:
    AIRPORTS = load_airports()
except Exception as e:
    print("Impossible de charger les aéroports :", e)
    AIRPORTS = {}
AIRPORTS.setdefault("CDG", (49.0097, 2.5479))  # garde-fou

# Format AIMS : "3V4047  - CDG  (0308) - WAW  (0530)"
LEG_RE = re.compile(
    r"\b([A-Z0-9]{2})(\d{1,4})\s*-\s*([A-Z]{3})\s*\((\d{4})\)\s*-\s*([A-Z]{3})\s*\((\d{4})\)"
)
TAIL_RE = re.compile(r"Tail:\s*([A-Z0-9-]+)", re.I)
TYPE_RE = re.compile(r"AC type:\s*([A-Z0-9]+)", re.I)

# Secours : numéro de vol simple dans le titre/description
FLIGHT_REGEX = re.compile(r"\b([A-Z]{2}|[A-Z]\d|\d[A-Z])\s?(\d{1,4})\b")

app = Flask(__name__)

# ---------- Telegram ----------
def send_telegram(text):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("[Telegram non configuré]", text)
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text},
            timeout=15,
        )
        r.raise_for_status()
        return True
    except requests.RequestException as e:
        print("Erreur Telegram :", e)
        return False

# ---------- Google Agenda ----------
_cal_lock = threading.Lock()
_cal_service = None
_cal_creds = None

def _load_creds():
    if GOOGLE_TOKEN_JSON:  # mode serveur (Render)
        try:
            info = json.loads(GOOGLE_TOKEN_JSON)
        except ValueError as e:
            raise RuntimeError(
                "GOOGLE_TOKEN_JSON n'est pas un JSON valide (colle tout le contenu de token.json)"
            ) from e
        return Credentials.from_authorized_user_info(info, SCOPES)
    if os.path.exists("token.json"):
        return Credentials.from_authorized_user_file("token.json", SCOPES)
    return None

def get_calendar_service():
    """Crée le service une seule fois (thread-safe) et rafraîchit le token si besoin."""
    global _cal_service, _cal_creds
    with _cal_lock:
        if _cal_creds is None:
            _cal_creds = _load_creds()

        creds = _cal_creds
        if not creds or not creds.valid:
            if creds and creds.refresh_token:
                creds.refresh(Request())
                if not GOOGLE_TOKEN_JSON:
                    with open("token.json", "w") as f:
                        f.write(creds.to_json())
            else:
                # uniquement en local (ouvre un navigateur)
                flow = InstalledAppFlow.from_client_secrets_file("credentials.json", SCOPES)
                creds = flow.run_local_server(port=0)
                with open("token.json", "w") as f:
                    f.write(creds.to_json())
                _cal_creds = creds
            _cal_service = None  # force la reconstruction avec les nouveaux credentials

        if _cal_service is None:
            _cal_service = build("calendar", "v3", credentials=_cal_creds, cache_discovery=False)
        return _cal_service

def parse_aims(description, event_start):
    """Extrait les étapes de vol du format AIMS eCrew. Retourne une liste de dicts."""
    legs = []
    tail_m = TAIL_RE.search(description)
    type_m = TYPE_RE.search(description)
    tail = tail_m.group(1).upper() if tail_m else None
    actype = type_m.group(1).upper() if type_m else None

    try:
        base = datetime.fromisoformat(event_start.replace("Z", "+00:00"))
    except ValueError:
        return legs
    if base.tzinfo is None:
        base = base.replace(tzinfo=timezone.utc)
    base = base.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)

    seen = set()
    last_dt = None
    for m in LEG_RE.finditer(description):
        iata, num, dep, dep_t, arr, arr_t = m.groups()
        key = (iata, num, dep, arr, dep_t)
        if key in seen:
            continue
        seen.add(key)

        dep_dt = base.replace(hour=int(dep_t[:2]), minute=int(dep_t[2:]))
        if last_dt and dep_dt < last_dt:
            dep_dt += timedelta(days=1)
        arr_dt = dep_dt.replace(hour=int(arr_t[:2]), minute=int(arr_t[2:]))
        if arr_dt < dep_dt:
            arr_dt += timedelta(days=1)
        last_dt = arr_dt

        legs.append({
            "iata": iata, "num": num, "dep": dep, "arr": arr,
            "dep_utc": dep_dt.isoformat(), "arr_utc": arr_dt.isoformat(),
            "tail": tail, "actype": actype,
        })
    return legs

def extract_flights(days_back=3, days_ahead=3):
    """Retourne la liste des vols trouvés dans l'agenda."""
    service = get_calendar_service()
    now = datetime.now(timezone.utc)
    events = service.events().list(
        calendarId="primary",
        timeMin=(now - timedelta(days=days_back)).isoformat(),
        timeMax=(now + timedelta(days=days_ahead)).isoformat(),
        singleEvents=True,
        orderBy="startTime",
    ).execute().get("items", [])

    flights = []
    seen = set()
    for ev in events:
        summary = ev.get("summary", "")
        desc = ev.get("description", "") or ""
        start = ev["start"].get("dateTime", ev["start"].get("date"))

        # Jours off / REST / AVLB / RSR : pas de vol, la position par défaut s'applique.
        legs = parse_aims(desc, start) if "dateTime" in ev["start"] else []

        if legs:
            for leg in legs:
                icao = IATA_TO_ICAO.get(leg["iata"])
                key = (leg["iata"], leg["num"], leg["dep_utc"])
                if key in seen:
                    continue
                seen.add(key)
                flights.append({
                    "label": f"{leg['iata']}{leg['num']}",
                    "callsign": f"{icao}{leg['num']}" if icao else None,
                    "dep_airport": leg["dep"],
                    "arr_airport": leg["arr"],
                    "route": f"{leg['dep']} → {leg['arr']}",
                    "dep_utc": leg["dep_utc"],
                    "arr_utc": leg["arr_utc"],
                    "tail": leg["tail"],
                    "actype": leg["actype"],
                    "event": summary,
                })
            continue

        # Secours : détection simple (titre/description/lieu)
        if "dateTime" not in ev["start"]:
            continue
        text = f"{summary} {desc} {ev.get('location', '')}".upper()
        for m in FLIGHT_REGEX.finditer(text):
            iata, num = m.group(1), m.group(2)
            icao = IATA_TO_ICAO.get(iata)
            if not icao:
                continue
            key = (iata, num, start)
            if key in seen:
                continue
            seen.add(key)
            flights.append({
                "label": f"{iata}{num}",
                "callsign": f"{icao}{num}",
                "dep_airport": None,
                "arr_airport": None,
                "route": None,
                "dep_utc": start,
                "arr_utc": None,
                "tail": None,
                "actype": None,
                "event": summary,
            })
    flights.sort(key=lambda f: f["dep_utc"] or "")
    return flights

# ---------- ADS-B ----------
def _parse_ac(a):
    if not a or a.get("lat") is None:
        return None
    return {
        "lat": a["lat"],
        "lon": a["lon"],
        "alt_ft": a.get("alt_baro") if isinstance(a.get("alt_baro"), (int, float)) else 0,
        "on_ground": a.get("alt_baro") == "ground",
        "speed_kt": a.get("gs"),
        "heading": a.get("track"),
        "updated": int(time.time()),
    }

def get_position(callsign=None, tail=None):
    """Cherche d'abord par immatriculation, puis par callsign (adsb.lol, gratuit)."""
    urls = []
    if tail:
        urls.append(f"https://api.adsb.lol/v2/reg/{tail}")
    if callsign:
        urls.append(f"https://api.adsb.lol/v2/callsign/{callsign}")
    for url in urls:
        try:
            r = requests.get(url, timeout=8)
            r.raise_for_status()
            ac = r.json().get("ac") or []
            pos = _parse_ac(ac[0]) if ac else None
            if pos:
                return pos
        except (requests.RequestException, ValueError):
            continue
    return None

def flight_phase(f):
    """à venir / en cours / terminé selon les heures prévues."""
    now = datetime.now(timezone.utc)
    try:
        dep = datetime.fromisoformat(f["dep_utc"]) if f.get("dep_utc") else None
        arr = datetime.fromisoformat(f["arr_utc"]) if f.get("arr_utc") else None
    except ValueError:
        return "inconnu"
    if dep and now < dep - timedelta(minutes=30):
        return "à venir"
    if arr and now > arr + timedelta(minutes=30):
        return "terminé"
    return "en cours"

def ground_location(flights):
    """Dernier vol terminé -> son arrivée, sinon CDG."""
    last_arrival = HOME
    for f in flights:  # triés par départ
        if flight_phase(f) == "terminé" and f.get("arr_airport"):
            last_arrival = f["arr_airport"]
    coords = AIRPORTS.get(last_arrival)
    known = coords is not None
    if not known:
        coords = AIRPORTS[HOME]
    return last_arrival, coords, known

def compute_status():
    """Calcule l'état courant (utilisé par l'API web ET le thread de notifications)."""
    flights = extract_flights()
    result = []
    live = None
    live_flight = None
    for f in flights:
        phase = flight_phase(f)
        pos = None
        if phase == "en cours":
            pos = get_position(f["callsign"], f["tail"])
            if pos and not pos["on_ground"] and live is None:
                live = {**pos, "label": f["label"], "route": f["route"]}
                live_flight = f
        if pos and not pos["on_ground"]:
            status = "en vol"
        elif phase == "en cours":
            status = "non détecté (au sol ou hors couverture)"
        else:
            status = phase
        result.append({**f, "status": status, "phase": phase})

    if live:
        where = {"mode": "air", **live}
    else:
        code, (lat, lon), known = ground_location(flights)
        where = {
            "mode": "ground",
            "lat": lat, "lon": lon,
            "airport": code if known else HOME,
            "unknown_airport": None if known else code,
        }
    return {"where": where, "flights": result}, live_flight

# ---------- Notifications (thread d'arrière-plan) ----------
STATE_FILE = "state.json"
_state_lock = threading.Lock()
_watcher_started = False

def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}

def save_state(state):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f)
    except OSError:
        pass

def paris_time(iso):
    try:
        from zoneinfo import ZoneInfo
        d = datetime.fromisoformat(iso)
        return d.astimezone(ZoneInfo("Europe/Paris")).strftime("%H:%M")
    except Exception:
        return "?"

def watcher_loop():
    """Détecte décollage / atterrissage et envoie un message Telegram."""
    print("Surveillance démarrée (intervalle : %ss)" % CHECK_INTERVAL)
    time.sleep(3)  # laisse gunicorn finir de démarrer
    state = load_state()
    first_run = True
    missing = 0  # nombre de cycles consécutifs sans signal

    while True:
        try:
            data, live_flight = compute_status()
            in_air = data["where"]["mode"] == "air"
            current_id = live_flight["label"] + live_flight["dep_utc"] if live_flight else None
            prev_id = state.get("airborne_id")
            prev_flight = state.get("airborne_flight")

            if first_run:
                # Premier cycle : on mémorise l'état sans notifier (évite les doublons au redémarrage)
                first_run = False
            elif in_air and not prev_id:
                f = live_flight
                send_telegram(
                    f"🛫 Décollage !\n{f['label']} {f['route'] or ''}\n"
                    f"Arrivée prévue vers {paris_time(f['arr_utc']) if f['arr_utc'] else '?'} (heure de Paris)"
                )
                missing = 0
            elif not in_air and prev_id:
                missing += 1
                # On attend 3 cycles sans signal pour éviter les fausses alertes (perte ADS-B)
                if missing >= 3 and prev_flight:
                    send_telegram(
                        f"🛬 Atterrissage !\n{prev_flight['label']} {prev_flight['route'] or ''}\n"
                        f"Il est arrivé à {prev_flight['arr_airport'] or 'destination'}."
                    )
                    current_id = None
                    missing = 0
                else:
                    current_id = prev_id  # on conserve l'état en vol en attendant
                    live_flight = prev_flight
            else:
                missing = 0

            with _state_lock:
                state["airborne_id"] = current_id
                state["airborne_flight"] = (
                    {k: live_flight[k] for k in ("label", "route", "arr_airport", "arr_utc", "dep_utc")}
                    if current_id and live_flight else None
                )
                save_state(state)
        except Exception as e:
            print("Erreur surveillance :", e)
        time.sleep(CHECK_INTERVAL)

def start_watcher():
    global _watcher_started
    if _watcher_started or not ENABLE_WATCHER:
        return
    _watcher_started = True
    threading.Thread(target=watcher_loop, daemon=True).start()

# ---------- Routes ----------
@app.route("/api/flights")
def api_flights():
    try:
        data, _ = compute_status()
        return jsonify(data)
    except Exception as e:
        print("Erreur /api/flights :", e)
        return jsonify({"error": str(e)}), 500

@app.route("/health")
def health():
    return "ok", 200

@app.route("/test-notif")
def test_notif():
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        manquant = []
        if not TELEGRAM_TOKEN:
            manquant.append("TELEGRAM_TOKEN")
        if not TELEGRAM_CHAT_ID:
            manquant.append("TELEGRAM_CHAT_ID")
        return "❌ Variable(s) absente(s) dans Render : " + ", ".join(manquant), 200
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": "✅ Test : les notifications fonctionnent."},
            timeout=15,
        )
        if r.ok:
            return "✅ Message envoyé sur Telegram", 200
        return f"❌ Telegram a refusé ({r.status_code}) : {r.text}", 200
    except requests.RequestException as e:
        return f"❌ Erreur réseau : {e}", 200

PAGE = """
<!doctype html>
<html lang="fr"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Où est-il ?</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"/>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>
 body{margin:0;font-family:system-ui,sans-serif}
 #map{height:60vh}
 #now{padding:12px;font-size:1.1em;background:#f3f7ff;border-bottom:1px solid #cfdcf5}
 #list{padding:12px}
 .f{padding:8px;border-bottom:1px solid #ddd}
 .on{color:#0a8a2a;font-weight:600}.off{color:#888}
 small{color:#666}
</style></head><body>
<div id="map"></div><div id="now">Chargement…</div><div id="list"></div>
<script>
const TZ = 'Europe/Paris';
const map = L.map('map').setView([48.85, 2.35], 5);
L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png',{attribution:'© OpenStreetMap'}).addTo(map);
let marker = null;
const fmt = d => d ? new Date(d).toLocaleString('fr-FR',{timeZone:TZ,weekday:'short',day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit'}) : '?';
async function refresh(){
  const now = document.getElementById('now');
  let res;
  try {
    const r = await fetch('/api/flights');
    res = await r.json();
    if(res.error){ now.innerHTML = '⚠️ Erreur serveur : ' + res.error; return; }
  } catch(e){ now.innerHTML = '⚠️ Impossible de joindre le serveur'; return; }
  const w = res.where, data = res.flights;
  if(marker) map.removeLayer(marker);

  if(w.mode === 'air'){
    now.innerHTML = `✈️ <b>En vol</b> : ${w.label} ${w.route||''} · ${Math.round(w.alt_ft||0)} ft · ${Math.round(w.speed_kt||0)} kt`;
    marker = L.marker([w.lat,w.lon]).addTo(map).bindPopup(`<b>${w.label}</b> ${w.route||''}`);
    map.setView([w.lat,w.lon], 6);
  } else {
    const where = w.airport === 'CDG' ? 'à Paris (CDG)' : 'à ' + w.airport;
    now.innerHTML = `🏠 <b>Au sol</b>, ${where}` +
      (w.unknown_airport ? ` <small>(aéroport ${w.unknown_airport} inconnu, affiché à CDG)</small>` : '');
    marker = L.marker([w.lat,w.lon]).addTo(map).bindPopup('Au sol : ' + w.airport);
    map.setView([w.lat,w.lon], 6);
  }

  const list = document.getElementById('list');
  list.innerHTML = data.length ? '' : "Aucun vol trouvé dans l'agenda.";
  data.forEach(f=>{
    list.innerHTML += `<div class="f"><b>${f.label}</b> ${f.route?'— '+f.route:''}
      ${f.actype?'<small>('+f.actype+(f.tail?' · '+f.tail:'')+')</small>':''}<br>
      Départ : ${fmt(f.dep_utc)} · Arrivée : ${fmt(f.arr_utc)} <small>(heure de Paris)</small><br>
      <span class="${f.status==='en vol'?'on':'off'}">${f.status}</span></div>`;
  });
}
refresh(); setInterval(refresh, 30000);
</script></body></html>
"""

@app.route("/")
def index():
    return render_template_string(PAGE)

# Démarre la surveillance dès que l'app est chargée (local ET gunicorn sur Render)
start_watcher()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)