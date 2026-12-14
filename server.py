#!/usr/bin/env python3
"""Lotster - een muziek-tijdlijnspel voor vrienden.

Start:  python3 server.py      (daarna http://localhost:8000)
Geen extra pakketten nodig: alleen de standaard Python-bibliotheek.
"""
import csv
import hmac
import io
import json
import os
import random
import re
import socket
import string
import threading
import time
import unicodedata
import urllib.parse
from difflib import SequenceMatcher
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(ROOT, "static")
try:   # versie van de pagina: open tabbladen met een oude versie laden zichzelf opnieuw
    import hashlib
    with open(os.path.join(STATIC, "index.html"), "rb") as _f:
        BUILD = hashlib.md5(_f.read()).hexdigest()[:10]
except Exception:
    BUILD = "dev"
PORT = int(os.environ.get("PORT", "8000"))
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
TEAM_COLORS = ["#ff4d6d", "#4dabf7", "#ffd43b", "#69db7c", "#b197fc", "#ff922b"]
TEAM_NAMES = ["Rood", "Blauw", "Geel", "Groen", "Paars", "Oranje"]
MAX_COINS = 5
MODES = {
    "original": {"coins": 2, "bonus": True, "name": False, "year": False},
    "pro": {"coins": 5, "bonus": False, "name": True, "year": False},
    "expert": {"coins": 3, "bonus": False, "name": True, "year": True},
    "coop": {"coins": 5, "bonus": False, "name": False, "year": False},
    "solo": {"coins": 3, "bonus": True, "name": False, "year": False},    # alleen spelen: fout kost een muntje, artiest/titel goed levert er een op
    "race": {"coins": 0, "bonus": False, "name": False, "year": False},   # snelste team dat artiest + titel raadt krijgt de kaart
}
BUY_COST = 3
ROOM_TTL = 12 * 3600
ONLINE_WINDOW = 35

rooms = {}
rooms_lock = threading.Lock()


def load_password():
    """Groepswachtwoord: uit de omgeving (LOTSTER_PASSWORD) of uit wachtwoord.txt (wordt aangemaakt)."""
    pw = os.environ.get("LOTSTER_PASSWORD")
    if pw:
        return pw.strip()
    path = os.path.join(ROOT, "wachtwoord.txt")
    if not os.path.exists(path):
        words = ["disco", "vinyl", "radio", "gitaar", "drums", "neon", "cassette", "jukebox", "ritme", "refrein"]
        pw = "%s-%s-%d" % (random.choice(words), random.choice(words), random.randint(10, 99))
        with open(path, "w") as f:
            f.write(pw + "\n")
    with open(path) as f:
        return f.read().strip()


PASSWORD = load_password()


def check_password(data):
    if PASSWORD and not hmac.compare_digest((data.get("pw") or "").strip().lower(), PASSWORD.lower()):
        raise GameError("Verkeerd wachtwoord")


def share_url():
    path = os.path.join(ROOT, "link.txt")
    try:
        with open(path) as f:
            link = f.read().strip()
        if link:
            return link
    except OSError:
        pass
    return LAN_URL


# --------------------------------------------------------------------------
# Spotify (openbare embed-pagina's, geen API-sleutel nodig)
# --------------------------------------------------------------------------

def http_get(url, timeout=15, tries=6):
    """Haalt een pagina op. Bij 'te veel verzoeken' (429) of een storing even wachten en opnieuw."""
    for attempt in range(tries):
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or attempt == tries - 1:
                raise
            ra = e.headers.get("Retry-After", "")
            wait = min(30, max(int(ra) if ra.isdigit() else 0, 3 * 2 ** attempt))
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == tries - 1:
                raise
            wait = 2 * (attempt + 1)
        time.sleep(wait + random.random())


def embed_entity(kind, sid, tries=6):
    html = http_get("https://open.spotify.com/embed/%s/%s" % (kind, sid), tries=tries)
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, re.S)
    if not m:
        raise ValueError("Spotify-pagina kon niet gelezen worden")
    entity = json.loads(m.group(1))["props"]["pageProps"]["state"]["data"]["entity"]
    return entity, html


def parse_spotify_ref(text):
    m = re.search(r"(playlist|album|track)[/:]([A-Za-z0-9]{22})", text or "")
    if not m:
        return None, None
    return m.group(1), m.group(2)


def track_id_from(text):
    m = re.search(r"track[/:]([A-Za-z0-9]{22})", text or "")
    return m.group(1) if m else None


_track_cache = {}
_track_cache_lock = threading.Lock()


def fetch_track(tid):
    """Haalt jaartal/hoes/fragment van een nummer op. Resultaten worden onthouden, dus opnieuw importeren is direct klaar."""
    with _track_cache_lock:
        hit = _track_cache.get(tid)
    if hit:
        return dict(hit)
    res = _fetch_track(tid)
    with _track_cache_lock:
        if len(_track_cache) > 20000:
            _track_cache.clear()
        _track_cache[tid] = dict(res)
    return res


def _fetch_track(tid):
    # weinig herkansingen: bij een Spotify-blokkade (429) snel door naar iTunes/Deezer i.p.v. minuten wachten
    e, html = embed_entity("track", tid, tries=2)
    iso = ((e.get("releaseDate") or {}).get("isoString") or "")
    year = int(iso[:4]) if iso[:4].isdigit() else None
    cover = None
    m = re.search(r"https://image-cdn-[a-z]+\.spotifycdn\.com/image/ab67616d00001e02[a-f0-9]+", html)
    if not m:
        m = re.search(r"https://(?:image-cdn-[a-z]+\.spotifycdn\.com|i\.scdn\.co)/image/[a-f0-9]+", html)
    if m:
        cover = m.group(0)
    return {
        "id": tid,
        "title": e.get("title") or e.get("name") or "?",
        "artist": ", ".join(a.get("name", "") for a in (e.get("artists") or [])) or "?",
        "year": year,
        "preview": (e.get("audioPreview") or {}).get("url"),
        "cover": cover,
    }


# ---- reserve-fragmenten (Deezer / iTunes) voor nummers zonder Spotify-preview ----

def _n(text):
    t = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


def _clean_title(t):
    t = re.sub(r"\(.*?\)|\[.*?\]", "", t or "")
    return re.split(r"\s+-\s+", t)[0].strip()


def _same_song(title, artist, r_title, r_artist):
    a, ra = _n((artist or "").split(",")[0]), _n(r_artist)
    if not a or not ra or not (a in ra or ra in a):
        return False
    ct, rt = _n(_clean_title(title)), _n(_clean_title(r_title))
    return bool(ct and rt) and (ct == rt or ct in rt or rt in ct or SequenceMatcher(None, ct, rt).ratio() > 0.75)


_alt_cache = {}


def find_alt_preview(title, artist):
    key = ((artist or "").lower(), (title or "").lower())
    if key in _alt_cache:
        return _alt_cache[key]
    res = _find_alt_preview(title, artist)
    if res:                                    # niets gevonden niet onthouden, dan probeert hij het later opnieuw
        if len(_alt_cache) > 20000:
            _alt_cache.clear()
        _alt_cache[key] = res
    return res


