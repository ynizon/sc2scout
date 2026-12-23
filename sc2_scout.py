"""
SC2 Scout - au chargement d'une partie, affiche ton historique contre chaque joueur.

- Indexe tes replays (Documents/StarCraft II/Accounts/.../Replays/Multiplayer) dans sc2_scout.db
- Interroge l'API locale du client SC2 (http://localhost:6119/game) pour connaître les joueurs
  de la partie en cours, sans OCR.
- Affiche un overlay (toujours au premier plan) avec, pour chaque joueur :
  nombre de parties contre toi, tes victoires/défaites, durée moyenne, part de parties courtes (rush ?).

IMPORTANT : pour voir l'overlay par-dessus le jeu, SC2 doit être en mode
"Plein écran (fenêtré)" (Options > Graphismes > Mode d'affichage).
"""
import glob
import html
import json
import os
import queue
import re
import sqlite3
import sys
import threading
import time
import tkinter as tk
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from tkinter import filedialog, messagebox, ttk

import sc2reader

# en exe (PyInstaller), les fichiers de données restent à côté de l'exe
if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _writable(d):
    try:
        test = os.path.join(d, ".sc2scout_write_test")
        with open(test, "w") as f:
            f.write("ok")
        os.remove(test)
        return True
    except OSError:
        return False


# dossier non inscriptible (Program Files, clé protégée…) -> %LOCALAPPDATA%\SC2 Scout
if not _writable(BASE_DIR):
    BASE_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "SC2 Scout")
    os.makedirs(BASE_DIR, exist_ok=True)
DB_FILE = os.path.join(BASE_DIR, "sc2_scout.db")
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
LOG_FILE = os.path.join(BASE_DIR, "sc2_scout.log")
PULSE_CACHE_FILE = os.path.join(BASE_DIR, "sc2pulse_reports.json")
LOBBY_DEBUG_DIR = os.path.join(BASE_DIR, "lobby_debug")

API_URL = "http://localhost:6119/game"
POLL_API_SEC = 1.0
SCAN_REPLAYS_SEC = 30
RUSH_SECONDS = 7 * 60          # une partie plus courte = "partie courte" (rush probable)
VERSION = "1.5.3"                # à incrémenter à chaque nouvelle version
HIDE_OVERLAY_AFTER_SEC = 90    # l'overlay se ferme seul après 90 s de jeu
RECENT_GAMES = 5
MIN_GAME_SEC = 30             # ignore les parties abandonnées dès le début

# signalements confirmés par SC2Pulse (tricheurs, griefers)
PULSE_REPORTS_URL = "https://sc2pulse.nephest.com/sc2/api/character/report/list"
PULSE_SEARCH_URL = "https://sc2pulse.nephest.com/sc2/api/character/search?term="
PULSE_MMR_CACHE_SEC = 10 * 60
SMURF_GAP = 800                 # écart (MMR) entre le meilleur niveau atteint et l'actuel
GITHUB_LATEST_URL = "https://api.github.com/repos/ynizon/sc2scout/releases/latest"
UPDATE_CHECK_SEC = 6 * 3600
PULSE_REFRESH_SEC = 6 * 3600
PULSE_RETRY_SEC = 10 * 60
PULSE_REGIONS = {"US": 1, "EU": 2, "KR": 3, "CN": 5}
PULSE_TYPES = {"CHEATER": "TRICHEUR", "GRIEFER": "GRIEFER"}

TOON_RE = re.compile(r"^\d+-S2-\d+-\d+$")
CLAN_RE = re.compile(r"^\s*(<[^>]*>|\[[^\]]*\])\s*")


def log(msg):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    if sys.stdout:  # None dans l'exe sans console
        print(line.encode("ascii", "replace").decode())
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def norm_name(name):
    """Nom sans tag de clan, insensible à la casse."""
    return CLAN_RE.sub("", name or "").strip().casefold()


def fmt_dur(sec):
    sec = int(round(sec or 0))
    return f"{sec // 60}:{sec % 60:02d}"


def load_config():
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


# ==========================================================================
# Replays -> base de données
# ==========================================================================
def account_dirs():
    """Dossiers de compte (…/Accounts/<id>/<toon>) dans Documents et OneDrive."""
    home = os.path.expanduser("~")
    roots = [os.path.join(home, "Documents", "StarCraft II", "Accounts"),
             os.path.join(home, "OneDrive", "Documents", "StarCraft II", "Accounts")]
    extra = load_config().get("accounts_dirs", [])
    dirs, seen = [], set()
    for root in roots + extra:
        for d in glob.glob(os.path.join(root, "*", "*")):
            key = os.path.normcase(os.path.realpath(d))
            if key not in seen and os.path.isdir(d) and TOON_RE.match(os.path.basename(d)):
                seen.add(key)
                dirs.append(d)
    return dirs


def save_config(cfg):
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)


def find_accounts_root(path):
    """Retrouve le dossier StarCraft II/Accounts à partir de n'importe quel dossier choisi :
    Documents, StarCraft II, Accounts, compte, profil ou Replays/Multiplayer."""
    path = os.path.normpath(path)
    candidates = [os.path.join(path, "StarCraft II", "Accounts"), os.path.join(path, "Accounts")]
    p = path
    for _ in range(6):  # remonte : …\Accounts\<id>\<profil>\Replays\Multiplayer
        candidates.append(p)
        p = os.path.dirname(p)
    for c in candidates:
        if os.path.basename(c).casefold() == "accounts" and glob.glob(os.path.join(c, "*", "*-S2-*")):
            return c
    return None


def detected_accounts_roots():
    return sorted({os.path.dirname(os.path.dirname(d)) for d in account_dirs()})


def current_replays_dirs():
    """Dossiers Accounts utilisés : ceux du config.json, sinon ceux détectés automatiquement."""
    return load_config().get("accounts_dirs") or detected_accounts_roots()


def ask_replays_dir(parent, start=None):
    """Sélecteur de dossier ; renvoie le dossier Accounts validé, ou None si annulé."""
    start = start or next(iter(current_replays_dirs()), None) or \
        os.path.join(os.path.expanduser("~"), "Documents")
    while True:
        chosen = filedialog.askdirectory(parent=parent, initialdir=start,
                                         title="Dossier des replays StarCraft II")
        if not chosen:
            return None
        root = find_accounts_root(chosen)
        if root:
            return root
        messagebox.showerror(
            "SC2 Scout", f"Aucun compte StarCraft II trouvé dans :\n{chosen}\n\n"
            "Choisis le dossier StarCraft II\\Accounts (ou un de ses sous-dossiers).",
            parent=parent)
        start = chosen


def set_replays_dir(root, parent=None):
    """Enregistre le dossier des replays dans config.json (sans perdre les autres réglages)."""
    cfg = load_config()
    cfg["accounts_dirs"] = [root]
    try:
        save_config(cfg)
        log(f"Dossier des replays enregistré : {root}")
        REPLAY_WAKE.set()  # réindexation immédiate
        return True
    except OSError as e:
        messagebox.showerror("SC2 Scout", f"Impossible d'écrire {CONFIG_FILE} :\n{e}", parent=parent)
        return False


def first_run_setup(parent):
    """Premier lancement (pas de config.json) : demande où sont les replays."""
    if os.path.exists(CONFIG_FILE):
        return
    found = detected_accounts_roots()
    intro = ("Premier lancement de SC2 Scout.\n\n"
             "Choisis le dossier de tes replays StarCraft II "
             "(par exemple Documents\\StarCraft II\\Accounts ; un sous-dossier comme "
             "Replays\\Multiplayer convient aussi).\n\n"
             "Tu pourras le changer plus tard depuis l'onglet Adversaires.")
    if found:
        intro += "\n\nDossier détecté automatiquement :\n" + "\n".join(found)
    messagebox.showinfo("SC2 Scout - dossier des replays", intro, parent=parent)
    root = ask_replays_dir(parent, found[0] if found else None)
    if root:  # annulé : on garde la détection automatique, on redemandera
        set_replays_dir(root, parent)


def my_toons():
    return {os.path.basename(d) for d in account_dirs()}


def db_connect():
    conn = sqlite3.connect(DB_FILE, timeout=10)
    conn.execute("""CREATE TABLE IF NOT EXISTS games (
        id INTEGER PRIMARY KEY, path TEXT UNIQUE, date TEXT, duration INTEGER,
        map TEXT, game_type TEXT, is_ladder INTEGER)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS players (
        game_id INTEGER, name TEXT, name_norm TEXT, clan TEXT, toon TEXT,
        team INTEGER, race TEXT, result TEXT, is_me INTEGER, mmr INTEGER)""")
    conn.execute("CREATE TABLE IF NOT EXISTS skipped (path TEXT PRIMARY KEY, reason TEXT)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_players_name ON players(name_norm)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_players_game ON players(game_id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS openings (
        game_id INTEGER, toon TEXT, label TEXT, detail TEXT, UNIQUE (game_id, toon))""")
    # bases créées avant la 1.4.0 : ouvertures à analyser, signature des fichiers à relever
    for table, col in (("games", "openings INTEGER DEFAULT 0"), ("games", "sig TEXT"),
                       ("skipped", "sig TEXT")):
        try:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
        except sqlite3.OperationalError:
            pass
    return conn


def file_sig(path):
    """Taille + date de modification : SC2 réutilise les noms de replays, le chemin ne suffit pas."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return f"{st.st_size}:{int(st.st_mtime)}"


def replay_date(r):
    return r.date.replace(tzinfo=timezone.utc).isoformat() if r.date else None


def index_replay(conn, path, toons, openings=True):
    try:
        r = sc2reader.load_replay(path, load_level=2)
    except Exception as e:  # replays corrompus / trop anciens
        conn.execute("INSERT OR REPLACE INTO skipped (path, reason, sig) VALUES (?, ?, ?)",
                     (path, str(e)[:200], file_sig(path)))
        return False
    players = [p for p in r.players if getattr(p, "is_human", True)]
    me = [p for p in players if p.toon_handle in toons]
    if not me:
        conn.execute("INSERT OR REPLACE INTO skipped (path, reason, sig) VALUES (?, ?, ?)",
                     (path, "not my game", file_sig(path)))
        return False
    cur = conn.execute(
        "INSERT INTO games (path, date, duration, map, game_type, is_ladder, sig) VALUES (?,?,?,?,?,?,?)",
        (path, replay_date(r), int(r.game_length.seconds), r.map_name, r.real_type,
         int(bool(r.is_ladder)), file_sig(path)))
    gid = cur.lastrowid
    for p in r.players:
        init = getattr(p, "init_data", None) or {}
        conn.execute(
            "INSERT INTO players VALUES (?,?,?,?,?,?,?,?,?,?)",
            (gid, p.name, norm_name(p.name), getattr(p, "clan_tag", "") or "",
             getattr(p, "toon_handle", ""), p.team_id, p.play_race, p.result or "Unknown",
             int(p.toon_handle in toons), init.get("scaled_rating") or 0))
    if openings:  # sinon : laissé à la tâche de fond (première indexation de milliers de replays)
        index_openings(conn, gid, path, r)
    return True


SCAN_LOCK = threading.Lock()
REPLAY_WAKE = threading.Event()  # réveille l'indexation (ex. : dossier des replays changé)


def scan_replays(progress=None, blocking=True):
    """Indexe les nouveaux replays. blocking=False : ne fait rien si une indexation est en cours."""
    if not SCAN_LOCK.acquire(blocking):
        return None
    try:
        return _scan_replays(progress)
    finally:
        SCAN_LOCK.release()


def _scan_replays(progress=None):
    toons = my_toons()
    conn = db_connect()
    games = {r[1]: (r[0], r[2], r[3]) for r in conn.execute(
        "SELECT id, path, date, sig FROM games WHERE path IS NOT NULL")}
    skipped = dict(conn.execute("SELECT path, sig FROM skipped").fetchall())
    files = []
    for d in account_dirs():
        files += glob.glob(os.path.join(d, "Replays", "Multiplayer", "*.SC2Replay"))
    todo, checked = [], 0
    for f in files:
        sig = file_sig(f)
        if sig is None:
            continue
        if f in games:
            gid, date, old = games[f]
            if old == sig:
                continue
            # signature inconnue (base d'avant la 1.4.0) ou fichier modifié : même partie ?
            try:
                same = replay_date(sc2reader.load_replay(f, load_level=1)) == date
            except Exception:
                same = True  # illisible : on garde l'existant
            if same:
                conn.execute("UPDATE games SET sig = ? WHERE id = ?", (sig, gid))
            else:  # le nom a été réutilisé : l'ancienne partie reste dans l'historique, sans fichier
                conn.execute("UPDATE games SET path = NULL, openings = 1 WHERE id = ?", (gid,))
                todo.append(f)
            checked += 1
            if checked % 500 == 0:
                conn.commit()
                if progress:
                    progress(f"Vérification des replays… {checked}")
        elif f not in skipped or skipped[f] != sig:
            todo.append(f)
    conn.commit()
    added = 0
    for i, f in enumerate(todo, 1):
        if index_replay(conn, f, toons, openings=len(todo) <= 20):
            added += 1
        if i % 50 == 0:
            conn.commit()
            if progress:
                progress(f"Indexation des replays… {i}/{len(todo)}")
    conn.commit()
    total = conn.execute("SELECT COUNT(*) FROM games").fetchone()[0]
    conn.close()
    return added, total


# ==========================================================================
# Signalements SC2Pulse (tricheurs confirmés)
# ==========================================================================
PULSE = {"by_toon": {}, "by_name": {}}


def parse_pulse_reports(data):
    """Liste SC2Pulse -> {toon: type} et {nom normalisé: {toon: type}} (confirmés uniquement)."""
    by_toon, by_name = {}, {}
    for r in data:
        rep = r.get("report") or {}
        kind = PULSE_TYPES.get(rep.get("type"))
        if not kind or rep.get("status") is not True or rep.get("archived"):
            continue
        ch = (r.get("member") or {}).get("character") or {}
        region = PULSE_REGIONS.get(ch.get("region"))
        if region is None or ch.get("battlenetId") is None:
            continue
        toon = f"{region}-S2-{ch.get('realm', 1)}-{ch['battlenetId']}"
        by_toon[toon] = kind
        by_name.setdefault(norm_name(ch.get("tag")), {})[toon] = kind
    PULSE["by_toon"], PULSE["by_name"] = by_toon, by_name
    return len(by_toon)


def load_pulse_cache():
    try:
        with open(PULSE_CACHE_FILE, encoding="utf-8") as f:
            return parse_pulse_reports(json.load(f))
    except (OSError, ValueError):
        return 0