def _find_alt_preview(title, artist):
    q = "%s %s" % ((artist or "").split(",")[0], _clean_title(title))
    try:
        d = json.loads(http_get("https://api.deezer.com/search?q=" + urllib.parse.quote(q) + "&limit=10"))
        for r in d.get("data") or []:
            if r.get("preview") and _same_song(title, artist, r.get("title", ""), (r.get("artist") or {}).get("name", "")):
                return "/api/deezer/%d" % r["id"]          # verse link wordt bij afspelen opgehaald
    except Exception:
        pass
    try:
        d = json.loads(http_get("https://itunes.apple.com/search?" + urllib.parse.urlencode(
            {"term": q, "entity": "song", "limit": 10})))
        for r in d.get("results") or []:
            if r.get("previewUrl") and _same_song(title, artist, r.get("trackName", ""), r.get("artistName", "")):
                return r["previewUrl"]
    except Exception:
        pass
    yt = find_youtube_id(title, artist)
    return "yt:" + yt if yt else None


def find_youtube_id(title, artist):
    """Laatste reserve: zoek het nummer op YouTube (zonder API-sleutel)."""
    try:
        q = "%s %s audio" % ((artist or "").split(",")[0], _clean_title(title))
        req = urllib.request.Request(
            "https://www.youtube.com/results?sp=EgIQAQ%253D%253D&search_query=" + urllib.parse.quote(q),
            headers={"User-Agent": UA, "Accept-Language": "en", "Cookie": "CONSENT=YES+1"})
        with urllib.request.urlopen(req, timeout=15) as r:
            html = r.read().decode("utf-8", "replace")
        m = re.search(r"var ytInitialData = (\{.*?\});</script>", html, re.S)
        if not m:
            return None
        data = json.loads(m.group(1))
        sections = data["contents"]["twoColumnSearchResultsRenderer"]["primaryContents"]["sectionListRenderer"]["contents"]
        want = _n(_clean_title(title))
        first = None
        for sec in sections:
            for it in (sec.get("itemSectionRenderer") or {}).get("contents", []):
                v = it.get("videoRenderer")
                if not v:
                    continue
                vt = _n("".join(r.get("text", "") for r in v.get("title", {}).get("runs", [])))
                length = (v.get("lengthText") or {}).get("simpleText", "")
                parts = [int(x) for x in length.split(":") if x.isdigit()]
                secs = sum(p * 60 ** i for i, p in enumerate(reversed(parts)))
                if not secs or secs > 12 * 60:
                    continue
                if "live" in vt.split() and "live" not in want.split():
                    continue
                first = first or v["videoId"]
                if want and want in vt:
                    return v["videoId"]
        return first
    except Exception:
        return None


# ---- artiest/titel raden: nakijken met ruimte voor spelfouten ----

def _guess_norm(text, title=False):
    t = _clean_title(text) if title else (text or "")
    if title:
        t = re.sub(r"\b(feat|ft|featuring)\b.*", " ", t, flags=re.I)
    t = _n(t.replace("&", " and ").replace("+", " and "))
    t = re.sub(r"\b(en)\b", "and", t)
    t = re.sub(r"^(the|de|het) ", "", t)
    return t.replace(" ", "")          # spaties tellen niet mee: "acdc" == "ac dc"


def _score(guess, target):
    if not guess or not target:
        return 0.0
    if guess == target:
        return 1.0
    r = SequenceMatcher(None, guess, target).ratio()
    short, long_ = sorted((guess, target), key=len)
    if len(short) >= 4 and short in long_ and len(short) >= 0.6 * len(long_):
        r = max(r, 0.9)            # duidelijk stuk van een lange titel/naam
    return r


def _verdict(score, target_len):
    need = 0.85 if target_len <= 6 else 0.75
    return "ok" if score >= need else ("close" if score >= 0.55 else "no")


def check_guess(guess, track):
    g_artist = _guess_norm(guess.get("artist"))
    g_title = _guess_norm(guess.get("title"), title=True)
    artists = [a for a in re.split(r",|;|\s&\s|\sx\s|\sfeat\.?\s|\sand\s", track.get("artist") or "") if a.strip()]
    targets = [_guess_norm(a) for a in artists] + [_guess_norm(track.get("artist"))]
    a_scores = [(_score(g_artist, t), t) for t in targets if t]
    a_best = max(a_scores) if a_scores else (0.0, "")
    t_target = _guess_norm(track.get("title"), title=True)
    t_score = _score(g_title, t_target)
    y = str(guess.get("year") or "").strip()
    return {
        "artist": (guess.get("artist") or "").strip(), "title": (guess.get("title") or "").strip(), "year": y,
        "artist_v": _verdict(a_best[0], len(a_best[1])) if g_artist else "empty",
        "title_v": _verdict(t_score, len(t_target)) if g_title else "empty",
        "year_v": ("ok" if y.isdigit() and int(y) == track.get("year") else "no") if y else "empty",
    }


def itunes_track(title, artist):
    """Reserve als Spotify een nummer niet geeft: jaartal (oudste uitgave), fragment en hoes via iTunes."""
    try:
        q = "%s %s" % (artist or "", _clean_title(title))
        d = json.loads(http_get("https://itunes.apple.com/search?" + urllib.parse.urlencode(
            {"term": q, "entity": "song", "limit": 25}), tries=3))
    except Exception:
        return None
    extra = re.compile(r"\b(live|remix|mix|demo|karaoke|instrumental|acoustic|akoestisch|cover|version|versie|edit)\b", re.I)
    hits = [r for r in d.get("results") or []
            if (r.get("releaseDate") or "")[:4].isdigit()
            and _same_song(title, artist, r.get("trackName", ""), r.get("artistName", ""))
            and (extra.search(title or "") or not extra.search(r.get("trackName", "") + " " + (r.get("collectionName") or "")))]
    if not hits:
        return None
    years = [int(r["releaseDate"][:4]) for r in hits]
    year = max(set(years), key=lambda y: (years.count(y), -y))   # vaakst voorkomend, bij gelijkspel het oudste
    first = next(r for r in hits if int(r["releaseDate"][:4]) == year)
    return {"year": year,
            "preview": next((r["previewUrl"] for r in hits if r.get("previewUrl")), None),
            "cover": (first.get("artworkUrl100") or "").replace("100x100", "300x300") or None}


MAX_TRACKS = 1000
FAVORITES = []   # (titel, artiest) in kleine letters: zo'n nummer komt elk spel in de eerste rondes
IMPORT_WORKERS = int(os.environ.get("IMPORT_WORKERS", "4"))   # tegelijk ophalen; bij veel 429-fouten lager zetten


def clean_saved_track(it):
    """Controleert een nummer uit een bewaarde playlist, zodat er geen rommel in het spel komt."""
    if not isinstance(it, dict):
        return None
    title, artist = str(it.get("title") or "").strip()[:200], str(it.get("artist") or "").strip()[:200]
    if not title:
        return None
    year = it.get("year")
    year = int(year) if isinstance(year, (int, float, str)) and str(year).strip().isdigit() and 1000 < int(year) < 3000 else None
    prev = str(it.get("preview") or "")
    if not (prev.startswith("https://") or re.fullmatch(r"/api/deezer/\d+", prev) or re.fullmatch(r"yt:[\w-]{6,20}", prev)):
        prev = None
    cover = str(it.get("cover") or "")
    tid = str(it.get("id") or "")
    return {"id": tid if re.fullmatch(r"[A-Za-z0-9]{22}", tid) else None, "title": title, "artist": artist or "?",
            "year": year, "preview": prev, "cover": cover if cover.startswith("https://") else None}


_deezer_cache = {}


def deezer_preview_url(track_id):
    hit = _deezer_cache.get(track_id)
    if hit and hit[1] > time.time():
        return hit[0]
    d = json.loads(http_get("https://api.deezer.com/track/%d" % track_id))
    url = d.get("preview")
    if url:
        _deezer_cache[track_id] = (url, time.time() + 600)
    return url


def ids_from_collection(kind, sid):
    e, _ = embed_entity(kind, sid)
    out = []
    for t in e.get("trackList") or []:
        tid = track_id_from(t.get("uri", ""))
        if tid:
            out.append({"id": tid, "title": t.get("title"), "artist": t.get("subtitle"),
                        "preview": (t.get("audioPreview") or {}).get("url")})
    return out, e.get("name") or e.get("title") or "playlist"


def rows_from_csv(text):
    """Leest een CSV-export (bijv. van Exportify). Kolommen worden flexibel herkend."""
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    if not reader.fieldnames:
        raise ValueError("CSV is leeg")
    keys = {k: (k or "").strip().lower() for k in reader.fieldnames}

    def find(*cands):
        for k, low in keys.items():
            for c in cands:
                if c in low:
                    return k
        return None

    k_uri = find("track uri", "uri", "spotify", "url", "link")
    k_title = find("track name", "title", "titel", "nummer", "song")
    if k_title is None:
        k_title = find("name", "naam")
    k_artist = find("artist", "artiest")
    k_year = find("release date", "year", "jaar", "release")
    out = []
    for row in reader:
        tid = track_id_from(row.get(k_uri, "") if k_uri else "")
        year = None
        if k_year:
            m = re.search(r"\d{4}", row.get(k_year) or "")
            year = int(m.group(0)) if m else None
        title = (row.get(k_title) or "").strip() if k_title else ""
        artist = (row.get(k_artist) or "").strip() if k_artist else ""
        artist = artist.replace(";", ", ")
        if tid or (title and year):
            out.append({"id": tid, "title": title or None, "artist": artist or None, "year": year})
    if not out:
        raise ValueError("Geen nummers gevonden in de CSV (verwacht kolommen zoals Track URI / Track Name / Artist / Release Date)")
    return out


# --------------------------------------------------------------------------
# Room / spellogica
# --------------------------------------------------------------------------

class GameError(Exception):
    pass