def refresh_pulse_reports():
    req = urllib.request.Request(PULSE_REPORTS_URL, headers={"User-Agent": "SC2 Scout"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    n = parse_pulse_reports(data)
    try:
        with open(PULSE_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except OSError:
        pass
    return n


class PulseWatcher(threading.Thread):
    def __init__(self, events):
        super().__init__(daemon=True)
        self.events = events

    def run(self):
        n = load_pulse_cache()
        if n:
            self.events.put(("status_pulse", f"{n} tricheurs connus"))
        while True:
            try:
                n = refresh_pulse_reports()
                log(f"SC2Pulse : {n} joueurs signalés (confirmés)")
                self.events.put(("status_pulse", f"{n} tricheurs connus"))
                time.sleep(PULSE_REFRESH_SEC)
            except Exception as e:
                log(f"SC2Pulse injoignable : {e}")
                time.sleep(PULSE_RETRY_SEC)


def cheat_flag(name):
    """(type, certain) si le joueur est signalé sur SC2Pulse, sinon None.

    certain=True : un de ses comptes vus dans tes replays est signalé.
    certain=False : seul le pseudo correspond (homonyme possible)."""
    key = norm_name(name)
    conn = db_connect()
    toons = {r[0] for r in conn.execute(
        "SELECT DISTINCT toon FROM players WHERE name_norm = ? AND is_me = 0", (key,))}
    conn.close()
    for t in toons:
        if t in PULSE["by_toon"]:
            # plusieurs comptes portent ce nom (ex. « iiiiiiii ») : rien ne dit que c'est lui
            return PULSE["by_toon"][t], len(toons) == 1
    regions = {t.split("-")[0] for t in my_toons()}
    for t, kind in PULSE["by_name"].get(key, {}).items():
        if not regions or t.split("-")[0] in regions:
            return kind, False
    return None


# ==========================================================================
# MMR 1v1 (SC2Pulse)
# ==========================================================================
_MMR_CACHE = {}  # terme de recherche -> (horodatage, résultats)


def pulse_search(term):
    """Recherche SC2Pulse (nom, BattleTag ou lien de profil) : personnages et stats 1v1."""
    hit = _MMR_CACHE.get(term)
    if hit and time.time() - hit[0] < PULSE_MMR_CACHE_SEC:
        return hit[1]
    req = urllib.request.Request(PULSE_SEARCH_URL + urllib.parse.quote(term),
                                 headers={"User-Agent": "SC2 Scout"})
    with urllib.request.urlopen(req, timeout=8) as resp:
        data = json.loads(resp.read().decode("utf-8")) or []
    _MMR_CACHE[term] = (time.time(), data)
    return data


def _pulse_rating(entry):
    """(MMR, saison précédente ?) d'un résultat SC2Pulse, ou None s'il n'est pas classé."""
    for key, old in (("currentStats", False), ("previousStats", True)):
        rating = (entry.get(key) or {}).get("rating")
        if rating:
            return int(rating), old
    return None


def opponent_mmr(name, race=None, battletag=None, toon=None):
    """MMR 1v1 d'un adversaire selon SC2Pulse.

    Renvoie {"lo", "hi", "old", "sure", "n", "pro", "team", "peak"} ou None :
    - toon connu (déjà affronté) : compte exact, sure=True ;
    - sinon recherche par nom (et BattleTag s'il est connu), limitée à mes régions ;
      plusieurs homonymes -> fourchette lo..hi sur n comptes."""
    if toon and TOON_RE.match(toon):
        region, _, realm, bnet = toon.split("-")
        for e in pulse_search(f"https://starcraft2.blizzard.com/profile/{region}/{realm}/{bnet}"):
            ch = (e.get("members") or {}).get("character") or {}
            if str(ch.get("battlenetId")) == bnet and str(ch.get("realm")) == realm:
                r = _pulse_rating(e)
                return r and dict(_pulse_profile(e), lo=r[0], hi=r[0], old=r[1], sure=True, n=1)
    key = norm_name(name)
    if not key:
        return None
    disc = (battletag or "").lstrip("#")
    plain = CLAN_RE.sub("", name).strip()
    regions = {int(t.split("-")[0]) for t in my_toons()}

    def candidates(term, need_disc):
        out = []
        for e in pulse_search(term):
            m = e.get("members") or {}
            ch = m.get("character") or {}
            acc = m.get("account") or {}
            if (ch.get("tag") or "").casefold() != key:
                continue
            if regions and PULSE_REGIONS.get(ch.get("region")) not in regions:
                continue
            if need_disc and disc not in (str(ch.get("discriminator")),
                                          str(acc.get("discriminator"))):
                continue
            r = _pulse_rating(e)
            if r:
                out.append((r, m.get("raceGames") or {}, e))
        return out

    found = candidates(plain, bool(disc))
    if disc and not found:  # le discriminant est peut-être celui du BattleTag du compte
        found = candidates(f"{plain}#{disc}", False)
    if not found and disc:  # discriminant introuvable : on retombe sur les homonymes
        disc = ""
        found = candidates(plain, False)
    rk = race_key(race)
    if rk and len(found) > 1:  # homonymes : on garde ceux qui jouent surtout cette race
        same = [f for f in found if f[1] and race_key(max(f[1], key=f[1].get)) == rk]
        found = same or found
    if not found:
        return None
    vals = [f[0][0] for f in found]
    profile = _pulse_profile(found[0][2]) if len(found) == 1 else {}
    return dict(profile, lo=min(vals), hi=max(vals), old=all(f[0][1] for f in found),
                sure=bool(disc) and len(found) == 1, n=len(found))


def _pulse_profile(entry):
    """Joueur pro (pseudo, équipe) et meilleur MMR 1v1 atteint, d'après un résultat SC2Pulse."""
    m = entry.get("members") or {}
    return {"pro": m.get("proNickname"), "team": m.get("proTeam"), "peak": entry.get("ratingMax")}


def smurf_hint(mmr):
    """Texte d'alerte si le compte a déjà joué bien plus haut (smurf ou compte en chute)."""
    if not mmr or mmr.get("n") != 1 or not mmr.get("peak"):
        return None
    if mmr["peak"] - mmr["lo"] >= SMURF_GAP:
        return f"pic à {mmr['peak']} (actuellement {mmr['lo']})"
    return None


def enrich_card(card):
    """Copie de la carte complétée en tâche de fond : MMR 1v1 (clé "mmr" : dict ou None)
    et ouvertures habituelles (clé "openings" : dict ou None)."""
    try:
        mmr = opponent_mmr(card.get("lookup") or card["name"], card.get("race"),
                           card.get("battletag"), card.get("toon"))
    except Exception as e:
        log(f"SC2Pulse : MMR de {card['name']} indisponible : {e}")
        mmr = None
    try:
        openings = opponent_openings(card.get("lookup") or card["name"], card.get("race"),
                                     card.get("toon"))
    except Exception as e:
        log(f"Ouvertures de {card['name']} indisponibles : {e}")
        openings = None
    return dict(card, mmr=mmr, openings=openings)


# ==========================================================================
# Ouvertures (build order de l'adversaire, d'après tes replays)
# ==========================================================================
FRAMES_PER_SEC = 22.4                  # temps réel (horloge du jeu en LotV)
OPENING_SEC = 270                      # on n'analyse que les 4:30 premières minutes
TOWN_HALLS = ("CommandCenter", "Nexus", "Hatchery")
OPENING_ABBR = {
    "Barracks": "Rax", "CommandCenter": "CC", "Factory": "Factory", "Starport": "Starport",
    "Bunker": "Bunker", "EngineeringBay": "Ebay", "Refinery": "Gas", "Assimilator": "Gas",
    "Extractor": "Gas", "Gateway": "Gate", "Nexus": "Nexus", "CyberneticsCore": "Cyber",
    "Forge": "Forge", "PhotonCannon": "Cannon", "ShieldBattery": "Battery", "Stargate": "Stargate",
    "RoboticsFacility": "Robo", "TwilightCouncil": "Twilight", "DarkShrine": "DT shrine",
    "Hatchery": "Hatch", "SpawningPool": "Pool", "RoachWarren": "Roach warren",
    "BanelingNest": "Bane nest", "EvolutionChamber": "Evo", "SpineCrawler": "Spine",
}
PROXY_TYPES = ("Barracks", "Factory", "Starport", "Gateway", "Stargate", "RoboticsFacility",
               "Hatchery")


def read_opening_events(path, max_sec=OPENING_SEC):
    """Début du replay, décodé à la main (10 à 20 fois plus rapide que sc2reader complet).

    Renvoie [(frame, type, unité, joueur, x, y)] : type 1 = unité née, 6 = construction lancée."""
    import mpyq
    from sc2reader.decoders import BitPackedDecoder
    data = mpyq.MPQArchive(path).read_file("replay.tracker.events")
    if not data:
        return []
    dec = BitPackedDecoder(data)
    frame, out, max_frame = 0, [], max_sec * FRAMES_PER_SEC
    while not dec.done():
        dec._buffer.read(3)
        frame += dec.read_vint()
        dec._buffer.read(1)
        etype = dec.read_vint()
        ev = dec.read_struct()
        if frame > max_frame:
            break
        if etype in (1, 6):
            out.append((frame, etype, ev[2].decode("utf8", "replace"), ev[3], ev[5], ev[6]))
    return out


def classify_opening(race, pid, events, main, enemy_mains):
    """(étiquette, détail) de l'ouverture d'un joueur, ex. ("Hatch first · Roach",
    "Hatch 0:52 · Gas 1:00 · Pool 1:10 · Roach warren 2:40")."""
    builds = [(f / FRAMES_PER_SEC, n, x, y) for f, et, n, p, x, y in events
              if et == 6 and p == pid and n in OPENING_ABBR]
    units = [(f / FRAMES_PER_SEC, n) for f, et, n, p, x, y in events if et == 1 and p == pid and f]

    def proxied(x, y):  # plus près d'une base adverse que de la sienne
        if not main or not enemy_mains:
            return False
        d = lambda a: (a[0] - x) ** 2 + (a[1] - y) ** 2
        return min(d(e) for e in enemy_mains) < d(main)

    def times(name, before=OPENING_SEC):
        return [t for t, n, _, _ in builds if n == name and t <= before]

    def first(name, before=OPENING_SEC):
        return next(iter(times(name, before)), None)

    proxies = Counter(n for t, n, x, y in builds if t <= 180 and n in PROXY_TYPES and proxied(x, y))
    tags = []
    rk = race_key(race)
    if proxies:
        tags.append("Proxy " + " + ".join(
            f"{c} {OPENING_ABBR[n].lower()}" if c > 1 else OPENING_ABBR[n].lower()
            for n, c in proxies.most_common()))
    if rk == "terr":
        cc, rax = first("CommandCenter"), times("Barracks")
        if not proxies:
            if any(n == "Bunker" and t <= 240 and proxied(x, y) for t, n, x, y in builds):
                tags.append("Bunker rush")
            elif cc is not None and (not rax or cc < rax[0]):
                tags.append("CC first")
            elif cc is not None and cc <= 165:
                tags.append("Rax expand")
            elif cc is None:
                n = len(times("Barracks", 240))
                tags.append(f"1 base · {n} rax" if n >= 2 else "1 base")
            else:
                tags.append("Expand tardive")
        if any(n == "Reaper" and t <= 150 for t, n in units):
            tags.append("Reaper")
        tech = min(((first(n, 210), OPENING_ABBR[n]) for n in ("Factory", "Starport")
                    if first(n, 210) is not None), default=None)
        if tech and cc is None:
            tags.append(tech[1])
    elif rk == "prot":
        nexus, gate = first("Nexus"), first("Gateway")
        if not proxies:
            if any(n == "PhotonCannon" and t <= 240 and proxied(x, y) for t, n, x, y in builds):
                tags.append("Cannon rush")
            elif nexus is not None and (gate is None or nexus < gate):
                tags.append("Nexus first")
            elif nexus is not None and nexus <= 180:
                tags.append("Gate expand")
            elif nexus is None:
                n = len(times("Gateway", 240))
                tags.append(f"1 base · {n} gate" if n >= 2 else "1 base")
            else:
                tags.append("Expand tardive")
        tech = min(((first(n), lbl) for n, lbl in (("Stargate", "Stargate"),
                    ("RoboticsFacility", "Robo"), ("TwilightCouncil", "Twilight"),
                    ("DarkShrine", "DT")) if first(n) is not None), default=None)
        if tech:
            tags.append(tech[1])
    elif rk == "zerg":
        hatch, pool = first("Hatchery"), first("SpawningPool")
        if not proxies:
            if pool is not None and pool <= 35:
                tags.append("12 pool")
            elif pool is not None and (hatch is None or pool < hatch):
                tags.append("Pool first")
            elif hatch is not None:
                tags.append("Hatch first")
            if hatch is None and pool is not None:
                tags.append("1 base")
        if first("RoachWarren", 210) is not None:
            tags.append("Roach")
        if first("BanelingNest", 210) is not None:
            tags.append("Banes")
        if sum(1 for t, n in units if n == "Zergling" and t <= 150) >= 8:
            tags.append("Lings")
    detail = " · ".join(f"{OPENING_ABBR[n]} {fmt_dur(t)}" for t, n, _, _ in builds[:6])
    return " · ".join(tags), detail


def index_openings(conn, gid, path, replay=None):
    """Analyse et enregistre l'ouverture de chaque joueur d'une partie (une seule fois)."""
    try:
        r = replay or sc2reader.load_replay(path, load_level=2)
        humans = [p for p in r.players if getattr(p, "is_human", True)]
        if replay is None:  # SC2 réutilise les noms de fichiers : est-ce bien la même partie ?
            known = {t for (t,) in conn.execute("SELECT toon FROM players WHERE game_id = ?", (gid,))}
            if {getattr(p, "toon_handle", "") for p in humans} - known:
                raise FileNotFoundError("le fichier contient désormais une autre partie")
        events = read_opening_events(path)
        mains = {p: (x, y) for f, et, n, p, x, y in events if et == 1 and f == 0 and n in TOWN_HALLS}
        for p in humans:
            enemies = [mains[q.pid] for q in humans if q.team_id != p.team_id and q.pid in mains]
            label, detail = classify_opening(p.play_race, p.pid, events, mains.get(p.pid), enemies)
            conn.execute("INSERT OR REPLACE INTO openings VALUES (?,?,?,?)",
                         (gid, getattr(p, "toon_handle", ""), label, detail))
    except FileNotFoundError:  # replay supprimé ou nom de fichier réutilisé : fréquent, sans intérêt
        pass
    except Exception as e:  # replay illisible : on ne réessaie pas
        log(f"Ouverture non analysée ({os.path.basename(path)}) : {e}")
    conn.execute("UPDATE games SET openings = 1 WHERE id = ?", (gid,))


def backfill_openings(budget_sec=3.0):
    """Analyse les ouvertures des parties déjà indexées, des plus récentes aux plus anciennes.
    Renvoie True s'il en reste."""
    with SCAN_LOCK:
        conn = db_connect()
        rows = conn.execute("""SELECT id, path FROM games WHERE openings = 0 AND path IS NOT NULL
                               ORDER BY date DESC LIMIT 100""").fetchall()
        start = time.time()
        for gid, path in rows:
            index_openings(conn, gid, path)
            if time.time() - start > budget_sec:
                break
        conn.commit()
        left = conn.execute("SELECT COUNT(*) FROM games WHERE openings = 0").fetchone()[0]
        conn.close()
    return left > 0


def opponent_openings(name, race=None, toon=None):
    """Ouvertures de l'adversaire contre moi : {"top": [(étiquette, nb)], "n", "last"} ou None.

    toon : son compte s'il est connu ; race : ne garde que les parties dans cette race."""
    conn = db_connect()
    rows = conn.execute("""
        SELECT g.id, g.path, g.openings, p.toon, p.race, o.label, o.detail
        FROM players p
        JOIN games g ON g.id = p.game_id
        JOIN players me ON me.game_id = p.game_id AND me.is_me = 1 AND me.team != p.team
        LEFT JOIN openings o ON o.game_id = p.game_id AND o.toon = p.toon
        WHERE p.name_norm = ? AND p.is_me = 0 AND g.duration >= ?
        ORDER BY g.date DESC""", (norm_name(name), MIN_GAME_SEC)).fetchall()
    rk = race_key(race)
    rows = [r for r in rows if (not toon or r[3] == toon) and (not rk or race_key(r[4]) == rk)][:15]
    todo = [r for r in rows if not r[2]]
    if todo:  # parties pas encore analysées par la tâche de fond : on le fait tout de suite
        for r in todo:
            index_openings(conn, r[0], r[1])
        conn.commit()
        conn.close()
        return opponent_openings(name, race, toon)  # elles sont maintenant marquées analysées
    conn.close()
    found = [(r[5], r[6]) for r in rows if r[5]]
    if not found:
        return None
    return {"top": Counter(l for l, _ in found).most_common(3), "n": len(found), "last": found[0][1]}


# ==========================================================================
# Statistiques
# ==========================================================================
def my_names():
    conn = db_connect()
    names = {r[0] for r in conn.execute("SELECT DISTINCT name_norm FROM players WHERE is_me=1")}
    conn.close()
    return names


def race_key(race):
    """'Terr' (API) / 'Terran' (replay) -> 'terr' ; None si inconnue ou aléatoire."""
    k = (race or "").strip()[:4].casefold()
    return k if k in ("terr", "prot", "zerg") else None


def player_stats(name, race=None):
    """Historique d'un joueur par rapport à moi : contre moi et avec moi.

    race : ne garde que les parties où il jouait cette race (sert à séparer les homonymes)."""
    conn = db_connect()
    rows = conn.execute("""
        SELECT g.date, g.duration, g.map, g.game_type,
               p.name, p.toon, p.race, p.team, me.team, me.result
        FROM players p
        JOIN games g ON g.id = p.game_id
        JOIN players me ON me.game_id = p.game_id AND me.is_me = 1
        WHERE p.name_norm = ? AND p.is_me = 0 AND g.duration >= ?
        ORDER BY g.date DESC""", (norm_name(name), MIN_GAME_SEC)).fetchall()
    conn.close()

    def summarize(games):
        if not games:
            return None
        wins = sum(1 for g in games if g["my_result"] == "Win")
        # pas de victoire enregistrée (partie quittée avant la fin, résultat inconnu) = défaite
        losses = sum(1 for g in games if g["my_result"] != "Win")
        durs = [g["duration"] for g in games]
        short = [g for g in games if g["duration"] < RUSH_SECONDS]
        loss_durs = [g["duration"] for g in games if g["my_result"] != "Win"]
        return {
            "n": len(games), "wins": wins, "losses": losses,
            "winrate": 100.0 * wins / max(1, wins + losses),
            "avg": sum(durs) / len(durs), "min": min(durs),
            "short": len(short), "short_lost": sum(1 for g in short if g["my_result"] != "Win"),
            "avg_loss": sum(loss_durs) / len(loss_durs) if loss_durs else None,
            "races": Counter(g["race"] for g in games),
            "recent": games[:RECENT_GAMES],
        }

    games = [dict(date=r[0], duration=r[1], map=r[2], type=r[3], name=r[4], toon=r[5],
                  race=r[6], opponent=(r[7] != r[8]), my_result=r[9]) for r in rows]
    if race_key(race):
        games = [g for g in games if race_key(g["race"]) == race_key(race)]
    return {
        "name": name,
        "toons": len({g["toon"] for g in games}),
        "vs_toons": len({g["toon"] for g in games if g["opponent"]}),
        "vs": summarize([g for g in games if g["opponent"]]),
        "with": summarize([g for g in games if not g["opponent"]]),
    }


def day_summary(now=None):
    """Bilan du jour (depuis 5 h) : « 5V 3D · MMR 4V4 3912 (+62) ».

    Le MMR vient des replays : celui du début de ta dernière partie classée, comparé à celui de
    ta première partie du jour dans le même mode (le plus joué aujourd'hui)."""
    now = now or datetime.now().astimezone()
    start = now.replace(hour=5, minute=0, second=0, microsecond=0)
    if now < start:
        start -= timedelta(days=1)
    conn = db_connect()
    rows = conn.execute("""
        SELECT g.date, g.game_type, g.is_ladder, me.result, me.mmr FROM games g
        JOIN players me ON me.game_id = g.id AND me.is_me = 1
        WHERE g.duration >= ? ORDER BY g.date""", (MIN_GAME_SEC,)).fetchall()
    conn.close()
    today = [r for r in rows if r[0] and datetime.fromisoformat(r[0]) >= start]
    if not today:
        return "aucune partie aujourd'hui"
    wins = sum(1 for r in today if r[3] == "Win")
    text = f"{wins}V {len(today) - wins}D"
    ladder = [r for r in today if r[2] and r[4]]
    if ladder:
        queue = Counter(r[1] for r in ladder).most_common(1)[0][0]
        mmrs = [r[4] for r in ladder if r[1] == queue]
        delta = mmrs[-1] - mmrs[0]
        text += f" · MMR {queue.upper()} {mmrs[-1]}" + (f" ({delta:+d})" if len(mmrs) > 1 else "")
    return text


def fold_name(name):
    """Nom pour la comparaison : sans clan, sans casse, sans accents."""
    import unicodedata
    s = unicodedata.normalize("NFKD", norm_name(name))
    return "".join(c for c in s if not unicodedata.combining(c))


_OPP_INDEX = {"t": 0, "rows": []}


def opponent_index():
    """Adversaires déjà affrontés : [(nom affiché, nom replié, nb de parties)] (cache 30 s)."""
    if time.time() - _OPP_INDEX["t"] > 30:
        conn = db_connect()
        rows = conn.execute("""
            SELECT p.name, COUNT(*), MAX(g.date) FROM players p
            JOIN games g ON g.id = p.game_id
            JOIN players me ON me.game_id = p.game_id AND me.is_me = 1 AND me.team != p.team
            WHERE p.is_me = 0 AND g.duration >= ?
            GROUP BY p.name_norm ORDER BY COUNT(*) DESC""", (MIN_GAME_SEC,)).fetchall()
        conn.close()
        _OPP_INDEX["rows"] = [(CLAN_RE.sub("", r[0]).strip(), fold_name(r[0]), r[1]) for r in rows]
        _OPP_INDEX["t"] = time.time()
    return _OPP_INDEX["rows"]


def suggest_players(query, limit=8):
    """Recherche tolérante : nom exact, début du nom, contenu dans le nom, puis ressemblance
    (fautes de frappe). Renvoie [(nom, nb de parties)], les plus pertinents d'abord."""
    import difflib
    q = fold_name(query)
    if not q:
        return []
    scored = []
    for name, key, n in opponent_index():
        if key == q:
            score = 4.0
        elif key.startswith(q):
            score = 3.0
        elif q in key:
            score = 2.0
        else:
            sm = difflib.SequenceMatcher(None, q, key)
            if sm.real_quick_ratio() < 0.5 and len(q) >= len(key):
                continue
            score = sm.ratio()
            if len(q) >= 3:  # début du nom tapé avec une faute
                score = max(score, difflib.SequenceMatcher(None, q, key[:len(q)]).ratio() * 0.95)
            if score < 0.66:
                continue
        scored.append((score, n, name))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    return [(name, n) for _, n, name in scored[:limit]]


def opponent_card(name, race_now=None, battletag=None):
    """Résumé simple d'un adversaire pour l'affichage.

    Si plusieurs comptes différents portent ce nom (pseudos « code-barres » comme iiiiiiii),
    on ne garde que les parties où il jouait la race annoncée et on le signale."""
    stats = player_stats(name)
    card = {"name": CLAN_RE.sub("", name).strip(), "race": race_now, "n": 0,
            "cheat": cheat_flag(name), "battletag": battletag, "multi": None}
    if stats["vs_toons"] > 1:
        filtered = bool(race_key(race_now))
        if filtered:
            stats = player_stats(name, race_now)
        card["multi"] = (stats["vs_toons"] if not filtered else player_stats(name)["vs_toons"],
                         race_now if filtered else None)
    vs = stats["vs"]
    card["lookup"] = name
    if vs and stats["vs_toons"] == 1:  # compte déjà affronté et sans ambiguïté
        card["toon"] = vs["recent"][0]["toon"]
    if vs:
        card.update(n=vs["n"], wins=vs["wins"], losses=vs["losses"], avg=vs["avg"],
                    rush=vs["short"] >= 2 and vs["short"] / vs["n"] >= 0.4)
    return card


def game_cards(api_players):
    """Cartes des ADVERSAIRES uniquement (les partenaires sont ignorés)."""
    mine = my_names()
    humans = [p for p in api_players if p.get("type") == "user"] or api_players
    me = next((p for p in humans if norm_name(p["name"]) in mine), None)
    half = len(api_players) // 2

    def team_of(p):  # heuristique : les ids 1..n/2 forment l'équipe 1
        return 1 if p.get("id", 0) <= half else 2

    opponents = [p for p in humans if p is not me and (me is None or team_of(p) != team_of(me))]
    tags = lobby_battletags()
    return [opponent_card(p["name"], p.get("race"), battletag_for(p["name"], tags))
            for p in opponents]


# ==========================================================================
# Fichier de lobby (BattleTags complets, ex. « iiiiiiii#2847 »)
# ==========================================================================
# SC2 écrit un fichier temporaire *.battlelobby au chargement d'une partie, qui contient
# les BattleTags. Son emplacement exact varie : on cherche dans les dossiers temporaires de SC2.
BATTLETAG_RE = re.compile(rb"([^\x00-\x20#<>\[\]]{1,24})#(\d{3,6})")


def lobby_temp_dirs():
    tmp = os.environ.get("TEMP") or os.path.join(os.environ.get("LOCALAPPDATA", ""), "Temp")
    seen, out = set(), []
    for name in ("StarCraft II", "Starcraft II"):
        d = os.path.join(tmp, name)
        k = os.path.normcase(os.path.realpath(d))
        if k not in seen and os.path.isdir(d):
            seen.add(k)
            out.append(d)
    return out


def find_lobby_files(max_age=6 * 3600):
    files = []
    for d in lobby_temp_dirs():
        files += glob.glob(os.path.join(d, "**", "*.battlelobby"), recursive=True)
    now = time.time()
    files = [f for f in files if now - os.path.getmtime(f) < max_age]
    return sorted(files, key=os.path.getmtime, reverse=True)


def lobby_battletags():
    """BattleTags trouvés dans le fichier de lobby le plus récent : [(nom, '#1234')]."""
    files = find_lobby_files()
    if not files:
        return []
    try:
        with open(files[0], "rb") as f:
            data = f.read()
    except OSError as e:
        log(f"Lobby : lecture impossible de {files[0]} : {e}")
        return []
    tags = []
    for m in BATTLETAG_RE.finditer(data):
        try:
            name = m.group(1).decode("utf-8")
        except UnicodeDecodeError:
            continue
        t = (name, "#" + m.group(2).decode())
        if t not in tags:
            tags.append(t)
    return tags


def battletag_for(name, tags):
    """Discriminant du BattleTag d'un joueur, s'il n'y a qu'un candidat pour son nom."""
    key = norm_name(name)
    # l'octet de longueur qui précède le nom dans le fichier peut être un caractère imprimable
    found = {d for n, d in tags
             if norm_name(n) == key or (n.casefold().endswith(key) and len(n) - len(key) <= 2)}
    return found.pop() if len(found) == 1 else None


def capture_lobby_debug():
    """Copie le fichier de lobby dans lobby_debug/ pour analyse (et journalise son contenu)."""
    import shutil
    dirs = lobby_temp_dirs()
    if not dirs:
        log("Lobby : aucun dossier temporaire StarCraft II trouvé")
        return
    listing = []
    for d in dirs:
        for root, _, names in os.walk(d):
            listing += [os.path.relpath(os.path.join(root, n), d) for n in names]
    log(f"Lobby : fichiers temporaires SC2 : {listing[:40]}")
    files = find_lobby_files()
    if not files:
        log("Lobby : aucun fichier .battlelobby récent")
        return
    os.makedirs(LOBBY_DEBUG_DIR, exist_ok=True)
    dst = os.path.join(LOBBY_DEBUG_DIR, time.strftime("%Y%m%d-%H%M%S") + ".battlelobby")
    try:
        shutil.copy2(files[0], dst)
    except OSError as e:
        log(f"Lobby : copie impossible : {e}")
        return
    with open(dst, "rb") as f:
        data = f.read()
    toons = sorted({m.decode() for m in re.findall(rb"\d-S2-\d-\d{3,12}", data)})
    log(f"Lobby : {files[0]} -> {dst} ({len(data)} octets) ; BattleTags {lobby_battletags()} ;"
        f" toons {toons}")


# ==========================================================================
# Lancement de StarCraft II (via Battle.net : insensible aux mises à jour du jeu)
# ==========================================================================
def _uninstall_location(display_name):
    """Dossier d'installation d'un programme d'après le registre Windows."""
    import winreg
    roots = [(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
             (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
             (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall")]
    for hive, path in roots:
        try:
            with winreg.OpenKey(hive, path) as key:
                for i in range(winreg.QueryInfoKey(key)[0]):
                    try:
                        with winreg.OpenKey(key, winreg.EnumKey(key, i)) as sub:
                            if winreg.QueryValueEx(sub, "DisplayName")[0] == display_name:
                                return winreg.QueryValueEx(sub, "InstallLocation")[0]
                    except OSError:
                        continue
        except OSError:
            continue
    return None


def find_battlenet():
    candidates = []
    loc = _uninstall_location("Battle.net")
    if loc:
        candidates.append(os.path.join(loc, "Battle.net.exe"))
    for env in ("ProgramFiles(x86)", "ProgramFiles"):
        if os.environ.get(env):
            candidates.append(os.path.join(os.environ[env], "Battle.net", "Battle.net.exe"))
    return next((c for c in candidates if os.path.isfile(c)), None)


def sc2_running():
    import subprocess
    try:
        out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True, timeout=10,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    out = (out or b"").decode("ascii", "replace")
    return any(n in out for n in ('"SC2_x64.exe"', '"SC2.exe"'))


def launch_sc2():
    """Lance SC2 par Battle.net (« launch S2 ») : Battle.net gère les mises à jour et le
    chemin de l'exe du jeu, qui change à chaque version. Renvoie un message d'état."""
    import subprocess
    if sc2_running():
        return "StarCraft II est déjà lancé"
    bn = find_battlenet()
    if bn:
        subprocess.Popen(f'"{bn}" --exec="launch S2"', cwd=os.path.dirname(bn))
        return "Lancement de StarCraft II via Battle.net…"
    sc2_dir = _uninstall_location("StarCraft II")
    launcher = os.path.join(sc2_dir, "StarCraft II.exe") if sc2_dir else None
    if launcher and os.path.isfile(launcher):
        subprocess.Popen([launcher], cwd=sc2_dir)
        return "Lancement de StarCraft II…"
    os.startfile("battlenet://S2")  # au pire : ouvre Battle.net sur la page du jeu
    return "Battle.net introuvable : ouverture du lien battlenet://S2"


# ==========================================================================
# Surveillance du client SC2
# ==========================================================================
def fetch_game():
    with urllib.request.urlopen(API_URL, timeout=3) as resp:
        return json.loads(resp.read().decode("utf-8"))


class GameWatcher(threading.Thread):
    def __init__(self, events, coach=None):
        super().__init__(daemon=True)
        self.events = events
        self.coach = coach
        self.current = None
        self.hidden = False
        self.connected = None
        self.last_t = 0

    def run(self):
        while True:
            try:
                data = fetch_game()
                if self.connected is not True:
                    self.connected = True
                    self.events.put(("status_api", True))
            except Exception:
                if self.connected is not False:
                    self.connected = False
                    self.events.put(("status_api", False))
                time.sleep(3)
                continue
            players = data.get("players") or []
            t = data.get("displayTime") or 0
            # une partie terminée reste visible dans l'API jusqu'à la suivante : on l'ignore
            finished = any(p.get("result") not in (None, "Undecided") for p in players)
            in_game = bool(players) and not data.get("isReplay") and not finished
            if self.coach:
                try:
                    self.coach.update(t if in_game else None)
                except Exception as e:
                    log(f"Erreur guide build order : {e}")
            if not in_game:
                if self.current is not None:
                    log("Fin de partie / retour au menu")
                    self.current = None
                    self.events.put(("hide", None))
            else:
                key = tuple(sorted(p.get("name", "") for p in players))
                # nouvelle partie : autres joueurs, ou chrono revenu en arrière (revanche)
                if key != self.current or t < self.last_t:
                    self.current = key
                    self.hidden = False
                    log(f"Nouvelle partie détectée (t={t}) : {json.dumps(players, ensure_ascii=False)}")
                    try:
                        capture_lobby_debug()
                    except Exception as e:
                        log(f"Lobby : erreur {e}")
                    try:
                        # inclut la partie qui vient de se terminer ; sans attendre une indexation
                        # déjà en cours (première vérification des replays : jusqu'à 2 min)
                        scan_replays(blocking=False)
                    except Exception as e:
                        log(f"Erreur d'indexation : {e}")
                    self.events.put(("game", players))
                elif not self.hidden and t > HIDE_OVERLAY_AFTER_SEC:
                    self.hidden = True
                    self.events.put(("hide", None))
            self.last_t = t
            time.sleep(POLL_API_SEC)


# ==========================================================================
# Mise à jour automatique depuis les releases GitHub
# ==========================================================================
def parse_version(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or ""))[:3]


def cleanup_old_exe():
    """Supprime l'ancien exe laissé par une mise à jour (verrouillé quelques secondes)."""
    if not getattr(sys, "frozen", False):
        return
    old = sys.executable + ".old"
    for _ in range(20):
        if not os.path.exists(old):
            return
        try:
            os.remove(old)
            log("Mise à jour : ancien exe supprimé")
            return
        except OSError:
            time.sleep(3)


def download_update():
    """Télécharge l'exe de la dernière release si elle est plus récente. Renvoie (version, chemin)."""
    req = urllib.request.Request(GITHUB_LATEST_URL, headers={
        "User-Agent": "SC2Scout-updater", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        rel = json.loads(resp.read().decode("utf-8"))
    tag = rel.get("tag_name", "")
    if parse_version(tag) <= parse_version(VERSION):
        return None
    debug = "debug" in os.path.basename(sys.executable).casefold()
    asset = next((a for a in rel.get("assets", [])
                  if a["name"].casefold().endswith(".exe")
                  and ("debug" in a["name"].casefold()) == debug), None)
    if not asset:
        log(f"Mise à jour {tag} : aucun exe correspondant dans la release")
        return None
    new = sys.executable + ".new"
    log(f"Mise à jour : téléchargement de {tag} ({asset['name']})")
    req = urllib.request.Request(asset["browser_download_url"], headers={"User-Agent": "SC2Scout-updater"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(new, "wb") as f:
        while True:
            chunk = resp.read(1 << 16)
            if not chunk:
                break
            f.write(chunk)
    if os.path.getsize(new) != asset.get("size", os.path.getsize(new)):
        os.remove(new)
        raise OSError("téléchargement incomplet")
    return tag, new


class UpdateWatcher(threading.Thread):
    """Vérifie les releases GitHub au démarrage puis toutes les 6 h (exe uniquement)."""

    def __init__(self, events):
        super().__init__(daemon=True)
        self.events = events

    def run(self):
        cleanup_old_exe()
        if not getattr(sys, "frozen", False):
            return
        if not _writable(os.path.dirname(sys.executable)):
            log("Mise à jour automatique impossible : dossier de l'exe non inscriptible")
            return
        while True:
            try:
                res = download_update()
                if res:
                    self.events.put(("update_ready", res))
                    return
            except Exception as e:
                log(f"Vérification des mises à jour impossible : {e}")
            time.sleep(UPDATE_CHECK_SEC)


def apply_update(new):
    """Remplace l'exe en cours (Windows permet de renommer un exe lancé) et relance."""
    import subprocess
    exe = sys.executable
    old = exe + ".old"
    if os.path.exists(old):
        os.remove(old)
    os.replace(exe, old)
    try:
        os.replace(new, exe)
    except OSError:
        os.replace(old, exe)
        raise
    env = {k: v for k, v in os.environ.items() if not k.startswith(("_PYI", "_MEI"))}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"  # sinon le nouvel exe réutilise notre dossier temporaire
    subprocess.Popen([exe], env=env, cwd=os.path.dirname(exe), close_fds=True,
                     creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)


class ReplayWatcher(threading.Thread):
    def __init__(self, events):
        super().__init__(daemon=True)
        self.events = events

    def run(self):
        while True:
            try:
                added, total = scan_replays(lambda m: self.events.put(("status_db", m)))
                if added:
                    log(f"{added} replay(s) ajouté(s), {total} au total")
                self.events.put(("status_db", f"{total} parties indexées"))
                self.events.put(("status_day", day_summary()))
            except Exception as e:
                log(f"Erreur d'indexation : {e}")
            # ouvertures des anciennes parties, par petits lots (sans bloquer l'indexation en partie)
            until = time.time() + SCAN_REPLAYS_SEC
            try:
                while time.time() < until and not REPLAY_WAKE.is_set() and backfill_openings():
                    time.sleep(0.3)
            except Exception as e:
                log(f"Erreur d'analyse des ouvertures : {e}")
            REPLAY_WAKE.wait(max(0, until - time.time()))
            REPLAY_WAKE.clear()


# ==========================================================================
# Build orders (Spawning Tool) + guide vocal
# ==========================================================================
ST_BASE = "https://lotv.spawningtool.com"
ST_MATCHUPS = ["Tous", "TvX", "TvP", "TvT", "TvZ", "PvX", "PvP", "PvT", "PvZ",
               "ZvX", "ZvP", "ZvT", "ZvZ"]
ST_TYPES = {"Tous": "", "Cheese": "1", "All-In": "2", "Timing Attack": "3", "Economic": "4"}
ST_SORTS = {"Populaires": "h", "Mieux notés": "t", "Récents": "r"}
TAG_RE = re.compile(r"<[^>]+>")


ST_UA = "Mozilla/5.0 (SC2 Scout)"


def http_get(url, timeout=20, session=None):
    headers = {"User-Agent": ST_UA}
    if session:
        headers["Cookie"] = f"sessionid={session}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


# --- compte Spawning Tool (pour les favoris) : seul le cookie de session est conservé,
#     dans un fichier à part (à ne pas partager), jamais le mot de passe.
def st_session_file():
    return os.path.join(BASE_DIR, "spawningtool_session.json")


def st_load_session():
    try:
        with open(st_session_file(), encoding="utf-8") as f:
            d = json.load(f)
        return d.get("sessionid"), d.get("user", "")
    except (OSError, ValueError):
        return None, ""


def st_save_session(sessionid, user=""):
    path = st_session_file()
    if sessionid:
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"sessionid": sessionid, "user": user}, f)
    elif os.path.exists(path):
        os.remove(path)


def st_login(user, password):
    """Connexion au site ; renvoie le cookie de session. Le mot de passe n'est pas conservé."""
    import http.cookiejar
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    opener.addheaders = [("User-Agent", ST_UA)]
    url = ST_BASE + "/accounts/login/"
    page = opener.open(url, timeout=20).read().decode("utf-8", "replace")
    tok = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', page)
    if not tok:
        raise ValueError("Page de connexion Spawning Tool inattendue")
    data = urllib.parse.urlencode({"csrfmiddlewaretoken": tok.group(1), "login": user,
                                   "password": password, "remember": "on"}).encode()
    req = urllib.request.Request(url, data=data, headers={"Referer": url})
    body = opener.open(req, timeout=20).read().decode("utf-8", "replace")
    sid = next((c.value for c in jar if c.name == "sessionid"), None)
    if not sid:
        if "not correct" in body:
            raise ValueError("Identifiant ou mot de passe incorrect")
        raise ValueError("Connexion refusée par Spawning Tool")
    return sid


def st_favorites_query(session):
    """Paramètres de l'URL « Favorite Builds », lus sur le site une fois connecté."""
    page = http_get(ST_BASE + "/build/", session=session)
    if "/accounts/logout/" not in page:
        raise ValueError("Session Spawning Tool expirée : reconnecte-toi")
    m = re.search(r'href="([^"]*)"[^>]*>\s*(?:<[^>]+>\s*)*Favorite Builds', page)
    href = html.unescape(m.group(1)) if m else ""
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(href).query) if "?" in href else {}
    return {k: v[0] for k, v in query.items()} or {"fav": "True"}


def html_text(fragment):
    text = " ".join(html.unescape(TAG_RE.sub(" ", fragment)).split())
    return text.replace(" ,", ",")


def list_builds(matchup="Tous", build_type="Tous", sort="Populaires", page=1, fav_session=None):
    """Liste des builds Spawning Tool : [{id, title, author, matchup, type, difficulty, rating, votes}].
    fav_session : cookie de session -> uniquement les favoris du compte."""
    path = "/build/" if matchup == "Tous" else f"/build/{matchup.lower()}/"
    params = {"sort_by": ST_SORTS.get(sort, "h"), "p": page}
    if ST_TYPES.get(build_type):
        params["build_type"] = ST_TYPES[build_type]
    if fav_session:
        params.update(st_favorites_query(fav_session))
    page_html = http_get(ST_BASE + path + "?" + urllib.parse.urlencode(params), session=fav_session)
    builds = []
    for row in re.findall(r"<tr>(.*?)</tr>", page_html, re.S):
        m = re.search(r'href="/build/(\d+)/"', row)
        cells = re.findall(r"<td>(.*?)</td>", row, re.S)
        if not m or len(cells) < 5:
            continue
        title = re.search(r"<b>(.*?)</b>", cells[1], re.S)
        author = re.search(r"Created by(.*?),\s*Updated", cells[1], re.S)
        kind = [html_text(x) for x in cells[3].split("<br />")]
        rating = re.search(r"(\d+)%", cells[4])
        votes = re.search(r"(\d+)\s*votes", cells[4])
        builds.append({
            "id": m.group(1),
            "title": html_text(title.group(1)) if title else "?",
            "author": html_text(author.group(1)) if author else "",
            "matchup": html_text(cells[2]),
            "type": kind[0] if kind else "",
            "difficulty": kind[1] if len(kind) > 1 else "",
            "rating": f"{rating.group(1)}%" if rating else "",
            "votes": int(votes.group(1)) if votes else 0,
        })
    return builds


def parse_time(txt):
    parts = [int(x) for x in re.findall(r"\d+", txt)]
    sec = 0
    for x in parts:
        sec = sec * 60 + x
    return sec


def load_build(ref):
    """ref = lien Spawning Tool ou numéro. Renvoie (id, titre, étapes)."""
    m = re.search(r"(\d+)", ref or "")
    if not m:
        raise ValueError("Lien de build order invalide")
    bid = m.group(1)
    page_html = http_get(f"{ST_BASE}/build/{bid}/")
    t = re.search(r"<title>(?:Spawning Tool:\s*)?(.*?)</title>", page_html, re.S)
    title = html_text(t.group(1)) if t else f"Build {bid}"
    steps = []
    for table in re.findall(r'<table[^>]*class="build-table"[^>]*>(.*?)</table>', page_html, re.S):
        for row in re.findall(r"<tr>(.*?)</tr>", table, re.S):
            cells = re.findall(r"<td>(.*?)</td>", row, re.S)
            if len(cells) < 3 or not re.search(r"\d+:\d+", cells[1]):
                continue
            parts = [(k, html_text(v)) for k, v in
                     re.findall(r'<span class="(\w+)">(.*?)</span>', cells[2], re.S)]
            steps.append({
                "supply": html_text(cells[0]),
                "time": parse_time(html_text(cells[1])),
                "action": html_text(cells[2]),
                "parts": parts,
                "note": html_text(cells[3]) if len(cells) > 3 else "",
            })
    if not steps:
        raise ValueError("Aucune étape trouvée dans ce build order")
    steps.sort(key=lambda s: s["time"])
    return bid, title, steps


def spoken_name(name):
    m = re.match(r"(.*?)\s*x(\d+)$", name)
    return f"{m.group(2)} {m.group(1)}" if m else name


def step_speech(step, buildings_only=False, with_note=False):
    parts = step["parts"]
    if buildings_only:
        parts = [p for p in parts if p[0] == "Building"]
        if not parts:
            return ""
    text = ", ".join(spoken_name(n) for _, n in parts) if parts else step["action"]
    if with_note and step["note"]:
        text += ". " + step["note"]
    return text


class Speaker:
    """Synthèse vocale Windows (System.Speech) via un PowerShell resté ouvert : rien à installer."""
    SCRIPT = r"""
[Console]::InputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
while ($true) {
  $l = [Console]::In.ReadLine()
  if ($l -eq $null) { break }
  if ($l.StartsWith('#voice ')) {
    try { $s.SelectVoiceByHints('NotSet', 'NotSet', 0, [Globalization.CultureInfo]$l.Substring(7)) } catch {}
  } elseif ($l.StartsWith('#rate ')) { $s.Rate = [int]$l.Substring(6)
  } elseif ($l.StartsWith('#stop')) { $s.SpeakAsyncCancelAll()
  } elseif ($l) { $s.SpeakAsync($l) | Out-Null }
}
"""

    def __init__(self):
        self.proc = None
        self.lock = threading.Lock()
        self.culture = "en-US"
        self.rate = 1

    def _send(self, line):
        import base64
        import subprocess
        with self.lock:
            if self.proc is None or self.proc.poll() is not None:
                enc = base64.b64encode(self.SCRIPT.encode("utf-16-le")).decode()
                self.proc = subprocess.Popen(
                    ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                self.proc.stdin.write(f"#voice {self.culture}\n#rate {self.rate}\n".encode("utf-8"))
            self.proc.stdin.write((" ".join(line.split()) + "\n").encode("utf-8"))
            self.proc.stdin.flush()

    def say(self, text):
        if text:
            try:
                self._send(text)
            except OSError as e:
                log(f"Voix indisponible : {e}")
                self.proc = None

    def set_voice(self, culture):
        self.culture = culture
        if self.proc is not None:
            self.say(f"#voice {culture}")

    def stop(self):
        if self.proc is not None:
            self.say("#stop")


class BuildCoach:
    """Annonce vocalement chaque étape du build order au bon moment de la partie."""

    def __init__(self, speaker, events):
        self.speaker = speaker
        self.events = events
        self.lock = threading.Lock()
        self.steps, self.title = [], ""
        self.enabled = True
        self.lead = 3            # annonce N secondes avant le timing
        self.buildings_only = False
        self.with_notes = False
        self.idx = 0
        self.last_t = None

    def set_build(self, title, steps):
        with self.lock:
            self.title, self.steps = title, steps
            self.idx, self.last_t = 0, None

    def update(self, t):
        """t = temps de jeu en secondes, ou None hors partie."""
        with self.lock:
            if t is None:
                self.last_t = None
                return
            if self.last_t is None or t < self.last_t - 1:  # nouvelle partie / revanche
                self.idx = 0
                # partie déjà commencée : on saute ce qui est largement dépassé
                while self.idx < len(self.steps) and self.steps[self.idx]["time"] - self.lead < t - 5:
                    self.idx += 1
                self.events.put(("bo_step", self.idx))
            self.last_t = t
            due = []
            while self.idx < len(self.steps) and self.steps[self.idx]["time"] - self.lead <= t:
                due.append(self.steps[self.idx])
                self.idx += 1
            if not due:
                return
            self.events.put(("bo_step", self.idx))
            if self.enabled:
                texts = [step_speech(s, self.buildings_only, self.with_notes) for s in due]
                self.speaker.say(". ".join(x for x in texts if x))


# ==========================================================================
# Interface (style "console de commandement" bleu nuit / cyan)
# ==========================================================================
COLORS = {
    "bg": "#03070d", "panel": "#0a1422", "panel2": "#0e1c2e", "border": "#1d4a6e",
    "border_hi": "#3aa0d8", "accent": "#5fd0ff", "fg": "#d6e6f5", "title": "#5fd0ff",
    "dim": "#6f88a3", "gold": "#f0c060", "good": "#58e08a", "bad": "#ff5d5d",
    "warn": "#ffb347", "neutral": "#d6e6f5", "btn": "#0f2a44", "btn_hi": "#174a72",
    "select": "#164a72", "danger_bg": "#3a0d12",
}
RACE_COLORS = {"terr": "#4aa3ff", "zerg": "#c070ff", "prot": "#f5c542", "rand": "#b0b8c0"}
FONT = "Segoe UI"


def race_color(race):
    return RACE_COLORS.get((race or "")[:4].lower(), COLORS["border_hi"])


def font(size, weight="normal"):
    return (FONT, size, weight)


def setup_style(root):
    """Thème sombre façon interface de jeu de stratégie (ttk 'clam' recoloré)."""
    global FONT
    import tkinter.font as tkfont
    fams = set(tkfont.families(root))
    FONT = "Bahnschrift" if "Bahnschrift" in fams else "Segoe UI"
    C = COLORS
    st = ttk.Style(root)
    st.theme_use("clam")
    st.configure(".", background=C["panel"], foreground=C["fg"], fieldbackground=C["panel2"],
                 bordercolor=C["border"], lightcolor=C["border"], darkcolor=C["border"],
                 troughcolor=C["panel"], focuscolor=C["accent"], font=font(10))
    st.configure("Treeview", background=C["panel"], fieldbackground=C["panel"], foreground=C["fg"],
                 rowheight=26, borderwidth=0, font=font(10))
    st.map("Treeview", background=[("selected", C["select"])], foreground=[("selected", "#ffffff")])
    st.configure("Treeview.Heading", background=C["btn"], foreground=C["accent"], relief="flat",
                 font=font(9, "bold"), padding=(6, 5), bordercolor=C["border"])
    st.map("Treeview.Heading", background=[("active", C["btn_hi"])])
    for w in ("TCombobox", "TEntry", "TSpinbox"):
        st.configure(w, fieldbackground=C["panel2"], foreground=C["fg"], background=C["btn"],
                     arrowcolor=C["accent"], insertcolor=C["accent"], padding=4,
                     bordercolor=C["border"], lightcolor=C["border"], darkcolor=C["border"])
        st.map(w, fieldbackground=[("readonly", C["panel2"])], foreground=[("readonly", C["fg"])],
               bordercolor=[("focus", C["border_hi"])], lightcolor=[("focus", C["border_hi"])],
               selectbackground=[("readonly", C["panel2"])], selectforeground=[("readonly", C["fg"])])
    st.configure("Vertical.TScrollbar", background=C["btn"], troughcolor=C["panel"],
                 arrowcolor=C["accent"], bordercolor=C["panel"], gripcount=0)
    st.map("Vertical.TScrollbar", background=[("active", C["btn_hi"])])
    root.option_add("*TCombobox*Listbox.background", C["panel2"])
    root.option_add("*TCombobox*Listbox.foreground", C["fg"])
    root.option_add("*TCombobox*Listbox.selectBackground", C["select"])
    root.option_add("*TCombobox*Listbox.font", font(10))


def make_button(master, text, command, primary=False, width=None):
    C = COLORS
    b = tk.Label(master, text=text.upper(), bg=C["btn_hi"] if primary else C["btn"], fg=C["accent"],
                 font=font(9, "bold"), padx=12, pady=5, cursor="hand2",
                 highlightthickness=1, highlightbackground=C["border_hi"] if primary else C["border"])
    if width:
        b.config(width=width)
    base = b.cget("bg")
    b.bind("<Enter>", lambda e: b.config(bg=C["btn_hi"], fg="#ffffff", highlightbackground=C["accent"]))
    b.bind("<Leave>", lambda e: b.config(bg=base, fg=C["accent"],
                                         highlightbackground=C["border_hi"] if primary else C["border"]))
    b.bind("<Button-1>", lambda e: command())
    return b


def make_check(master, text, var, command=None, bg=None):
    C = COLORS
    bg = bg or C["panel"]
    return tk.Checkbutton(master, text=text, variable=var, command=command, bg=bg, fg=C["fg"],
                          selectcolor=C["panel2"], activebackground=bg, activeforeground=C["accent"],
                          font=font(10), bd=0, highlightthickness=0, cursor="hand2")


def make_label(master, text="", size=10, color=None, weight="normal", bg=None, **kw):
    return tk.Label(master, text=text, bg=bg or COLORS["panel"], fg=color or COLORS["fg"],
                    font=font(size, weight), **kw)


def make_panel(master, title=None, subtitle=None):
    """Panneau encadré avec bandeau de titre et filet lumineux. Renvoie (cadre, contenu)."""
    C = COLORS
    outer = tk.Frame(master, bg=C["panel"], highlightthickness=1, highlightbackground=C["border"])
    if title:
        head = tk.Frame(outer, bg=C["panel"])
        head.pack(fill="x", padx=12, pady=(8, 0))
        tk.Label(head, text="◆", bg=C["panel"], fg=C["accent"], font=font(9)).pack(side="left")
        tk.Label(head, text=title.upper(), bg=C["panel"], fg=C["accent"],
                 font=font(11, "bold")).pack(side="left", padx=(6, 0))
        if subtitle:
            tk.Label(head, text=subtitle, bg=C["panel"], fg=C["dim"], font=font(9)).pack(side="right")
        tk.Frame(outer, bg=C["border_hi"], height=1).pack(fill="x", padx=12, pady=(6, 0))
    body = tk.Frame(outer, bg=C["panel"])
    body.pack(fill="both", expand=True, padx=12, pady=10)
    return outer, body


def make_tree(master, columns, height=None):
    """Treeview + barre de défilement, dans un cadre."""
    box = tk.Frame(master, bg=COLORS["panel"], highlightthickness=1,
                   highlightbackground=COLORS["border"])
    kw = {"height": height} if height else {}
    tree = ttk.Treeview(box, columns=[c[0] for c in columns], show="headings", **kw)
    for key, txt, w, stretch, anchor in columns:
        tree.heading(key, text=txt.upper(), anchor=anchor)
        tree.column(key, width=w, minwidth=30, stretch=stretch, anchor=anchor)
    sb = ttk.Scrollbar(box, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=sb.set)
    sb.pack(side="right", fill="y")
    tree.pack(side="left", fill="both", expand=True)
    tree.tag_configure("odd", background="#0c1828")
    tree.tag_configure("done", foreground=COLORS["dim"])
    tree.tag_configure("next", background="#123a5c", foreground="#ffffff")
    return box, tree


def render_cards(parent, cards, on_click=None, bg=None):
    """Cartes d'adversaires : liseré couleur de race, bilan WIN/LOSE en grand, alertes."""
    C = COLORS
    bg = bg or C["bg"]
    for w in parent.winfo_children():
        w.destroy()
    widgets = []

    def lbl(master, text, size, color, weight="bold", mbg=None, **kw):
        w = tk.Label(master, text=text, bg=mbg or C["panel2"], fg=color, font=font(size, weight), **kw)
        widgets.append(w)
        return w

    if not cards:
        lbl(parent, "AUCUN ADVERSAIRE DÉTECTÉ", 16, C["dim"], mbg=bg).pack(padx=20, pady=30)
    wrap = tk.Frame(parent, bg=bg)
    wrap.pack(anchor="n", pady=4)
    widgets.append(wrap)
    cols = 1 if len(cards) <= 1 else 2
    for i, c in enumerate(cards):
        rc = race_color(c.get("race"))
        card = tk.Frame(wrap, bg=C["panel2"], highlightthickness=1, highlightbackground=C["border"])
        card.grid(row=i // cols, column=i % cols, padx=8, pady=8, sticky="nsew")
        tk.Frame(card, bg=rc, width=6).pack(side="left", fill="y")
        box = tk.Frame(card, bg=C["panel2"])
        box.pack(side="left", fill="both", expand=True, padx=(16, 22), pady=12)
        widgets += [card, box]

        head = tk.Frame(box, bg=C["panel2"])
        head.pack(anchor="w", fill="x")
        widgets.append(head)
        lbl(head, c["name"], 22, "#ffffff").pack(side="left")
        if c.get("battletag"):
            lbl(head, c["battletag"], 12, C["dim"], weight="normal").pack(side="left", pady=(8, 0))
        if c.get("race"):
            lbl(head, f"  {c['race'].upper()}", 12, rc).pack(side="left", pady=(8, 0))

        mrow = tk.Frame(box, bg=C["panel2"])
        mrow.pack(anchor="w", pady=(2, 0))
        widgets.append(mrow)
        lbl(mrow, "MMR 1V1", 10, C["dim"]).pack(side="left", pady=(4, 0))
        if "mmr" not in c:
            lbl(mrow, "  …", 13, C["dim"]).pack(side="left")
        elif not c["mmr"]:
            lbl(mrow, "  NON CLASSÉ / INTROUVABLE", 10, C["dim"], weight="normal").pack(
                side="left", pady=(4, 0))
        else:
            m = c["mmr"]
            val = f"{m['lo']}" if m["lo"] == m["hi"] else f"{m['lo']} – {m['hi']}"
            lbl(mrow, ("  " if m["sure"] or m["n"] > 1 else "  ~") + val, 15, C["accent"]).pack(
                side="left")
            notes = []
            if m["n"] > 1:
                notes.append(f"{m['n']} comptes homonymes")
            elif not m["sure"]:
                notes.append("d'après le pseudo")
            if m["old"]:
                notes.append("saison précédente")
            if notes:
                lbl(mrow, "  " + " · ".join(notes), 9, C["dim"], weight="normal").pack(
                    side="left", pady=(5, 0))
            if m.get("pro"):
                team = f" ({m['team']})" if m.get("team") else ""
                lbl(box, f"★  JOUEUR PRO : {m['pro']}{team}" + ("" if m["sure"] else "  (à vérifier)"),
                    12, C["gold"]).pack(anchor="w", pady=(4, 0))
            hint = smurf_hint(m)
            if hint:
                lbl(box, f"⚠  SMURF OU COMPTE EN CHUTE  ·  {hint}", 11, C["warn"]).pack(
                    anchor="w", pady=(4, 0))

        if c.get("cheat"):
            kind, sure = c["cheat"]
            text = (f"⛔  {kind} CONFIRMÉ  ·  SC2PULSE" if sure
                    else f"⚠  MÊME PSEUDO QU'UN {kind} SC2PULSE (À VÉRIFIER)")
            lbl(box, text, 13 if sure else 11, "#ffffff" if sure else C["warn"],
                mbg=C["danger_bg"] if sure else C["panel2"], padx=10 if sure else 0,
                pady=4 if sure else 2).pack(anchor="w", pady=(6, 0))

        if c.get("multi"):
            n_acc, race = c["multi"]
            text = (f"⚠  {n_acc} COMPTES PORTENT CE NOM  ·  PARTIES EN {race.upper()} SEULEMENT" if race
                    else f"⚠  {n_acc} COMPTES PORTENT CE NOM  ·  HISTORIQUE MÉLANGÉ")
            lbl(box, text, 10, C["warn"]).pack(anchor="w", pady=(6, 0))

        if not c["n"]:
            lbl(box, "JAMAIS AFFRONTÉ", 24, C["dim"]).pack(anchor="w", pady=(10, 0))
            continue
        row = tk.Frame(box, bg=C["panel2"])
        row.pack(anchor="w", pady=(6, 0))
        widgets.append(row)
        lbl(row, str(c["wins"]), 40, C["good"]).pack(side="left")
        lbl(row, "WIN", 14, C["good"]).pack(side="left", padx=(4, 18), pady=(18, 0))
        lbl(row, str(c["losses"]), 40, C["bad"]).pack(side="left")
        lbl(row, "LOSE", 14, C["bad"]).pack(side="left", padx=(4, 0), pady=(18, 0))
        total = c["wins"] + c["losses"]
        if total:
            pct = 100 * c["wins"] / total
            bar = tk.Frame(box, bg=C["bad"], height=4, width=260)
            bar.pack(anchor="w", pady=(2, 6))
            bar.pack_propagate(False)
            tk.Frame(bar, bg=C["good"], width=int(260 * pct / 100)).pack(side="left", fill="y")
            widgets.append(bar)
        info = f"{c['n']} PARTIE{'S' if c['n'] > 1 else ''}   ·   DURÉE MOYENNE {fmt_dur(c['avg'])}"
        lbl(box, info, 10, C["dim"], weight="normal").pack(anchor="w")
        if c["rush"]:
            lbl(box, "⚠  RUSH PROBABLE", 14, C["warn"]).pack(anchor="w", pady=(6, 0))
        op = c.get("openings")
        if op:
            orow = tk.Frame(box, bg=C["panel2"])
            orow.pack(anchor="w", pady=(8, 0))
            widgets.append(orow)
            lbl(orow, "OUVERTURES", 10, C["dim"]).pack(side="left", pady=(3, 0))
            top = "   ".join(f"{label} ×{n}" if op["n"] > 1 else label for label, n in op["top"])
            lbl(orow, "  " + top, 12, C["gold"]).pack(side="left")
            lbl(box, f"dernière : {op['last']}", 9, C["dim"], weight="normal").pack(anchor="w")
    if on_click:
        for w in widgets + [parent]:
            w.bind("<Button-1>", lambda e: on_click())


# ==========================================================================
# Demande de ressources aux alliés (touches - et +)
# ==========================================================================
# touche -> pavé numérique ou rangée principale. Le « - » de la rangée AZERTY est la touche 6
# (groupe de contrôle) : elle n'est volontairement pas prise en compte.
REQUEST_KEYS = {"minerals": (0x6D, 0xBD), "gas": (0x6B, 0xBB)}  # VK_SUBTRACT/OEM_MINUS, VK_ADD/OEM_PLUS
# Panneau d'échange de SC2, en pixels pour une image haute de 1080 : (distance au bord droit, y).
# L'interface est ancrée à droite et proportionnelle à la hauteur.
TRADE_ICON = (58, 21)                             # double flèche qui ouvre / ferme le panneau
TRADE_ARROW = {"minerals": (311, 157), "gas": (194, 157)}  # flèche « plus » de la première ligne
TRADE_LESS = {"minerals": (311, 177), "gas": (194, 177)}   # flèche « moins »
TRADE_FIELD = {"minerals": (402, 328), "gas": (285, 211)}  # montant affiché : gauche, droite
TRADE_SEND = (121, 167)                           # bouton Envoyer / Requête de la première ligne
TRADE_CLOSE = (147, 301)                          # bouton Fermer (panneau avec un seul allié)
TRADE_ROW = 57                                    # écart entre deux lignes
TRADE_BOX = (320, 303, 146, 188)                  # cadre des flèches minerai : gauche, droite, haut, bas
REQUEST_DEFAULTS = {"enabled": False, "minerals": 500, "gas": 250, "step": 50}
REQUEST_MAX = 5000


def clean_request_settings(raw):
    """Réglages valides quoi que contienne config.json ou la saisie."""
    raw = raw if isinstance(raw, dict) else {}
    out = {"enabled": raw.get("enabled") is True}
    for key, low in (("minerals", 0), ("gas", 0), ("step", 10)):
        try:
            out[key] = min(REQUEST_MAX, max(low, int(raw.get(key))))
        except (TypeError, ValueError):
            out[key] = REQUEST_DEFAULTS[key]
    return out


def request_clicks(amount, step):
    """Nombre de clics pour demander au moins « amount »."""
    return -(-amount // step)


class ResourceRequester(threading.Thread):
    """Pendant une partie en équipe, une touche remplit la ligne « Demander » du panneau d'échange de SC2 :
    double flèche en haut à droite, flèches de montant, Requête, puis fermeture. La ligne « Demander » est la
    dernière, après une ligne par allié : on la repère à l'écran, ce qui confirme aussi que le panneau est ouvert.
    Les touches sont réservées auprès de Windows (RegisterHotKey) pour que SC2 ne les reçoive pas : il s'en
    sert pour la vitesse du jeu. Elles ne le sont que quand elles servent, et rendues aussitôt après."""

    def __init__(self, events, in_team_game, settings):
        super().__init__(daemon=True)
        import ctypes
        from ctypes import wintypes
        self.ct, self.wt = ctypes, wintypes
        self.u32 = ctypes.WinDLL("user32")
        self.k32 = ctypes.WinDLL("kernel32")
        self.gdi = ctypes.WinDLL("gdi32")
        H, I = wintypes.HANDLE, ctypes.c_int
        for fn, res, args in (
                (self.u32.GetDC, H, [H]), (self.u32.ReleaseDC, I, [H, H]),
                (self.gdi.CreateCompatibleDC, H, [H]), (self.gdi.CreateCompatibleBitmap, H, [H, I, I]),
                (self.gdi.SelectObject, H, [H, H]), (self.gdi.DeleteObject, I, [H]), (self.gdi.DeleteDC, I, [H]),
                (self.gdi.BitBlt, I, [H, I, I, I, I, H, I, I, wintypes.DWORD]),
                (self.gdi.GetDIBits, I, [H, H, wintypes.UINT, wintypes.UINT, ctypes.c_void_p,
                                         ctypes.c_void_p, wintypes.UINT])):
            fn.restype, fn.argtypes = res, args
        self.u32.GetForegroundWindow.restype = wintypes.HWND
        self.u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self.u32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        self.u32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        self.u32.GetAsyncKeyState.restype = ctypes.c_short
        self.k32.OpenProcess.restype = wintypes.HANDLE
        self.k32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        self.k32.CloseHandle.argtypes = [wintypes.HANDLE]
        self.events = events
        self.in_team_game = in_team_game
        self.last_clicks = {k: 0 for k in REQUEST_KEYS}
        self.settings = settings  # remplacé en bloc par l'interface

    def down(self, vk):
        return bool(self.u32.GetAsyncKeyState(vk) & 0x8000)

    def sc2_window(self):
        """Fenêtre de SC2 si elle est au premier plan, sinon None."""
        hwnd = self.u32.GetForegroundWindow()
        if not hwnd:
            return None
        pid = self.wt.DWORD()
        self.u32.GetWindowThreadProcessId(hwnd, self.ct.byref(pid))
        h = self.k32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return None
        try:
            buf = self.ct.create_unicode_buffer(1024)
            size = self.wt.DWORD(len(buf))
            ok = self.k32.QueryFullProcessImageNameW(h, 0, buf, self.ct.byref(size))
        finally:
            self.k32.CloseHandle(h)
        return hwnd if ok and os.path.basename(buf.value).casefold() in ("sc2_x64.exe", "sc2.exe") else None

    def client_area(self, hwnd):
        """(gauche, haut, largeur, hauteur) de l'image du jeu à l'écran."""
        r, o = self.wt.RECT(), self.wt.POINT(0, 0)
        self.u32.GetClientRect(hwnd, self.ct.byref(r))
        self.u32.ClientToScreen(hwnd, self.ct.byref(o))
        return o.x, o.y, r.right, r.bottom

    def cursor(self):
        p = self.wt.POINT()
        self.u32.GetCursorPos(self.ct.byref(p))
        return p.x, p.y

    def wanted_hotkeys(self):
        """Touches à réserver maintenant : {id: (ressource, touche)}. Sans alliés, SC2 garde - et +."""
        if not (self.settings["enabled"] and self.in_team_game() and self.sc2_window()):
            return {}
        return dict(enumerate(((kind, vk) for kind, keys in REQUEST_KEYS.items() for vk in keys), 1))

    def sync_hotkeys(self, active, failed):
        wanted = self.wanted_hotkeys()
        for i in [i for i in active if i not in wanted]:
            self.u32.UnregisterHotKey(None, i)
            del active[i]
        for i, (kind, vk) in wanted.items():
            if i in active:
                continue
            if self.u32.RegisterHotKey(None, i, 0x4000, vk):  # MOD_NOREPEAT
                active[i] = kind
            elif i not in failed:
                failed.add(i)
                log(f"Demande de ressources : touche {vk:#x} déjà réservée par un autre programme")

    def run(self):
        active, failed = {}, set()
        msg = self.wt.MSG()
        next_sync = 0
        while True:
            try:
                if time.time() >= next_sync:
                    self.sync_hotkeys(active, failed)
                    next_sync = time.time() + 0.1
                while self.u32.PeekMessageW(self.ct.byref(msg), None, 0x0312, 0x0312, 1):  # WM_HOTKEY
                    if msg.wParam in active:
                        self.pressed(active[msg.wParam])
            except Exception as e:
                log(f"Demande de ressources : erreur {e}")
                time.sleep(1)
            time.sleep(0.015 if active else 0.1)

    def pressed(self, kind):
        hwnd = self.sc2_window()
        if not hwnd or not self.in_team_game() or not self.settings[kind]:
            return
        # ne pas couper une sélection à la souris en cours
        limit = time.time() + 1
        while self.down(1) or self.down(2):
            if time.time() > limit:
                return
            time.sleep(0.01)
        back = self.cursor()
        try:
            result = self.request(kind, hwnd)
        finally:
            self.u32.SetCursorPos(*back)
        log(f"Demande de ressources ({kind}) : {result}")
        self.events.put(("request_status", result))

    def grab(self, x, y, w, h):
        """Copie d'une zone de l'écran : octets BGRA, ligne par ligne depuis le haut."""
        ct = self.ct
        screen = self.u32.GetDC(None)
        mem = self.gdi.CreateCompatibleDC(screen)
        bmp = self.gdi.CreateCompatibleBitmap(screen, w, h)
        old = self.gdi.SelectObject(mem, bmp)
        try:
            self.gdi.BitBlt(mem, 0, 0, w, h, screen, x, y, 0x00CC0020)  # SRCCOPY
            self.gdi.SelectObject(mem, old)
            # BITMAPINFOHEADER : 32 bits, hauteur négative = de haut en bas
            header = (ct.c_uint32 * 11)(40, w, (-h) & 0xFFFFFFFF, 1 | 32 << 16)
            buf = ct.create_string_buffer(w * h * 4)
            self.gdi.GetDIBits(mem, bmp, 0, h, buf, header, 0)
            return buf.raw
        finally:
            self.gdi.DeleteObject(bmp)
            self.gdi.DeleteDC(mem)
            self.u32.ReleaseDC(None, screen)

    def trade_rows(self, hwnd):
        """Nombre de lignes du panneau d'échange (alliés + « Demander »), 0 s'il est fermé.
        On cherche les bords verticaux du cadre des flèches : deux traits plus clairs que leurs voisins,
        quelle que soit la couleur (elle change avec la race)."""
        left, top, w, h = self.client_area(hwnd)
        k = h / 1080
        bl, br, y0, y1 = TRADE_BOX
        gx, gw, gh = round(left + w - (bl + 12) * k), round((bl - br + 24) * k), round((y1 + 4 * TRADE_ROW) * k)
        data = self.grab(gx, top, gw, gh)

        def lum(x, y):
            i = (y * gw + x) * 4
            return max(data[i:i + 3])

        def edge(dist, a, b):
            """Trait vertical continu entre les lignes a et b, à 2 pixels près."""
            cx, d, off = round((bl + 12 - dist) * k), max(3, round(5 * k)), max(2, round(2 * k))
            for x in range(cx - off, cx + off + 1):
                if x - d < 0 or x + d >= gw:
                    continue
                hits = sum(lum(x, y) > max(lum(x - d, y), lum(x + d, y)) + 25 for y in range(a, b))
                if hits >= 0.8 * (b - a):
                    return True
            return False

        n = 0
        while n < 4:
            a, b = round((y0 + 3 + n * TRADE_ROW) * k), round((y1 - 3 + n * TRADE_ROW) * k)
            if not (edge(bl, a, b) and edge(br, a, b)):
                break
            n += 1
        return n if n >= 2 else 0  # toujours au moins un allié et « Demander »

    def field_is_zero(self, hwnd, kind, row):
        """Le montant affiché est-il 0 ? Un seul chiffre = 0, car les montants vont par dizaines au moins.
        None si aucun texte clair n'est visible."""
        left, top, w, h = self.client_area(hwnd)
        k = h / 1080
        a, b = TRADE_FIELD[kind]
        gw, gh = round((a - b) * k), round(16 * k)
        data = self.grab(round(left + w - a * k), round(top + (TRADE_SEND[1] - 9 + row * TRADE_ROW) * k), gw, gh)
        cols = [x for x in range(gw) if any(min(data[(y * gw + x) * 4:(y * gw + x) * 4 + 3]) > 150
                                            for y in range(gh))]
        return cols[-1] - cols[0] < 19 * k if cols else None

    def reset_field(self, hwnd, kind, row):
        """Ramène un montant à 0 : SC2 garde ceux de la demande précédente. False si interrompu."""
        for i in range(REQUEST_MAX // 50 + 5):
            zero = self.field_is_zero(hwnd, kind, row)
            # montant illisible : on défait au moins les clics de la dernière demande
            if zero or zero is None and i >= self.last_clicks[kind]:
                break
            if not self.click(hwnd, TRADE_LESS[kind], row):
                return False
        else:
            return False
        self.last_clicks[kind] = 0
        return True

    def wait_rows(self, hwnd, want_open, timeout=0.8):
        """Attend l'ouverture (affichage stable) ou la fermeture du panneau ; renvoie le nombre de lignes."""
        limit, last = time.time() + timeout, -1
        while True:
            n = self.trade_rows(hwnd)
            if n == last and bool(n) == want_open or time.time() > limit:
                return n
            last = n
            time.sleep(0.03)

    def click(self, hwnd, pos, row=0):
        """Clic à une position du panneau. False si SC2 n'est plus devant ou si Ctrl/Maj/Alt change le clic."""
        if self.u32.GetForegroundWindow() != hwnd or any(self.down(k) for k in (0x10, 0x11, 0x12)):
            return False
        left, top, w, h = self.client_area(hwnd)
        k = h / 1080
        self.u32.SetCursorPos(round(left + w - pos[0] * k), round(top + (pos[1] + row * TRADE_ROW) * k))
        time.sleep(0.02)
        self.u32.mouse_event(0x0002, 0, 0, 0, 0)  # bouton gauche enfoncé
        try:
            time.sleep(0.02)
        finally:
            self.u32.mouse_event(0x0004, 0, 0, 0, 0)  # relâché
        time.sleep(0.02)
        return True

    def request(self, kind, hwnd):
        cfg = self.settings
        rows = self.trade_rows(hwnd)
        opened = not rows
        if opened:
            if not self.click(hwnd, TRADE_ICON):
                return "interrompue"
            rows = self.wait_rows(hwnd, True)
            if not rows:
                return "panneau d'échange non détecté"
        row = rows - 1  # « Demander » est la dernière ligne
        n = request_clicks(cfg[kind], cfg["step"])
        done = all(self.reset_field(hwnd, k, row) for k in REQUEST_KEYS)
        if done:
            self.last_clicks[kind] = n
            done = all(self.click(hwnd, TRADE_ARROW[kind], row) for _ in range(n))
        if done:
            time.sleep(0.05)  # le temps que le bouton Requête s'active
            done = self.click(hwnd, TRADE_SEND, row)
        if opened and self.wait_rows(hwnd, False, 0.2):
            # Fermer n'est repéré que pour un allié ; sinon la double flèche
            for pos in ([TRADE_CLOSE] if rows == 2 else []) + [TRADE_ICON]:
                if not self.click(hwnd, pos) or not self.wait_rows(hwnd, False, 0.4):
                    break
        return f"{n} clics, {rows - 1} allié(s)" if done else "interrompue"


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        setup_style(self)
        self.set_icon()
        C = COLORS
        self.title("SC2 Scout")
        self.geometry("1240x780")
        self.minsize(1000, 740)
        self.configure(bg=C["bg"])
        self.events = queue.Queue()
        self.overlay = None
        self.overlay_body = None
        self.overlay_seq = 0
        self.cards_seq = 0

        # --- bandeau supérieur
        top = tk.Frame(self, bg=C["bg"])
        top.pack(fill="x", padx=16, pady=(12, 0))
        make_label(top, "SC2 SCOUT", 22, C["accent"], "bold", bg=C["bg"]).pack(side="left")
        chips = tk.Frame(top, bg=C["bg"])
        chips.pack(side="right", padx=20)
        self.lbl_api = self.make_chip(chips, "SC2", "…")
        self.lbl_db = self.make_chip(chips, "REPLAYS", "…")
        self.lbl_pulse = self.make_chip(chips, "SC2PULSE", "…")
        self.lbl_day = self.make_chip(chips, "AUJOURD'HUI", "…")
        for w in [self.lbl_db, self.lbl_db.master] + list(self.lbl_db.master.winfo_children()):
            w.config(cursor="hand2")
            w.bind("<Button-1>", lambda e: self.change_replays_dir())

        # --- onglets
        nav = tk.Frame(self, bg=C["bg"])
        nav.pack(fill="x", padx=16, pady=(10, 0))
        tk.Frame(self, bg=C["border"], height=1).pack(fill="x", padx=16)
        self.pages, self.tabs = {}, {}
        content = tk.Frame(self, bg=C["bg"])
        # --- pied de page : version (avant le contenu pour qu'il reste visible en bas)
        foot = tk.Frame(self, bg=C["bg"])
        foot.pack(side="bottom", fill="x", padx=16, pady=(0, 6))
        built = os.path.getmtime(sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__))
        make_label(foot, f"SC2 Scout v{VERSION}  ·  build du {datetime.fromtimestamp(built):%d/%m/%Y %H:%M}",
                   8, C["dim"], bg=C["bg"]).pack(side="right")
        content.pack(fill="both", expand=True, padx=16, pady=12)
        for key, text in (("scout", "ADVERSAIRES"), ("bo", "BUILD ORDERS"), ("settings", "RÉGLAGES")):
            tab = tk.Frame(nav, bg=C["bg"], cursor="hand2")
            tab.pack(side="left", padx=(0, 6))
            lbl = tk.Label(tab, text=text, bg=C["bg"], fg=C["dim"], font=font(12, "bold"),
                           padx=18, pady=6, cursor="hand2")
            lbl.pack()
            line = tk.Frame(tab, bg=C["bg"], height=3)
            line.pack(fill="x")
            for w in (tab, lbl):
                w.bind("<Button-1>", lambda e, k=key: self.show_page(k))
            self.tabs[key] = (lbl, line)
            self.pages[key] = tk.Frame(content, bg=C["bg"])

        # --- page Adversaires
        page = self.pages["scout"]
        outer, body = make_panel(page, "Rechercher un joueur")
        outer.pack(fill="x")
        self.entry = ttk.Entry(body, width=36, font=font(11))
        self.entry.pack(side="left")
        self.entry.bind("<Return>", self.on_entry_return)
        self.entry.bind("<KeyRelease>", self.on_entry_key)
        self.entry.bind("<Down>", lambda e: self.move_suggestion(1))
        self.entry.bind("<Up>", lambda e: self.move_suggestion(-1))
        self.entry.bind("<Escape>", lambda e: self.close_suggestions())
        self.entry.bind("<FocusOut>", lambda e: self.after(200, self.close_suggestions))
        self.bind("<Configure>", lambda e: self.close_suggestions() if e.widget is self else None)
        self.sugg = None
        make_button(body, "Chercher", self.search, primary=True).pack(side="left", padx=8)
        self.search_hint = make_label(body, "Tape quelques lettres : suggestions et fautes de frappe tolérées",
                                      9, C["dim"])
        self.search_hint.pack(side="left", padx=8)

        outer, self.panel = make_panel(page, "Partie en cours")
        outer.pack(fill="both", expand=True, pady=(12, 0))
        self.panel.config(bg=C["bg"])
        make_label(self.panel, "EN ATTENTE D'UNE PARTIE…", 18, C["dim"], "bold", bg=C["bg"]).pack(pady=(60, 6))
        make_label(self.panel, "Les adversaires s'afficheront ici et en overlay au chargement.",
                   10, C["dim"], bg=C["bg"]).pack()

        # --- pages Réglages puis Build orders (les options du guide vocal sont dans Réglages)
        self.speaker = Speaker()
        self.coach = BuildCoach(self.speaker, self.events)
        self.st_session, self.st_user = st_load_session()
        self.build_settings_tab(self.pages["settings"])
        self.build_bo_tab(self.pages["bo"])
        self.show_page("scout")

        self.withdraw()
        first_run_setup(self)
        self.deiconify()
        if self.launch_at_start.get():
            self.start_sc2()

        self.game_watcher = GameWatcher(self.events, self.coach)
        self.game_watcher.start()
        # plus de 2 joueurs = partie avec des alliés (rien à demander en 1v1)
        self.requester = ResourceRequester(
            self.events, lambda: len(self.game_watcher.current or ()) > 2, self.req_settings)
        self.requester.start()
        ReplayWatcher(self.events).start()
        PulseWatcher(self.events).start()
        UpdateWatcher(self.events).start()
        self.after(200, self.process_events)

    def set_icon(self):
        """Icône de la fenêtre (et de la barre des tâches), embarquée dans l'exe."""
        res_dir = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
        ico = os.path.join(res_dir, "sc2_scout.ico")
        try:
            import ctypes  # sinon Windows affiche l'icône de Python dans la barre des tâches
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("SC2Scout")
        except Exception:
            pass
        if os.path.exists(ico):
            try:
                self.iconbitmap(default=ico)  # s'applique aussi aux autres fenêtres
            except tk.TclError:
                pass

    # ---------------------------------------------------------------- réglages
    def build_settings_tab(self, page):
        cfg = load_config()
        C = COLORS
        page.columnconfigure(0, weight=1, uniform="set")
        page.columnconfigure(1, weight=1, uniform="set")

        def hint(master, text):
            make_label(master, text, 9, C["dim"], anchor="w", justify="left",
                       wraplength=520).pack(fill="x", pady=(2, 0))

        left = tk.Frame(page, bg=C["bg"])
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        right = tk.Frame(page, bg=C["bg"])
        right.grid(row=0, column=1, sticky="nsew")

        # --- StarCraft II
        outer, body = make_panel(left, "StarCraft II")
        outer.pack(fill="x")
        self.launch_at_start = tk.BooleanVar(value=cfg.get("launch_sc2", True))
        make_check(body, "Lancer StarCraft II au démarrage de SC2 Scout", self.launch_at_start,
                   self.launch_option_changed).pack(anchor="w")
        hint(body, "Le jeu est lancé par Battle.net : ça marche même après une mise à jour du jeu.")
        row = tk.Frame(body, bg=C["panel"])
        row.pack(fill="x", pady=(10, 0))
        make_button(row, "Lancer SC2 maintenant", self.start_sc2).pack(side="left")
        self.lbl_launch = make_label(row, "", 9, C["dim"])
        self.lbl_launch.pack(side="left", padx=12)

        # --- Overlay
        outer, body = make_panel(left, "Overlay en partie")
        outer.pack(fill="x", pady=(12, 0))
        self.show_overlay = tk.BooleanVar(value=cfg.get("show_overlay", True))
        make_check(body, "Afficher les adversaires par-dessus le jeu au chargement", self.show_overlay,
                   lambda: self.save_setting("show_overlay", self.show_overlay.get())).pack(anchor="w")
        hint(body, f"Se ferme tout seul après {HIDE_OVERLAY_AFTER_SEC} s de jeu, ou d'un clic. "
                   "SC2 doit être en mode « Plein écran (fenêtré) ».")

        # --- Replays
        outer, body = make_panel(left, "Dossier des replays")
        outer.pack(fill="x", pady=(12, 0))
        self.lbl_replays_dir = make_label(body, "", 10, C["fg"], anchor="w", justify="left",
                                          wraplength=520)
        self.lbl_replays_dir.pack(fill="x")
        self.refresh_replays_dir()
        hint(body, "N'importe quel niveau convient : Documents, StarCraft II, Accounts… "
                   "ou directement Replays\\Multiplayer.")
        make_button(body, "Changer le dossier", self.change_replays_dir, primary=True).pack(
            anchor="w", pady=(10, 0))

        # --- Guide vocal
        outer, body = make_panel(right, "Guide vocal des build orders")
        outer.pack(fill="x")
        self.bo_enabled = tk.BooleanVar(value=cfg.get("bo_enabled", True))
        self.bo_buildings = tk.BooleanVar(value=cfg.get("bo_buildings_only", False))
        self.bo_notes = tk.BooleanVar(value=cfg.get("bo_notes", False))
        make_check(body, "Annoncer les étapes à voix haute pendant la partie", self.bo_enabled,
                   lambda: (self.bo_enabled.get() or self.speaker.stop(), self.bo_options_changed())
                   ).pack(anchor="w")
        make_check(body, "Bâtiments seulement (ignorer unités et améliorations)", self.bo_buildings,
                   self.bo_options_changed).pack(anchor="w", pady=(4, 0))
        make_check(body, "Lire aussi les notes du build", self.bo_notes,
                   self.bo_options_changed).pack(anchor="w", pady=(4, 0))
        row = tk.Frame(body, bg=C["panel"])
        row.pack(fill="x", pady=(10, 0))
        make_label(row, "ANNONCER", 8, C["dim"], "bold").pack(side="left")
        self.bo_lead = ttk.Spinbox(row, from_=0, to=15, width=3, command=self.bo_options_changed)
        self.bo_lead.set(cfg.get("bo_lead", 3))
        self.bo_lead.bind("<FocusOut>", lambda e: self.bo_options_changed())
        self.bo_lead.pack(side="left", padx=6)
        make_label(row, "s avant le timing", 10, C["fg"]).pack(side="left")
        row = tk.Frame(body, bg=C["panel"])
        row.pack(fill="x", pady=(8, 0))
        make_label(row, "VOIX", 8, C["dim"], "bold").pack(side="left")
        self.bo_voice = ttk.Combobox(row, values=["Anglais", "Français"], width=9, state="readonly")
        self.bo_voice.set(cfg.get("bo_voice", "Anglais"))
        self.bo_voice.bind("<<ComboboxSelected>>", lambda e: self.bo_options_changed())
        self.bo_voice.pack(side="left", padx=6)
        make_button(row, "Tester la voix", self.bo_test_voice).pack(side="left", padx=6)
        hint(body, "Les noms viennent de Spawning Tool, en anglais : la voix anglaise les prononce mieux.")

        # --- Compte Spawning Tool
        outer, body = make_panel(right, "Compte Spawning Tool")
        outer.pack(fill="x", pady=(12, 0))
        row = tk.Frame(body, bg=C["panel"])
        row.pack(fill="x")
        self.st_lbl = make_label(row, "", 10, C["dim"])
        self.st_lbl.pack(side="left")
        self.st_btn = make_button(row, "Connexion", self.st_account_clicked, primary=True)
        self.st_btn.pack(side="right")
        hint(body, "Sert à afficher tes builds favoris dans l'onglet Build orders. Le mot de passe "
                   "n'est pas enregistré, seule la session est gardée (spawningtool_session.json, "
                   "à ne pas partager).")
        self.st_refresh_account()

        # --- Demande de ressources
        self.requester = None
        self.req_settings = clean_request_settings(cfg.get("resource_request"))
        outer, body = make_panel(right, "Demande de ressources aux alliés")
        outer.pack(fill="x", pady=(12, 0))
        self.req_enabled = tk.BooleanVar(value=self.req_settings["enabled"])
        make_check(body, "Activer les touches  -  (minerai) et  +  (gaz) en partie", self.req_enabled,
                   self.request_changed).pack(anchor="w")
        row = tk.Frame(body, bg=C["panel"])
        row.pack(fill="x", pady=(8, 0))
        self.req_spins = {}
        for key, text, low, inc in (("minerals", "-  MINERAI", 0, 50), ("gas", "+  GAZ", 0, 50),
                                    ("step", "PAR CLIC", 10, 10)):
            make_label(row, text, 8, C["dim"], "bold").pack(side="left")
            sp = ttk.Spinbox(row, from_=low, to=REQUEST_MAX, increment=inc, width=5,
                             command=self.request_changed)
            sp.set(self.req_settings[key])
            for ev in ("<FocusOut>", "<Return>"):
                sp.bind(ev, lambda e: self.request_changed())
            sp.pack(side="left", padx=(6, 14))
            self.req_spins[key] = sp
        self.req_lbl = make_label(body, "", 9, C["dim"], anchor="w")
        self.req_lbl.pack(fill="x", pady=(6, 0))
        hint(body, "Ouvre le panneau d'échange (double flèche en haut à droite), règle le montant, clique sur "
                   "Requête et referme. En équipe, - et + (pavé numérique conseillé) ne règlent plus la vitesse "
                   "du jeu et ne s'écrivent plus dans le chat. Macro : usage à tes risques vis-à-vis des règles "
                   "de Blizzard.")

    def request_changed(self):
        new = dict(self.req_settings, enabled=self.req_enabled.get())
        for key, sp in self.req_spins.items():
            new[key] = sp.get().strip()
            if not new[key].isdigit():  # saisie invalide : on garde la valeur précédente
                new[key] = self.req_settings[key]
        self.request_apply(new)

    def request_apply(self, new):
        new = clean_request_settings(new)
        for key, sp in self.req_spins.items():
            if sp.get() != str(new[key]):
                sp.set(new[key])
        if new != self.req_settings:
            self.req_settings = new
            self.save_setting("resource_request", new)
        if self.requester:
            self.requester.settings = new

    def save_setting(self, key, value):
        cfg = load_config()
        cfg[key] = value
        try:
            save_config(cfg)
        except OSError as e:
            log(f"Impossible d'enregistrer la config : {e}")

    def refresh_replays_dir(self):
        dirs = current_replays_dirs()
        if dirs:
            self.lbl_replays_dir.config(text="\n".join(dirs), fg=COLORS["fg"])
        else:
            self.lbl_replays_dir.config(text="Aucun dossier de replays trouvé : clique sur « Changer le dossier ».",
                                        fg=COLORS["warn"])

    def launch_option_changed(self):
        cfg = load_config()
        cfg["launch_sc2"] = self.launch_at_start.get()
        try:
            save_config(cfg)
        except OSError as e:
            log(f"Impossible d'enregistrer la config : {e}")

    def start_sc2(self):
        """Lance SC2 en arrière-plan (la vérification du processus prend un instant)."""
        self.lbl_launch.config(text="Vérification…")

        def work():
            try:
                msg = launch_sc2()
            except Exception as e:
                msg = f"Échec du lancement : {e}"
            log(msg)
            self.events.put(("launch", msg))
        threading.Thread(target=work, daemon=True).start()

    def change_replays_dir(self):
        root = ask_replays_dir(self)
        if root and set_replays_dir(root, self):
            self.set_chip(self.lbl_db, "réindexation…", None)
            self.refresh_replays_dir()

    def make_chip(self, master, name, value):
        C = COLORS
        chip = tk.Frame(master, bg=C["panel"], highlightthickness=1, highlightbackground=C["border"])
        chip.pack(side="left", padx=4)
        dot = tk.Label(chip, text="●", bg=C["panel"], fg=C["dim"], font=font(9))
        dot.pack(side="left", padx=(8, 4), pady=3)
        tk.Label(chip, text=name, bg=C["panel"], fg=C["dim"], font=font(8, "bold")).pack(side="left")
        val = tk.Label(chip, text=value, bg=C["panel"], fg=C["fg"], font=font(9))
        val.pack(side="left", padx=(6, 8))
        val.dot = dot
        return val

    def set_chip(self, chip, text, ok=None):
        chip.config(text=text)
        chip.dot.config(fg=COLORS["dim"] if ok is None else COLORS["good"] if ok else COLORS["bad"])

    def show_page(self, key):
        for k, page in self.pages.items():
            lbl, line = self.tabs[k]
            if k == key:
                page.pack(fill="both", expand=True)
                lbl.config(fg="#ffffff")
                line.config(bg=COLORS["accent"])
            else:
                page.pack_forget()
                lbl.config(fg=COLORS["dim"])
                line.config(bg=COLORS["bg"])

    def search(self, name=None):
        self.close_suggestions()
        name = (name or self.entry.get()).strip()
        if not name:
            return
        hint = ""
        known = {key for _, key, _ in opponent_index()}
        if fold_name(name) not in known:
            best = suggest_players(name, 1)
            if best:
                hint = f"« {name} » introuvable : résultat le plus proche, {best[0][0]}"
                name = best[0][0]
            else:
                hint = f"Aucun adversaire ressemblant à « {name} »"
        self.search_hint.config(text=hint or "Historique de tes parties contre ce joueur",
                                fg=COLORS["warn"] if hint else COLORS["dim"])
        self.show_cards([opponent_card(name)])

    def show_cards(self, cards, overlay=False):
        """Affiche les cartes tout de suite, puis complète leur MMR 1v1 (SC2Pulse) en tâche de fond."""
        self.cards_seq += 1
        seq = self.cards_seq
        render_cards(self.panel, cards)
        if overlay:
            self.open_overlay(cards)
            self.overlay_seq = seq

        def work():
            self.events.put(("mmr", (seq, [enrich_card(c) for c in cards])))
        threading.Thread(target=work, daemon=True).start()

    def show_mmr(self, seq, cards):
        if seq == self.cards_seq:
            render_cards(self.panel, cards)
        if seq == self.overlay_seq and self.overlay is not None:
            render_cards(self.overlay_body, cards, on_click=self.close_overlay)
            ov = self.overlay
            ov.update_idletasks()
            x = (ov.winfo_screenwidth() - ov.winfo_reqwidth()) // 2
            ov.geometry(f"+{x}+20")

    # --- suggestions sous le champ de recherche
    def on_entry_key(self, event):
        if event.keysym in ("Return", "Escape", "Up", "Down", "Tab"):
            return
        sugg = suggest_players(self.entry.get())
        if sugg:
            self.show_suggestions(sugg)
        else:
            self.close_suggestions()

    def show_suggestions(self, sugg):
        C = COLORS
        if self.sugg is None:
            top = tk.Toplevel(self)
            top.overrideredirect(True)
            top.attributes("-topmost", True)
            top.configure(bg=C["border_hi"])
            lb = tk.Listbox(top, bg=C["panel2"], fg=C["fg"], selectbackground=C["select"],
                            selectforeground="#ffffff", font=font(11), bd=0, highlightthickness=0,
                            activestyle="none")
            lb.pack(fill="both", expand=True, padx=1, pady=1)
            lb.bind("<ButtonRelease-1>", lambda e: self.pick_suggestion())
            self.sugg = (top, lb)
        top, lb = self.sugg
        lb.delete(0, "end")
        self.sugg_names = [name for name, _ in sugg]
        for name, n in sugg:
            lb.insert("end", f"  {name}    ·  {n} partie{'s' if n > 1 else ''}")
        lb.config(height=len(sugg))
        x, y = self.entry.winfo_rootx(), self.entry.winfo_rooty() + self.entry.winfo_height() + 2
        lb.update_idletasks()
        top.geometry(f"{max(self.entry.winfo_width(), 340)}x{lb.winfo_reqheight() + 2}+{x}+{y}")

    def close_suggestions(self):
        if self.sugg is not None:
            self.sugg[0].destroy()
            self.sugg = None

    def move_suggestion(self, step):
        if self.sugg is None:
            return "break"
        lb = self.sugg[1]
        cur = lb.curselection()
        i = (cur[0] + step) if cur else (0 if step > 0 else lb.size() - 1)
        i = max(0, min(lb.size() - 1, i))
        lb.selection_clear(0, "end")
        lb.selection_set(i)
        lb.see(i)
        return "break"

    def pick_suggestion(self):
        if self.sugg is None:
            return
        cur = self.sugg[1].curselection()
        if cur:
            name = self.sugg_names[cur[0]]
            self.entry.delete(0, "end")
            self.entry.insert(0, name)
            self.search(name)

    def on_entry_return(self, event=None):
        if self.sugg is not None and self.sugg[1].curselection():
            self.pick_suggestion()
        else:
            self.search()

    # ---------------------------------------------------------------- build orders
    def build_bo_tab(self, page):
        cfg = load_config()
        C = COLORS
        page.columnconfigure(0, weight=5, uniform="bo")
        page.columnconfigure(1, weight=6, uniform="bo")
        page.rowconfigure(0, weight=1)

        # === colonne gauche : bibliothèque
        outer, lib = make_panel(page, "Bibliothèque", "source : Spawning Tool")
        outer.grid(row=0, column=0, sticky="nsew", padx=(0, 8))

        f = tk.Frame(lib, bg=C["panel"])
        f.pack(fill="x")
        make_label(f, "MATCHUP", 8, C["dim"], "bold").grid(row=0, column=0, sticky="w")
        make_label(f, "TYPE", 8, C["dim"], "bold").grid(row=0, column=1, sticky="w", padx=8)
        make_label(f, "TRI", 8, C["dim"], "bold").grid(row=0, column=2, sticky="w")
        self.bo_matchup = ttk.Combobox(f, values=ST_MATCHUPS, width=7, state="readonly")
        self.bo_matchup.set(cfg.get("bo_matchup", "Tous"))
        self.bo_matchup.grid(row=1, column=0, sticky="w")
        self.bo_type = ttk.Combobox(f, values=list(ST_TYPES), width=13, state="readonly")
        self.bo_type.set("Tous")
        self.bo_type.grid(row=1, column=1, sticky="w", padx=8)
        self.bo_sort = ttk.Combobox(f, values=list(ST_SORTS), width=11, state="readonly")
        self.bo_sort.set("Populaires")
        self.bo_sort.grid(row=1, column=2, sticky="w")
        for cb in (self.bo_matchup, self.bo_type, self.bo_sort):
            cb.bind("<<ComboboxSelected>>", lambda e: self.bo_search(1))

        # favoris du compte Spawning Tool (connexion : onglet Réglages)
        acc = tk.Frame(lib, bg=C["panel"])
        acc.pack(fill="x", pady=(8, 0))
        self.bo_fav = tk.BooleanVar(value=bool(cfg.get("bo_fav")) and bool(self.st_session))
        make_check(acc, "★ Mes favoris uniquement", self.bo_fav, self.bo_fav_toggled).pack(side="left")

        box, self.bo_list = make_tree(lib, [
            ("title", "Build order", 160, True, "w"),
            ("matchup", "MU", 48, False, "center"),
            ("type", "Type", 95, False, "w"),
            ("rating", "Note", 56, False, "center"),
            ("votes", "Votes", 62, False, "center")])
        box.pack(fill="both", expand=True, pady=(10, 6))
        self.bo_list.bind("<Double-1>", lambda e: self.bo_pick())
        self.bo_list.bind("<Return>", lambda e: self.bo_pick())

        f = tk.Frame(lib, bg=C["panel"])
        f.pack(fill="x")
        make_label(f, "Double-clic pour charger un build", 9, C["dim"]).pack(side="left")
        make_button(f, "▶", lambda: self.bo_search(self.bo_page + 1)).pack(side="right")
        self.bo_page_lbl = make_label(f, "PAGE 1", 9, C["fg"], "bold")
        self.bo_page_lbl.pack(side="right", padx=8)
        make_button(f, "◀", lambda: self.bo_search(self.bo_page - 1)).pack(side="right")
        self.bo_page = 1

        tk.Frame(lib, bg=C["border"], height=1).pack(fill="x", pady=10)
        make_label(lib, "OU COLLE UN LIEN SPAWNING TOOL", 8, C["dim"], "bold").pack(anchor="w")
        f = tk.Frame(lib, bg=C["panel"])
        f.pack(fill="x", pady=(4, 0))
        self.bo_url = ttk.Entry(f)
        self.bo_url.pack(side="left", fill="x", expand=True)
        self.bo_url.bind("<Return>", lambda e: self.bo_load(self.bo_url.get()))
        make_button(f, "Charger", lambda: self.bo_load(self.bo_url.get()), primary=True).pack(side="left", padx=(8, 0))

        # === colonne droite : build actif
        outer, act = make_panel(page, "Build actif")
        outer.grid(row=0, column=1, sticky="nsew")

        head = tk.Frame(act, bg=C["panel"])
        head.pack(fill="x")
        self.bo_title = make_label(head, "Aucun build order chargé", 15, C["gold"], "bold",
                                   anchor="w", justify="left")
        self.bo_title.pack(side="left", fill="x", expand=True)
        make_button(head, "✕ Retirer", self.bo_unload).pack(side="right", padx=(8, 0))
        make_button(head, "Voir sur le site", self.bo_open_site).pack(side="right")

        # prochaine étape, en grand
        nxt = tk.Frame(act, bg=C["panel2"], highlightthickness=1, highlightbackground=C["border_hi"])
        nxt.pack(fill="x", pady=(10, 8))
        tk.Frame(nxt, bg=C["accent"], width=5).pack(side="left", fill="y")
        inner = tk.Frame(nxt, bg=C["panel2"])
        inner.pack(side="left", fill="x", expand=True, padx=14, pady=8)
        make_label(inner, "PROCHAINE ÉTAPE", 8, C["accent"], "bold", bg=C["panel2"]).pack(anchor="w")
        line = tk.Frame(inner, bg=C["panel2"])
        line.pack(anchor="w", fill="x")
        self.bo_next_time = make_label(line, "--:--", 24, C["gold"], "bold", bg=C["panel2"])
        self.bo_next_time.pack(side="left")
        self.bo_next_action = make_label(line, "", 20, "#ffffff", "bold", bg=C["panel2"])
        self.bo_next_action.pack(side="left", padx=(16, 0))
        self.bo_next_note = make_label(inner, "", 10, C["dim"], bg=C["panel2"],
                                       anchor="w", justify="left", wraplength=560)
        self.bo_next_note.pack(anchor="w", fill="x")

        vrow = tk.Frame(act, bg=C["panel"])
        vrow.pack(fill="x", pady=(6, 0))
        self.bo_mute_btn = make_button(vrow, "", self.bo_toggle_voice)
        self.bo_mute_btn.pack(side="right")
        self.bo_voice_state = make_label(vrow, "", 9, C["dim"], anchor="w")
        self.bo_voice_state.pack(side="left", fill="x", expand=True)

        box, self.bo_steps = make_tree(act, [
            ("supply", "Supply", 60, False, "center"),
            ("time", "Temps", 60, False, "center"),
            ("action", "Action", 220, True, "w"),
            ("note", "Note", 280, True, "w")])
        box.pack(fill="both", expand=True, pady=(10, 0))

        self.bo_current_id = None
        self.bo_options_changed(save=False)
        self.bo_search(1)
        if cfg.get("bo_id"):
            self.bo_load(cfg["bo_id"])

    def run_bg(self, kind, fn, *args):
        """Exécute fn dans un thread et renvoie le résultat à l'interface (pas de gel)."""
        def work():
            try:
                self.events.put((kind, fn(*args)))
            except Exception as e:
                log(f"{kind} : {e}")
                self.events.put(("bo_error", str(e)))
        threading.Thread(target=work, daemon=True).start()

    def bo_search(self, page):
        page = max(1, page)
        self.bo_page_lbl.config(text="…")
        mu, kind, sort = self.bo_matchup.get(), self.bo_type.get(), self.bo_sort.get()
        fav = self.st_session if self.bo_fav.get() else None
        self.run_bg("bo_list", lambda: (page, list_builds(mu, kind, sort, page, fav)))
        cfg = load_config()
        cfg["bo_matchup"] = mu
        cfg["bo_fav"] = self.bo_fav.get()
        self.bo_save(cfg)

    # --- compte Spawning Tool
    def st_refresh_account(self):
        if self.st_session:
            self.st_lbl.config(text=f"Connecté : {self.st_user}" if self.st_user else "Connecté",
                               fg=COLORS["good"])
            self.st_btn.config(text="DÉCONNEXION")
        else:
            self.st_lbl.config(text="Non connecté à Spawning Tool", fg=COLORS["dim"])
            self.st_btn.config(text="CONNEXION")

    def st_account_clicked(self):
        if self.st_session:
            self.st_session, self.st_user = None, ""
            st_save_session(None)
            self.st_refresh_account()
            if self.bo_fav.get():
                self.bo_fav.set(False)
                self.bo_search(1)
        else:
            self.st_login_dialog()

    def bo_fav_toggled(self):
        if self.bo_fav.get() and not self.st_session:
            self.bo_fav.set(False)
            self.st_login_dialog(then_fav=True)
            return
        self.bo_search(1)

    def st_login_dialog(self, then_fav=False):
        C = COLORS
        dlg = tk.Toplevel(self)
        dlg.withdraw()  # affichée une fois centrée
        dlg.title("Connexion Spawning Tool")
        dlg.configure(bg=C["panel"], highlightthickness=1, highlightbackground=C["border_hi"])
        dlg.resizable(False, False)
        dlg.transient(self)
        body = tk.Frame(dlg, bg=C["panel"])
        body.pack(padx=24, pady=18)
        make_label(body, "◆ CONNEXION SPAWNING TOOL", 12, C["accent"], "bold").pack(anchor="w")
        make_label(body, "Pour afficher tes builds favoris. Le mot de passe n'est pas enregistré :\n"
                         "seule la session de connexion est gardée sur ce PC.",
                   9, C["dim"], justify="left").pack(anchor="w", pady=(4, 12))
        make_label(body, "IDENTIFIANT OU E-MAIL", 8, C["dim"], "bold").pack(anchor="w")
        user = ttk.Entry(body, width=34, font=font(11))
        user.pack(anchor="w", pady=(2, 8))
        user.insert(0, self.st_user or "")
        make_label(body, "MOT DE PASSE", 8, C["dim"], "bold").pack(anchor="w")
        pwd = ttk.Entry(body, width=34, font=font(11), show="•")
        pwd.pack(anchor="w", pady=(2, 8))
        status = make_label(body, "", 9, C["bad"], wraplength=300, justify="left")
        status.pack(anchor="w")
        row = tk.Frame(body, bg=C["panel"])
        row.pack(fill="x", pady=(10, 0))

        def submit():
            u, p = user.get().strip(), pwd.get()
            if not u or not p:
                status.config(text="Renseigne l'identifiant et le mot de passe.")
                return
            status.config(text="Connexion…", fg=C["dim"])

            def work():
                try:
                    sid = st_login(u, p)
                    self.after(0, lambda: done(sid, u, None))
                except Exception as e:
                    msg = str(e)
                    self.after(0, lambda: done(None, u, msg))
            threading.Thread(target=work, daemon=True).start()

        def done(sid, u, err):
            if not dlg.winfo_exists():
                return
            if err:
                status.config(text=err, fg=C["bad"])
                return
            self.st_session, self.st_user = sid, u
            try:
                st_save_session(sid, u)
            except OSError as e:
                log(f"Session Spawning Tool non enregistrée : {e}")
            log("Connecté à Spawning Tool")
            dlg.destroy()
            self.st_refresh_account()
            if then_fav:
                self.bo_fav.set(True)
            self.bo_search(1)

        make_button(row, "Se connecter", submit, primary=True).pack(side="right")
        make_button(row, "Annuler", dlg.destroy).pack(side="right", padx=8)
        for w in (user, pwd):
            w.bind("<Return>", lambda e: submit())
        dlg.update_idletasks()
        x = self.winfo_rootx() + (self.winfo_width() - dlg.winfo_reqwidth()) // 2
        y = self.winfo_rooty() + (self.winfo_height() - dlg.winfo_reqheight()) // 3
        dlg.geometry(f"+{max(0, x)}+{max(0, y)}")
        dlg.deiconify()
        dlg.grab_set()
        (pwd if self.st_user else user).focus_set()

    def bo_pick(self):
        sel = self.bo_list.selection()
        if sel:
            self.bo_load(sel[0])

    def bo_load(self, ref):
        if ref and str(ref).strip():
            self.bo_title.config(text="Chargement du build order…")
            self.run_bg("bo_loaded", load_build, str(ref).strip())

    def bo_open_site(self):
        import webbrowser
        m = re.search(r"\d+", self.bo_url.get() or "")
        bid = self.bo_current_id or (m.group(0) if m else None)
        webbrowser.open(f"{ST_BASE}/build/{bid}/" if bid else f"{ST_BASE}/build/")

    def bo_test_voice(self):
        steps = self.coach.steps
        text = step_speech(steps[0], self.bo_buildings.get(), self.bo_notes.get()) if steps else ""
        self.speaker.say(text or ("Le guide vocal est prêt." if self.bo_voice.get() == "Français"
                                  else "Voice guide ready."))

    def bo_toggle_voice(self):
        """Coupe (ou remet) la voix du guide, et interrompt immédiatement l'annonce en cours."""
        self.bo_enabled.set(not self.bo_enabled.get())
        if not self.bo_enabled.get():
            self.speaker.stop()
        self.bo_options_changed()

    def bo_options_changed(self, save=True):
        try:
            lead = max(0, min(15, int(self.bo_lead.get())))
        except ValueError:
            lead = 3
        self.coach.enabled = self.bo_enabled.get()
        self.coach.buildings_only = self.bo_buildings.get()
        self.coach.with_notes = self.bo_notes.get()
        self.coach.lead = lead
        self.speaker.set_voice("fr-FR" if self.bo_voice.get() == "Français" else "en-US")
        if hasattr(self, "bo_voice_state"):
            state = (f"🔊 Guide vocal activé · voix {self.bo_voice.get().lower()} · {lead} s avant le timing"
                     + (" · bâtiments seulement" if self.bo_buildings.get() else "")
                     if self.bo_enabled.get() else "🔇 Guide vocal désactivé")
            self.bo_voice_state.config(text=state + "   (options dans Réglages)")
            self.bo_mute_btn.config(text="🔇 COUPER LA VOIX" if self.bo_enabled.get() else "🔊 ACTIVER LA VOIX")
        if save:
            cfg = load_config()
            cfg.update(bo_enabled=self.bo_enabled.get(), bo_buildings_only=self.bo_buildings.get(),
                       bo_notes=self.bo_notes.get(), bo_lead=lead, bo_voice=self.bo_voice.get())
            self.bo_save(cfg)

    def bo_save(self, cfg):
        """N'écrit les préférences que si config.json existe déjà (premier lancement géré à part)."""
        if os.path.exists(CONFIG_FILE):
            try:
                save_config(cfg)
            except OSError as e:
                log(f"Impossible d'enregistrer la config : {e}")

    def bo_unload(self):
        """Retire le build order affiché : plus d'annonces, et il ne sera pas rechargé au prochain lancement."""
        self.speaker.stop()
        self.coach.set_build("", [])
        self.bo_current_id = None
        self.bo_title.config(text="Aucun build order chargé")
        self.bo_steps.delete(*self.bo_steps.get_children())
        self.bo_next_time.config(text="--:--")
        self.bo_next_action.config(text="")
        self.bo_next_note.config(text="")
        cfg = load_config()
        if cfg.pop("bo_id", None) is not None:
            self.bo_save(cfg)
        log("Build order retiré")

    def bo_show_step(self, idx):
        kids = self.bo_steps.get_children()
        for n, i in enumerate(kids):
            tags = ["odd"] if n % 2 else []
            if n < idx:
                tags = ["done"]
            elif n == idx:
                tags = ["next"]
            self.bo_steps.item(i, tags=tags)
        steps = self.coach.steps
        if idx < len(steps):
            s = steps[idx]
            self.bo_next_time.config(text=fmt_dur(s["time"]))
            self.bo_next_action.config(text=s["action"])
            self.bo_next_note.config(text=s["note"])
            self.bo_steps.see(kids[idx])
        else:
            self.bo_next_time.config(text="✓")
            self.bo_next_action.config(text="Build order terminé" if steps else "")
            self.bo_next_note.config(text="")

    def bo_event(self, kind, payload):
        if kind == "bo_list":
            page, builds = payload
            self.bo_page = page
            self.bo_page_lbl.config(text=f"PAGE {page}")
            self.bo_list.delete(*self.bo_list.get_children())
            for n, b in enumerate(builds):
                self.bo_list.insert("", "end", iid=b["id"], tags=("odd",) if n % 2 else (), values=(
                    b["title"], b["matchup"], b["type"], b["rating"], b["votes"]))
        elif kind == "bo_loaded":
            bid, title, steps = payload
            self.bo_current_id = bid
            self.coach.set_build(title, steps)
            self.bo_title.config(text=f"{title}   ·   {len(steps)} étapes")
            self.bo_steps.delete(*self.bo_steps.get_children())
            for i, s in enumerate(steps):
                self.bo_steps.insert("", "end", iid=str(i), values=(
                    s["supply"], fmt_dur(s["time"]), s["action"], s["note"]))
            self.bo_show_step(0)
            cfg = load_config()
            cfg["bo_id"] = bid
            self.bo_save(cfg)
            log(f"Build order chargé : {bid} {title}")
        elif kind == "bo_step":
            self.bo_show_step(payload)
        elif kind == "bo_error":
            if "expirée" in payload:  # session Spawning Tool périmée : on se déconnecte proprement
                self.st_session = None
                st_save_session(None)
                self.st_refresh_account()
                self.st_lbl.config(text="Session expirée : reconnecte-toi", fg=COLORS["warn"])
                self.bo_page_lbl.config(text=f"PAGE {self.bo_page}")
                return
            self.bo_title.config(text=f"Erreur : {payload}")

    def process_events(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "status_api":
                    self.set_chip(self.lbl_api, "connecté" if payload else "non détecté", payload)
                elif kind == "status_db":
                    self.set_chip(self.lbl_db, payload, True)
                elif kind == "status_pulse":
                    self.set_chip(self.lbl_pulse, payload, True)
                elif kind == "status_day":
                    self.set_chip(self.lbl_day, payload)
                elif kind == "game":
                    self.show_cards(game_cards(payload), overlay=self.show_overlay.get())
                elif kind == "mmr":
                    self.show_mmr(*payload)
                elif kind == "hide":
                    self.close_overlay()
                elif kind == "launch":
                    self.lbl_launch.config(text=payload)
                elif kind == "request_status":
                    self.req_lbl.config(text=f"Dernière demande : {payload}")
                elif kind == "update_ready":
                    self.install_update(*payload)
                elif kind.startswith("bo_"):
                    self.bo_event(kind, payload)
        except queue.Empty:
            pass
        self.after(200, self.process_events)

    def install_update(self, tag, new):
        # jamais en pleine partie : on attend le retour au menu
        if self.game_watcher.current is not None:
            self.after(30000, lambda: self.install_update(tag, new))
            return
        log(f"Mise à jour : installation de {tag} et redémarrage")
        try:
            apply_update(new)
        except Exception as e:
            log(f"Mise à jour : échec de l'installation : {e}")
            return
        try:
            self.speaker.stop()
        except Exception:
            pass
        self.destroy()
        os._exit(0)

    def open_overlay(self, cards):
        self.close_overlay()
        C = COLORS
        ov = tk.Toplevel(self)
        ov.overrideredirect(True)
        ov.attributes("-topmost", True)
        ov.attributes("-alpha", 0.94)
        ov.configure(bg=C["bg"], highlightthickness=2, highlightbackground=C["border_hi"])
        head = tk.Frame(ov, bg=C["bg"])
        head.pack(fill="x", padx=14, pady=(8, 0))
        tk.Label(head, text="◆ ADVERSAIRES", bg=C["bg"], fg=C["accent"],
                 font=font(10, "bold")).pack(side="left")
        tk.Label(head, text="clic pour fermer", bg=C["bg"], fg=C["dim"], font=font(8)).pack(side="right")
        body = tk.Frame(ov, bg=C["bg"])
        body.pack(padx=8, pady=(0, 8))
        render_cards(body, cards, on_click=self.close_overlay)
        for w in (ov, head) + tuple(head.winfo_children()):
            w.bind("<Button-1>", lambda e: self.close_overlay())
        ov.update_idletasks()
        x = (ov.winfo_screenwidth() - ov.winfo_reqwidth()) // 2
        ov.geometry(f"+{x}+20")
        self.overlay = ov
        self.overlay_body = body
        self.overlay_seq = 0
        self.overlay_prev_fg = self.foreground_window()
        self.make_no_activate(ov)
        self.restore_foreground()

    def close_overlay(self):
        if self.overlay is not None:
            self.overlay.destroy()
            self.overlay = None
            self.restore_foreground()

    # --- l'overlay ne doit jamais voler le focus au jeu
    @staticmethod
    def foreground_window():
        try:
            import ctypes
            return ctypes.windll.user32.GetForegroundWindow()
        except Exception:
            return None

    @staticmethod
    def make_no_activate(win):
        """Fenêtre non activable : un clic dessus ne retire pas le focus à SC2."""
        try:
            import ctypes
            u32 = ctypes.windll.user32
            win.update_idletasks()
            hwnd = u32.GetAncestor(win.winfo_id(), 2) or win.winfo_id()  # GA_ROOT
            GWL_EXSTYLE, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW = -20, 0x08000000, 0x00000080
            u32.SetWindowLongW(hwnd, GWL_EXSTYLE,
                               u32.GetWindowLongW(hwnd, GWL_EXSTYLE) | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
        except Exception:
            log("Overlay : impossible de le rendre non activable")

    def restore_foreground(self):
        """Si l'appli a pris le premier plan à cause de l'overlay, rend la main à la fenêtre d'avant (SC2)."""
        prev = getattr(self, "overlay_prev_fg", None)
        if not prev:
            return
        try:
            import ctypes
            u32 = ctypes.windll.user32
            pid_fg, pid_prev = ctypes.c_ulong(), ctypes.c_ulong()
            u32.GetWindowThreadProcessId(u32.GetForegroundWindow(), ctypes.byref(pid_fg))
            u32.GetWindowThreadProcessId(prev, ctypes.byref(pid_prev))
            if pid_fg.value == os.getpid() and pid_prev.value != os.getpid() and u32.IsWindow(prev):
                u32.SetForegroundWindow(prev)
        except Exception:
            log("Overlay : impossible de rendre la main à SC2")


def report_crash(exc_type, exc, tb):
    """Écrit l'erreur dans sc2_scout_crash.txt et l'affiche, au lieu de mourir en silence."""
    import platform
    import traceback
    text = "".join(traceback.format_exception(exc_type, exc, tb))
    info = f"{datetime.now():%Y-%m-%d %H:%M:%S}  Windows {platform.version()}  Python {sys.version}\n"
    path = os.path.join(BASE_DIR, "sc2_scout_crash.txt")
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(info + text + "\n")
    except OSError:
        path = "(impossible d'écrire le fichier)"
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(
            None, f"{text[-1500:]}\n\nDétails enregistrés dans :\n{path}", "SC2 Scout - erreur", 0x10)
    except Exception:
        pass


if __name__ == "__main__":
    try:
        app = App()
        app.report_callback_exception = lambda *a: (log("Erreur interface"), report_crash(*a))
        app.mainloop()
    except Exception:
        report_crash(*sys.exc_info())
        sys.exit(1)