class Room:
    def __init__(self, code, host_pid, host_name):
        self.code = code
        self.host = host_pid
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.version = 0
        self.touched = time.time()
        self.players = {host_pid: {"name": host_name, "team": 0, "online": 0}}
        self.settings = {"teams": 2, "win": 10, "coins": 2, "mode": "original", "steal": True}
        self.played = set()     # nummers uit eerdere spellen in deze room: komen niet opnieuw
        self.teams = []
        self.make_teams(2)
        self.tracks = []
        self.imports = {"busy": False, "done": 0, "total": 0, "message": "", "error": ""}
        self.phase = "lobby"
        self.reset_game_state()

    def reset_game_state(self):
        self.deck = []
        self.turn = 0
        self.current = None
        self.pending_slot = None
        self.challenges = []
        self.passed = set()
        self.result = None
        self.guess = {}
        self.steals = {}
        self.round = 0
        self.winner = None
        self.log = []
        for t in self.teams:
            t["cards"] = []
            t["coins"] = 0

    def make_teams(self, n):
        old = self.teams
        self.teams = []
        for i in range(n):
            name = old[i]["name"] if i < len(old) else "Team " + TEAM_NAMES[i]
            self.teams.append({"name": name, "color": TEAM_COLORS[i], "cards": [], "coins": 0})
        for p in self.players.values():
            if p["team"] is not None and p["team"] >= n:
                p["team"] = None

    def changed(self):
        self.version += 1
        self.touched = time.time()
        self.cond.notify_all()

    def add_log(self, text):
        self.log.append(text)
        self.log = self.log[-12:]

    # ---- helpers ----
    def team_of(self, pid):
        p = self.players.get(pid)
        return None if p is None else p["team"]

    @property
    def mode(self):
        return MODES[self.settings["mode"]]

    def emptiest_team(self):
        counts = [sum(1 for p in self.players.values() if p["team"] == i) for i in range(len(self.teams))]
        return counts.index(min(counts))

    def active_empty(self):
        return not any(p["team"] == self.turn for p in self.players.values())

    def can_act_for_active(self, pid):
        # Alleen het team dat aan de beurt is. De host mag alleen invallen als dat team geen spelers heeft.
        return self.team_of(pid) == self.turn or (pid == self.host and self.active_empty())

    @staticmethod
    def fits(cards, slot, year):
        lo = cards[slot - 1]["year"] if slot > 0 else -10 ** 9
        hi = cards[slot]["year"] if slot < len(cards) else 10 ** 9
        return lo <= year <= hi

    @staticmethod
    def insert_card(team, card):
        team["cards"].append(card)
        team["cards"].sort(key=lambda c: c["year"])

    def force_favorite(self):
        """Zet 'Bad Times' (Imael Angel) altijd in de eerste rondes als hij in de stapel zit."""
        i = next((k for k, c in enumerate(self.deck) if self.is_favorite(c)), None)
        if i is None:
            return
        card = self.deck.pop(i)
        # de stapel wordt van achteren gepakt: zet hem bij de eerste 1-3 beurten
        self.deck.insert(max(0, len(self.deck) - random.randint(0, 2)), card)

    @staticmethod
    def track_key(c):
        return c.get("id") or "%s|%s" % (_n(c.get("title")), _n(c.get("artist")))

    @staticmethod
    def is_favorite(c):
        title, artist = _n(c.get("title")), _n(c.get("artist"))
        return any(ft in title and fa in artist for ft, fa in FAVORITES)

    def draw(self):
        if not self.deck:
            return None
        card = self.deck.pop()
        self.played.add(self.track_key(card))
        return card

    def start_turn(self):
        self.current = self.draw()
        self.pending_slot = None
        self.challenges = []
        self.passed = set()
        self.result = None
        self.guess = {}
        self.steals = {}
        if self.current is None:
            self.finish_by_empty_deck()
            return
        self.round += 1
        self.phase = "race" if self.settings["mode"] == "race" else "placing"

    def finish_by_empty_deck(self):
        if self.settings["mode"] in ("coop", "solo"):
            self.winner = None
            self.phase = "ended"
            self.add_log("De stapel is op voordat jullie %d kaarten hadden." % self.settings["win"])
            return
        best = max(range(len(self.teams)), key=lambda i: (len(self.teams[i]["cards"]), self.teams[i]["coins"]))
        self.winner = best
        self.phase = "ended"
        self.add_log("De stapel is op! %s wint met de meeste kaarten." % self.teams[best]["name"])

    def other_teams_waiting(self):
        """Teams die nog bezwaar zouden kunnen maken."""
        challenged = {c["team"] for c in self.challenges}
        steal = self.settings.get("steal") and self.settings["mode"] not in ("coop", "solo", "race")
        return [i for i, t in enumerate(self.teams)
                if i != self.turn and (t["coins"] > 0 or steal) and i not in challenged and i not in self.passed]

    def do_reveal(self):
        team = self.teams[self.turn]
        year = self.current["year"]
        ok = self.fits(team["cards"], self.pending_slot, year)
        g = check_guess(self.guess or {}, self.current)
        res = {"correct": ok, "slot": self.pending_slot, "taker": None, "bought": False, "guess": g, "coins_won": 0}
        if ok and self.mode["name"] and not self.named_ok(g):
            res["named_wrong"] = True
            self.add_log("%s legde %s (%d) goed, maar noemde niet alles goed: kaart afgelegd." % (
                team["name"], self.current["title"], year))
        elif ok:
            self.insert_card(team, self.current)
            res["taker"] = self.turn
            self.add_log("%s plaatste %s (%d) goed!" % (team["name"], self.current["title"], year))
        elif self.settings["mode"] in ("coop", "solo"):
            team["coins"] -= 1
            self.add_log("Fout: %s is uit %d. Dat kost een muntje (nog %d)." % (self.current["title"], year, team["coins"]))
        else:
            for c in self.challenges:
                if self.fits(team["cards"], c["slot"], year):
                    self.insert_card(self.teams[c["team"]], self.current)
                    res["taker"] = c["team"]
                    self.add_log("Bezwaar van %s klopte: zij pakken %s (%d)!" % (
                        self.teams[c["team"]]["name"], self.current["title"], year))
                    break
            else:
                self.add_log("%s zat fout: %s is uit %d." % (team["name"], self.current["title"], year))
        if self.mode["bonus"]:
            earned = (g["artist_v"] == "ok") + (g["title_v"] == "ok")
            if earned:
                before = team["coins"]
                team["coins"] = min(MAX_COINS, team["coins"] + earned)
                res["coins_won"] = team["coins"] - before
                self.add_log("%s raadde %s goed: +%d muntje%s." % (
                    team["name"], " en ".join(n for n, v in (("de artiest", g["artist_v"]), ("de titel", g["title_v"])) if v == "ok"),
                    earned, "s" if earned > 1 else ""))
        res["steals"] = self.resolve_steals(g)
        self.result = res
        self.phase = "reveal"
        self.check_winner()

    def store_steal(self, team, a):
        if not self.settings.get("steal") or self.settings["mode"] in ("coop", "solo"):
            return
        g = {k: str(a.get(k) or "").strip()[:80] for k in ("artist", "title")}
        if g["artist"] or g["title"]:
            self.steals[team] = g

    def resolve_steals(self, active_guess):
        """Andere teams raden artiest/titel mee. Wat het actieve team NIET goed had, levert hen een muntje op."""
        out = []
        missed = [k for k in ("artist", "title") if active_guess.get(k + "_v") != "ok"]
        for ti, sg in sorted(self.steals.items()):
            g = check_guess(sg, self.current)
            earned = sum(1 for k in missed if g[k + "_v"] == "ok")
            team = self.teams[ti]
            before = team["coins"]
            team["coins"] = min(MAX_COINS, team["coins"] + earned)
            won = team["coins"] - before
            if won:
                self.add_log("%s stal %d muntje%s door %s goed te raden!" % (
                    team["name"], won, "s" if won > 1 else "",
                    " en ".join(n for k, n in (("artist", "de artiest"), ("title", "de titel")) if k in missed and g[k + "_v"] == "ok")))
            out.append({"team": ti, "artist": g["artist"], "title": g["title"],
                        "artist_v": g["artist_v"], "title_v": g["title_v"], "coins": won})
        return out

    def named_ok(self, g):
        return g["artist_v"] == "ok" and g["title_v"] == "ok" and (g["year_v"] == "ok" or not self.mode["year"])

    def check_winner(self):
        if self.settings["mode"] in ("coop", "solo") and self.teams[0]["coins"] <= 0:
            self.winner = None
            self.phase = "ended"
            self.add_log("De muntjes zijn op. Helaas, verloren!" if self.settings["mode"] == "solo" else "De muntjes zijn op. Helaas, samen verloren!")
            return
        win = self.settings["win"]
        leaders = [i for i, t in enumerate(self.teams) if len(t["cards"]) >= win]
        if leaders:
            self.winner = max(leaders, key=lambda i: len(self.teams[i]["cards"]))
            self.phase = "ended"
            self.add_log("%s heeft %d kaarten en wint!" % (self.teams[self.winner]["name"], len(self.teams[self.winner]["cards"])))

    # ---- acties ----
    def action(self, pid, a):
        if pid not in self.players:
            raise GameError("Je zit niet (meer) in deze room")
        t = a.get("type")
        is_host = pid == self.host
        me_team = self.team_of(pid)

        if t == "join_team":
            team = a.get("team")
            if self.phase != "lobby" and self.players[pid]["team"] is not None and not is_host:
                raise GameError("Je kunt tijdens het spel niet van team wisselen")
            if not isinstance(team, int) or not 0 <= team < len(self.teams):
                raise GameError("Onbekend team")
            self.players[pid]["team"] = team
            return

        if t == "leave":
            if pid != self.host:
                del self.players[pid]
            return

        if t == "rename_team":
            # host mag elk team hernoemen, spelers alleen hun eigen team
            i = int(a.get("team", -1))
            name = re.sub(r"\s+", " ", (a.get("name") or "")).strip()[:24]
            if not 0 <= i < len(self.teams):
                raise GameError("Onbekend team")
            if not (is_host or me_team == i):
                raise GameError("Je kunt alleen de naam van je eigen team aanpassen")
            if not name:
                raise GameError("Vul een teamnaam in")
            if any(k != i and tm["name"].lower() == name.lower() for k, tm in enumerate(self.teams)):
                raise GameError("Die naam heeft een ander team al")
            self.teams[i]["name"] = name
            return

        # ---------- lobby (host) ----------
        if self.phase == "lobby":
            if not is_host:
                raise GameError("Alleen de host kan dit doen")
            if t == "settings":
                mode = a.get("mode", self.settings["mode"])
                if mode not in MODES:
                    mode = "original"
                if mode != self.settings["mode"] and "coins" not in a:
                    a["coins"] = MODES[mode]["coins"]
                elif mode != self.settings["mode"]:
                    a["coins"] = MODES[mode]["coins"]
                self.settings["mode"] = mode
                n = int(a.get("teams", self.settings["teams"]))
                self.settings["teams"] = 1 if mode in ("coop", "solo") else max(2, min(6, n))
                self.settings["win"] = max(3, min(30, int(a.get("win", self.settings["win"]))))
                self.settings["coins"] = max(0, min(MAX_COINS, int(a.get("coins", self.settings["coins"]))))
                if "steal" in a:
                    self.settings["steal"] = bool(a.get("steal"))
                if len(self.teams) != self.settings["teams"]:
                    self.make_teams(self.settings["teams"])
                return
            if t == "import":
                if self.imports["busy"]:
                    raise GameError("Er loopt al een import")
                self.imports = {"busy": True, "done": 0, "total": 0, "message": "Playlist ophalen…", "error": ""}
                threading.Thread(target=run_import, args=(self, a.get("url"), a.get("csv")), daemon=True).start()
                return
            if t == "edit_track":
                i = int(a.get("index", -1))
                if 0 <= i < len(self.tracks):
                    y = a.get("year")
                    if y is not None and str(y).strip().isdigit():
                        self.tracks[i]["year"] = int(str(y).strip())
                return
            if t == "remove_track":
                i = int(a.get("index", -1))
                if 0 <= i < len(self.tracks):
                    self.tracks.pop(i)
                return
            if t == "fill_previews":
                missing = [x for x in self.tracks if not x.get("preview")]
                if missing and not self.imports["busy"]:
                    self.imports = {"busy": True, "done": 0, "total": len(missing),
                                    "message": "Fragmenten zoeken bij Deezer/iTunes…", "error": ""}
                    threading.Thread(target=run_fill_previews, args=(self, missing), daemon=True).start()
                return
            if t == "remove_no_preview":
                self.tracks = [x for x in self.tracks if x.get("preview")]
                return
            if t == "add_tracks":
                # een bewaarde playlist terugzetten (komt van het toestel van de host)
                if self.imports["busy"]:
                    raise GameError("Er loopt al een import")
                known = {x["id"] for x in self.tracks if x.get("id")}
                known_names = {(_n(x["title"]), _n(x["artist"])) for x in self.tracks}
                added = 0
                for it in (a.get("tracks") or [])[:MAX_TRACKS]:
                    tr = clean_saved_track(it)
                    if not tr or len(self.tracks) >= MAX_TRACKS:
                        continue
                    key = (_n(tr["title"]), _n(tr["artist"]))
                    if (tr["id"] and tr["id"] in known) or key in known_names:
                        continue
                    self.tracks.append(tr)
                    known.add(tr["id"]); known_names.add(key)
                    added += 1
                self.imports = {"busy": False, "done": 0, "total": 0, "error": "",
                                "message": "%d nummers uit \"%s\" geladen (totaal %d)." % (added, str(a.get("name") or "opgeslagen playlist")[:40], len(self.tracks))}
                return
            if t == "load_standard":
                # de vaste Lotster-playlist (standard.json naast server.py): direct erin, fragmenten op de achtergrond
                if self.imports["busy"]:
                    raise GameError("Er loopt al een import")
                known = {x["id"] for x in self.tracks if x.get("id")}
                known_names = {(_n(x["title"]), _n(x["artist"])) for x in self.tracks}
                new = []
                for it in load_standard_tracks():
                    if len(self.tracks) >= MAX_TRACKS:
                        break
                    key = (_n(it["title"]), _n(it["artist"]))
                    if it["id"] in known or key in known_names:
                        continue
                    tr = dict(it, preview=None, cover=None)
                    self.tracks.append(tr); new.append(tr)
                    known.add(it["id"]); known_names.add(key)
                self.imports = {"busy": bool(new), "done": 0, "total": len(new), "error": "",
                                "message": "Fragmenten ophalen voor de standaard playlist…" if new else "De standaard playlist staat er al in."}
                if new:
                    threading.Thread(target=run_fill_standard, args=(self, new), daemon=True).start()
                return
            if t == "reset_played":
                self.played.clear()
                return
            if t == "clear_tracks":
                self.tracks = []
                return
            if t == "start":
                usable = [x for x in self.tracks if x.get("year")]
                fresh = [x for x in usable if self.track_key(x) not in self.played or self.is_favorite(x)]
                restarted = len(fresh) < len(self.teams) + 5 and len(fresh) < len(usable)
                if restarted:
                    self.played.clear()        # alles al gespeeld: stapel begint opnieuw
                else:
                    usable = fresh
                if len(usable) < len(self.teams) + 5:
                    raise GameError("Je hebt minstens %d nummers met een jaartal nodig" % (len(self.teams) + 5))
                if self.settings["mode"] in ("coop", "solo"):
                    a["force"] = True
                for p in self.players.values():
                    if p["team"] is None:
                        p["team"] = self.emptiest_team()
                empty = [tm["name"] for i, tm in enumerate(self.teams)
                         if not any(p["team"] == i for p in self.players.values())]
                if empty and not a.get("force"):
                    raise GameError("Nog geen spelers in: %s. Druk nogmaals op Start om toch te beginnen." % ", ".join(empty))
                if self.settings["mode"] in ("coop", "solo"):
                    for p in self.players.values():
                        p["team"] = 0
                self.reset_game_state()
                if restarted:
                    self.add_log("Alle nummers zijn al gespeeld: de stapel begint opnieuw.")
                self.deck = [dict(x) for x in usable]
                random.shuffle(self.deck)
                for tm in self.teams:
                    tm["cards"] = [self.draw()]
                    tm["coins"] = self.settings["coins"]
                self.force_favorite()
                self.turn = random.randrange(len(self.teams))
                self.add_log("Het spel is begonnen! %s mag beginnen." % self.teams[self.turn]["name"])
                self.start_turn()
                return
            raise GameError("Dit kan nu niet")

        if t == "to_lobby":
            if not is_host:
                raise GameError("Alleen de host kan dit doen")
            self.phase = "lobby"
            self.reset_game_state()
            return

        if t == "give_coin":
            # host kan altijd handmatig muntjes corrigeren
            if not is_host:
                raise GameError("Alleen de host kan dit doen")
            i = int(a.get("team", -1))
            d = int(a.get("delta", 1))
            if 0 <= i < len(self.teams):
                self.teams[i]["coins"] = max(0, min(MAX_COINS, self.teams[i]["coins"] + d))
            return

        # ---------- spel: snelste vinger ----------
        if t == "race_guess":
            if self.phase != "race":
                raise GameError("Te laat, deze is al geraden!")
            if me_team is None:
                raise GameError("Kies eerst een team")
            g = check_guess({"artist": a.get("artist"), "title": a.get("title")}, self.current)
            if g["artist_v"] == "ok" and g["title_v"] == "ok":
                team = self.teams[me_team]
                self.insert_card(team, self.current)
                self.result = {"correct": True, "slot": None, "taker": me_team, "bought": False, "race": True,
                               "by": self.players[pid]["name"], "guess": g, "coins_won": 0}
                self.turn = me_team
                self.add_log("⚡ %s (%s) raadde %s – %s als eerste!" % (
                    self.players[pid]["name"], team["name"], self.current["artist"], self.current["title"]))
                self.phase = "reveal"
                self.check_winner()
                return
            part = {"ok": "✅", "close": "🟡 bijna", "no": "❌", "empty": "➖"}
            raise GameError("Nog niet goed · artiest %s · titel %s" % (part[g["artist_v"]], part[g["title_v"]]))

        if t == "race_giveup":
            if self.phase != "race" or not is_host:
                raise GameError("Alleen de host kan dit doen")
            self.result = {"correct": False, "slot": None, "taker": None, "bought": False, "race": True, "coins_won": 0}
            self.add_log("Niemand had hem: %s – %s (%d)." % (self.current["artist"], self.current["title"], self.current["year"]))
            self.phase = "reveal"
            return

        # ---------- spel ----------
        if t == "place":
            if self.phase != "placing":
                raise GameError("Je kunt nu niet plaatsen")
            if not self.can_act_for_active(pid):
                raise GameError("Jullie zijn niet aan de beurt")
            slot = int(a.get("slot", -1))
            if not 0 <= slot <= len(self.teams[self.turn]["cards"]):
                raise GameError("Ongeldige plek")
            self.pending_slot = slot
            return

        if t == "draft":
            # teamgenoten zien elkaars antwoord terwijl ze typen
            if self.phase != "placing" or not self.can_act_for_active(pid):
                raise GameError("Dit kan nu niet")
            g = dict(self.guess or {})
            for k in ("artist", "title", "year"):
                if k in a:                      # alleen het vak dat iemand aanpast
                    g[k] = str(a.get(k) or "")[:80]
            self.guess = g
            return

        if t == "lock":
            if self.phase != "placing" or not self.can_act_for_active(pid):
                raise GameError("Dit kan nu niet")
            if self.pending_slot is None:
                raise GameError("Kies eerst een plek op de tijdlijn")
            self.guess = {k: str(a.get(k) or "")[:80] for k in ("artist", "title", "year")}
            self.add_log("%s heeft de kaart geplaatst." % self.teams[self.turn]["name"])
            if self.other_teams_waiting():
                self.phase = "challenge"
            else:
                self.do_reveal()
            return

        if t == "skip":
            if self.phase != "placing" or not self.can_act_for_active(pid) or self.settings["mode"] in ("coop", "solo"):
                raise GameError("Dit kan nu niet")
            team = self.teams[self.turn]
            if team["coins"] < 1:
                raise GameError("Je hebt geen muntjes meer")
            team["coins"] -= 1
            self.add_log("%s sloeg %s (%s) over voor 1 muntje." % (
                team["name"], self.current["title"], self.current["year"]))
            self.start_turn()
            return

        if t == "approve":
            # host keurt een antwoord toch goed (als het nakijken te streng was)
            if not is_host or self.phase not in ("reveal", "ended") or not self.result or not self.result.get("guess"):
                raise GameError("Alleen de host kan dit doen")
            what = a.get("what")
            if what not in ("artist", "title", "year"):
                raise GameError("Onbekend")
            g = self.result["guess"]
            if g[what + "_v"] == "ok":
                return
            g[what + "_v"] = "ok"
            team = self.teams[self.turn]
            if self.mode["bonus"] and what in ("artist", "title"):
                before = team["coins"]
                team["coins"] = min(MAX_COINS, team["coins"] + 1)
                self.result["coins_won"] += team["coins"] - before
            if self.result.get("named_wrong") and self.named_ok(g):
                self.result["named_wrong"] = False
                self.insert_card(team, self.current)
                self.result["taker"] = self.turn
                self.phase = "reveal"
                self.check_winner()
            self.add_log("De host keurde %s toch goed." % {"artist": "de artiest", "title": "de titel", "year": "het jaartal"}[what])
            return

        if t == "buy":
            if self.phase != "placing" or not self.can_act_for_active(pid) or self.settings["mode"] in ("coop", "solo"):
                raise GameError("Dit kan nu niet")
            team = self.teams[self.turn]
            if team["coins"] < BUY_COST:
                raise GameError("Je hebt %d muntjes nodig" % BUY_COST)
            team["coins"] -= BUY_COST
            self.insert_card(team, self.current)
            self.pending_slot = None
            self.result = {"correct": True, "slot": None, "taker": self.turn, "bought": True, "coins_won": 0}
            self.add_log("%s kocht de kaart voor %d muntjes." % (team["name"], BUY_COST))
            self.phase = "reveal"
            self.check_winner()
            return

        if t == "challenge":
            if self.phase != "challenge":
                raise GameError("Bezwaar maken kan nu niet")
            if me_team is None or me_team == self.turn:
                raise GameError("Alleen andere teams kunnen bezwaar maken")
            team = self.teams[me_team]
            if any(c["team"] == me_team for c in self.challenges) or me_team in self.passed:
                raise GameError("Jullie team heeft al gekozen")
            self.store_steal(me_team, a)
            if team["coins"] < 1:
                raise GameError("Jullie hebben geen muntjes meer")
            slot = int(a.get("slot", -1))
            if not 0 <= slot <= len(self.teams[self.turn]["cards"]):
                raise GameError("Ongeldige plek")
            if slot == self.pending_slot or any(c["slot"] == slot for c in self.challenges):
                raise GameError("Die plek is al gekozen, kies een andere")
            team["coins"] -= 1
            self.challenges.append({"team": me_team, "slot": slot})
            self.add_log("BEZWAAR! %s gooit een muntje in." % team["name"])
            if not self.other_teams_waiting():
                self.do_reveal()
            return

        if t == "steal":
            # andere teams vullen hun gok voor artiest/titel in zodra het nummer speelt
            if self.phase not in ("placing", "challenge") or me_team is None or me_team == self.turn:
                raise GameError("Dit kan nu niet")
            self.store_steal(me_team, a)
            return

        if t == "pass":
            if self.phase != "challenge" or me_team is None or me_team == self.turn:
                raise GameError("Dit kan nu niet")
            self.store_steal(me_team, a)
            self.passed.add(me_team)
            if not self.other_teams_waiting():
                self.do_reveal()
            return

        if t == "reveal":
            if self.phase != "challenge" or not self.can_act_for_active(pid):
                raise GameError("Dit kan nu niet")
            self.do_reveal()
            return

        if t == "next":
            if self.phase != "reveal" or not (self.can_act_for_active(pid) or (self.settings["mode"] == "race" and me_team is not None) or is_host):
                raise GameError("Dit kan nu niet")
            self.turn = (self.turn + 1) % len(self.teams)
            self.start_turn()
            return

        raise GameError("Onbekende actie")

    # ---- state voor één speler ----
    def view(self, pid):
        is_host = pid == self.host
        me = self.players.get(pid)
        cur = None
        if self.current:
            cur = {"preview": self.current.get("preview")}
            if self.phase in ("reveal", "ended"):
                cur.update({k: self.current.get(k) for k in ("title", "artist", "year", "cover", "id")})
        return {
            "code": self.code,
            "version": self.version,
            "me": {"pid": pid, "name": me["name"] if me else None, "team": me["team"] if me else None, "host": is_host},
            "hostName": self.players.get(self.host, {}).get("name"),
            "phase": self.phase,
            "players": [{"name": p["name"], "team": p["team"], "online": p["online"] > 0 or time.time() - p.get("seen", 0) < ONLINE_WINDOW, "host": k == self.host}
                        for k, p in self.players.items()],
            "teams": [{"name": t["name"], "color": t["color"], "coins": t["coins"],
                       "cards": [{"title": c["title"], "artist": c["artist"], "year": c["year"], "cover": c.get("cover")}
                                 for c in t["cards"]]} for t in self.teams],
            "settings": self.settings,
            "tracks": [{"title": x["title"], "artist": x["artist"], "year": x.get("year"),
                        "preview": bool(x.get("preview"))} for x in self.tracks] if is_host and self.phase == "lobby" else None,
            "trackCount": len(self.tracks),
            "playedCount": len(self.played) if is_host else None,
            "imports": self.imports,
            "turn": self.turn,
            "activeEmpty": self.active_empty() if self.teams else False,
            "round": self.round,
            "deckLeft": len(self.deck),
            "current": cur,
            "pendingSlot": self.pending_slot,
            "guessDraft": self.guess if self.phase == "placing" and self.can_act_for_active(pid) else None,
            "challenges": self.challenges,
            "passed": sorted(self.passed),
            "waiting": self.other_teams_waiting() if self.phase == "challenge" else [],
            "result": self.result,
            "winner": self.winner,
            "log": self.log,
            "lan": share_url(),
            "buyCost": BUY_COST,
            "build": BUILD,
            "maxCoins": MAX_COINS,
        }


def run_import(room, url, csv_text):
    try:
        if csv_text:
            items = rows_from_csv(csv_text)
            label = "CSV"
        else:
            # één of meer links (gescheiden door enter, spatie of komma)
            links = [u for u in re.split(r"[\s,]+", url or "") if u.strip()]
            if not links:
                raise ValueError("Plak eerst een Spotify-link")
            items, names, seen, full_lists = [], [], set(), 0
            for n, link in enumerate(links, 1):
                kind, sid = parse_spotify_ref(link)
                if not kind:
                    raise ValueError("Link %d lijkt geen Spotify-link (playlist, album of nummer)" % n)
                with room.lock:
                    room.imports.update(message="Link %d van %d lezen…" % (n, len(links)))
                    room.changed()
                if kind == "track":
                    got, name = [{"id": sid}], "nummer"
                else:
                    got, name = ids_from_collection(kind, sid)
                    full_lists += len(got) >= 100
                names.append(name)
                for it in got:
                    if it["id"] not in seen:
                        seen.add(it["id"]); items.append(it)
            label = names[0] if len(names) == 1 else "%d links" % len(names)
        with room.lock:
            known = {x["id"] for x in room.tracks if x.get("id")}
            room.imports.update(total=len(items), message="%d nummers uit %s ophalen…" % (len(items), label))
            room.changed()

        def enrich(item):
            if item.get("id") and item["id"] not in known:
                try:
                    full = fetch_track(item["id"])
                    if item.get("year"):          # jaartal uit CSV heeft voorrang
                        full["year"] = item["year"]
                    full["preview"] = full["preview"] or item.get("preview") or find_alt_preview(full["title"], full["artist"])
                    return full
                except Exception:
                    if item.get("title") and item.get("year"):
                        return dict(item, preview=item.get("preview") or find_alt_preview(item["title"], item.get("artist")), cover=None)
                    if item.get("title"):
                        alt = itunes_track(item["title"], item.get("artist")) or {}
                        return {"id": item["id"], "title": item["title"], "artist": item.get("artist") or "?",
                                "year": alt.get("year"), "cover": alt.get("cover"),
                                "preview": item.get("preview") or alt.get("preview") or find_alt_preview(item["title"], item.get("artist"))}
                    return None
            if not item.get("id"):
                return {"id": None, "title": item["title"], "artist": item.get("artist") or "?",
                        "year": item["year"], "preview": find_alt_preview(item["title"], item.get("artist")), "cover": None}
            return None  # al aanwezig

        added = 0
        with ThreadPoolExecutor(max_workers=IMPORT_WORKERS) as pool:
            for fut in as_completed([pool.submit(enrich, it) for it in items]):
                try:
                    res = fut.result()
                except Exception:
                    res = None
                with room.lock:
                    room.imports["done"] += 1
                    if res and (not res.get("id") or res["id"] not in known):
                        room.tracks.append(res)
                        if res.get("id"):
                            known.add(res["id"])
                        added += 1
                    if room.imports["done"] % 5 == 0 or room.imports["done"] == len(items):
                        room.changed()
        with room.lock:
            note = "" if csv_text or not full_lists else " Let op: Spotify geeft max. 100 nummers per link. Is je playlist groter? Splits hem in delen van 100 of gebruik CSV."
            room.imports.update(busy=False, message="%d nummers toegevoegd (totaal %d).%s" % (added, len(room.tracks), note))
            room.changed()
    except Exception as e:  # noqa
        with room.lock:
            room.imports.update(busy=False, message="", error="Importeren mislukt: %s" % e)
            room.changed()


_standard = None


def load_standard_tracks():
    global _standard
    if _standard is None:
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "standard.json"), encoding="utf-8") as f:
                _standard = [t for t in json.load(f).get("tracks", []) if t.get("id") and t.get("title") and t.get("year")]
        except Exception:
            _standard = []
    return [dict(t) for t in _standard]


def run_fill_standard(room, tracks):
    """Haalt fragment + hoes op voor de standaard playlist. Het jaartal uit de lijst blijft staan."""
    def fill(tr):
        # eerst Deezer/iTunes (snel, geen blokkade); alleen als die niets hebben Spotify proberen
        prev = find_alt_preview(tr["title"], tr["artist"])
        if prev and not prev.startswith("yt:"):
            return prev, None
        try:
            full = fetch_track(tr["id"])
            return full.get("preview") or prev, full.get("cover")
        except Exception:
            return prev, None
    found = 0
    with ThreadPoolExecutor(max_workers=IMPORT_WORKERS) as pool:
        futs = {pool.submit(fill, tr): tr for tr in tracks}
        for fut in as_completed(futs):
            tr = futs[fut]
            try:
                prev, cover = fut.result()
            except Exception:
                prev, cover = None, None
            with room.lock:
                tr["preview"], tr["cover"] = prev, cover
                found += bool(prev)
                room.imports["done"] += 1
                if room.imports["done"] % 5 == 0 or room.imports["done"] == len(tracks):
                    room.changed()
    with room.lock:
        room.imports.update(busy=False, message="Standaard playlist geladen: %d nummers, %d met fragment (totaal %d)." % (len(tracks), found, len(room.tracks)))
        room.changed()


def run_fill_previews(room, missing):
    found = 0
    with ThreadPoolExecutor(max_workers=IMPORT_WORKERS) as pool:
        futs = {pool.submit(find_alt_preview, tr.get("title"), tr.get("artist")): tr for tr in missing}
        for fut in as_completed(futs):
            tr = futs[fut]
            try:
                url = fut.result()
            except Exception:
                url = None
            with room.lock:
                if url:
                    tr["preview"] = url
                    found += 1
                room.imports["done"] += 1
                room.changed()
    with room.lock:
        room.imports.update(busy=False, message="%d van de %d nummers hebben nu een fragment." % (found, len(missing)))
        room.changed()


def new_code():
    letters = "ABCDEFGHJKLMNPQRSTUVWXYZ"
    while True:
        code = "".join(random.choice(letters) for _ in range(4))
        if code not in rooms:
            return code


def cleanup_loop():
    last_clean = time.time()
    while True:
        time.sleep(15)
        now = time.time()
        for r in list(rooms.values()):
            with r.lock:
                online = tuple(sorted(k for k, p in r.players.items() if now - p.get("seen", 0) < ONLINE_WINDOW or p["online"]))
                if online != getattr(r, "_online", None):
                    r._online = online
                    r.version += 1
                    r.cond.notify_all()
        if now - last_clean < 600:
            continue
        last_clean = now
        with rooms_lock:
            for code in [c for c, r in rooms.items() if now - r.touched > ROOM_TTL]:
                del rooms[code]


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

MIME = {".html": "text/html; charset=utf-8", ".js": "application/javascript", ".css": "text/css",
        ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon",
        ".webmanifest": "application/manifest+json"}


class Handler(BaseHTTPRequestHandler):
    server_version = "Lotster/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def send_json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 5 * 1024 * 1024:
            raise GameError("Bestand is te groot")
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        # wie het oude adres (…onrender.com) opent, gaat door naar goonster.nl
        host = (self.headers.get("Host") or "").split(":")[0].lower()
        if CANONICAL and host.endswith(".onrender.com") and not path.startswith("/api/"):
            self.send_response(301)
            self.send_header("Location", CANONICAL + self.path)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/api/events":
            return self.events()
        if path == "/api/state":
            return self.long_poll()
        m = re.match(r"^/api/deezer/(\d+)$", path)
        if m:
            try:
                url = deezer_preview_url(int(m.group(1)))
            except Exception:
                url = None
            if not url:
                return self.send_json({"error": "Geen fragment"}, 404)
            self.send_response(302)
            self.send_header("Location", url)
            self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        if path == "/" or not path.startswith("/api"):
            fname = "index.html" if path in ("/", "") or "." not in path else path.lstrip("/")
            full = os.path.normpath(os.path.join(STATIC, fname))
            if not full.startswith(STATIC) or not os.path.isfile(full):
                full = os.path.join(STATIC, "index.html")
            with open(full, "rb") as f:
                data = f.read()
            if full.endswith("index.html"):
                data = data.replace(b"__LOTSTER_BUILD__", BUILD.encode())
            self.send_response(200)
            self.send_header("Content-Type", MIME.get(os.path.splitext(full)[1], "application/octet-stream"))
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_json({"error": "Niet gevonden"}, 404)

    def do_POST(self):
        try:
            data = self.read_json()
            path = self.path.split("?", 1)[0]
            if path == "/api/create":
                check_password(data)
                name = (data.get("name") or "").strip()[:20] or "Host"
                pid = uuid.uuid4().hex
                with rooms_lock:
                    code = new_code()
                    rooms[code] = Room(code, pid, name)
                return self.send_json({"code": code, "pid": pid})
            if path == "/api/join":
                code = (data.get("code") or "").strip().upper()
                name = (data.get("name") or "").strip()[:20]
                room = rooms.get(code)
                if not room:
                    raise GameError("Room %s bestaat niet" % code)
                with room.lock:
                    pid = data.get("pid")
                    if pid in room.players:
                        if name:
                            room.players[pid]["name"] = name
                    else:
                        check_password(data)
                        if not name:
                            raise GameError("Vul je naam in")
                        pid = uuid.uuid4().hex
                        room.players[pid] = {"name": name, "team": room.emptiest_team(), "online": 0}
                    room.changed()
                return self.send_json({"code": code, "pid": pid})
            if path == "/api/tracks":
                # de host haalt de volledige stapel op om hem op zijn eigen toestel te bewaren
                room = rooms.get((data.get("code") or "").upper())
                if not room or data.get("pid") != room.host:
                    raise GameError("Alleen de host kan de playlist bewaren")
                with room.lock:
                    keep = ("id", "title", "artist", "year", "preview", "cover")
                    return self.send_json({"tracks": [{k: x.get(k) for k in keep} for x in room.tracks]})
            if path == "/api/action":
                room = rooms.get((data.get("code") or "").upper())
                if not room:
                    raise GameError("Room bestaat niet meer")
                with room.lock:
                    room.action(data.get("pid"), data)
                    room.changed()
                return self.send_json({"ok": True})
            self.send_json({"error": "Niet gevonden"}, 404)
        except GameError as e:
            self.send_json({"error": str(e)}, 400)
        except Exception as e:  # noqa
            self.send_json({"error": "Serverfout: %s" % e}, 500)

    def long_poll(self):
        """Wacht (max 20 s) tot de room verandert en stuur dan de nieuwe stand. Werkt door elke proxy/tunnel."""
        from urllib.parse import parse_qs, urlparse
        q = parse_qs(urlparse(self.path).query)
        code = (q.get("code") or [""])[0].upper()
        pid = (q.get("pid") or [""])[0]
        try:
            seen = int((q.get("v") or ["-1"])[0])
        except ValueError:
            seen = -1
        room = rooms.get(code)
        if not room or pid not in room.players:
            return self.send_json({"error": "gone"}, 404)
        deadline = time.time() + 20
        with room.lock:
            p = room.players[pid]
            was_offline = time.time() - p.get("seen", 0) > ONLINE_WINDOW
            p["seen"] = time.time()
            if was_offline:
                room.changed()
            while room.version == seen and pid in room.players and rooms.get(code) is room:
                left = deadline - time.time()
                if left <= 0:
                    break
                room.cond.wait(timeout=left)
            if pid not in room.players or rooms.get(code) is not room:
                payload = None
            else:
                room.players[pid]["seen"] = time.time()
                payload = room.view(pid)
        if payload is None:
            return self.send_json({"error": "gone"}, 404)
        self.send_json(payload)

    def events(self):
        from urllib.parse import parse_qs, urlparse
        q = parse_qs(urlparse(self.path).query)
        code = (q.get("code") or [""])[0].upper()
        pid = (q.get("pid") or [""])[0]
        room = rooms.get(code)
        if not room or pid not in room.players:
            return self.send_json({"error": "gone"}, 404)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        self.close_connection = True

        def chunk(data):
            self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
            self.wfile.flush()

        chunk(b": " + b" " * 2048 + b"\n\n")  # duwt proxybuffers direct leeg
        with room.lock:
            room.players[pid]["online"] += 1
            room.changed()
        seen = -1
        try:
            while True:
                with room.lock:
                    if room.version == seen:
                        room.cond.wait(timeout=10)
                    if pid not in room.players or rooms.get(code) is not room:
                        chunk(b"event: gone\ndata: {}\n\n")
                        return
                    if room.version != seen:
                        seen = room.version
                        payload = json.dumps(room.view(pid))
                    else:
                        payload = None
                if payload is not None:
                    chunk(("data: %s\n\n" % payload).encode())
                else:
                    chunk(b": ping\n\n")
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with room.lock:
                if pid in room.players:
                    room.players[pid]["online"] = max(0, room.players[pid]["online"] - 1)
                    room.changed()


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


# Het vaste adres van Lotster online. Op Render is dat goonster.nl (aan te passen met PUBLIC_URL).
CANONICAL = (os.environ.get("PUBLIC_URL") or ("https://goonster.nl" if os.environ.get("RENDER") else "")).rstrip("/")
LAN_URL = CANONICAL or os.environ.get("RENDER_EXTERNAL_URL") or "http://%s:%d" % (lan_ip(), PORT)

if __name__ == "__main__":
    threading.Thread(target=cleanup_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    print("Lotster draait!")
    print("  Op deze computer:      http://localhost:%d" % PORT)
    print("  Vrienden (zelfde wifi): http://%s:%d" % (lan_ip(), PORT))
    print("Stoppen: Ctrl+C")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
