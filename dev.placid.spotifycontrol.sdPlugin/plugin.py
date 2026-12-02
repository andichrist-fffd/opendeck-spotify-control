#!/usr/bin/env python3
"""Spotify-Steuerung für OpenDeck. Nur Python-Standardbibliothek.

- Play/Pause, Next, Previous, aktueller Titel, Cover: lokal über MPRIS (gdbus)
- Playlist-Funktion und Lautstärke: Spotify Web API (OAuth mit PKCE, nur Client-ID nötig)
"""
import base64, hashlib, json, os, re, secrets, socket, struct, subprocess, sys
import threading, time, zlib
import urllib.error, urllib.parse, urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

PREFIX = "dev.placid.spotifycontrol."
PLAYER = "spotify"

API = "https://api.spotify.com/v1"
ACCOUNTS = "https://accounts.spotify.com"
REDIRECT_PORT = 8898
REDIRECT_URI = f"http://127.0.0.1:{REDIRECT_PORT}/callback"
SCOPES = ("playlist-read-private playlist-read-collaborative "
          "playlist-modify-public playlist-modify-private "
          "user-read-playback-state user-modify-playback-state")

DATA_DIR = os.path.join(
    os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"),
    "opendeck-spotifycontrol")
CONFIG_FILE = os.path.join(DATA_DIR, "config.json")


def log(msg):
    print(msg, file=sys.stderr, flush=True)


# ---------- Spotify / MPRIS (über gdbus, im Flatpak-Runtime enthalten) ----------
DEST = "org.mpris.MediaPlayer2." + PLAYER
OBJ = "/org/mpris/MediaPlayer2"
STR = r"""(?:'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)")"""


def gdbus(method, *args):
    try:
        r = subprocess.run(["gdbus", "call", "--session", "--dest", DEST,
                            "--object-path", OBJ, "--method", method, *args],
                           capture_output=True, text=True, timeout=3)
        return r.stdout.strip() if r.returncode == 0 else None
    except Exception:
        return None


def player_cmd(name):  # PlayPause | Next | Previous
    gdbus("org.mpris.MediaPlayer2.Player." + name)


def get_prop(name):
    return gdbus("org.freedesktop.DBus.Properties.Get",
                 "org.mpris.MediaPlayer2.Player", name)


def _first(m):
    s = (m.group(1) or m.group(2) or "") if m else ""
    return re.sub(r"\\(.)", r"\1", s)


def read_player():
    """Status + Metadaten des laufenden Titels, None wenn Spotify nicht erreichbar."""
    out = get_prop("PlaybackStatus")  # (<'Playing'>,)
    if not out:
        return None
    m = re.search(STR, out)
    status = _first(m)
    meta = get_prop("Metadata") or ""
    uri = ""
    m = re.search(r"/com/spotify/(track|episode)/([A-Za-z0-9]+)", meta)
    if m:
        uri = f"spotify:{m.group(1)}:{m.group(2)}"
    return {
        "status": status,
        "title": _first(re.search(r"'xesam:title': <" + STR + ">", meta)),
        "artist": _first(re.search(r"'xesam:artist': <\[" + STR, meta)),
        "art": _first(re.search(r"'mpris:artUrl': <" + STR + ">", meta)),
        "uri": uri,
    }


# ---------- Konfiguration & Tokens ----------
cfg_lock = threading.RLock()


def load_cfg():
    try:
        with open(CONFIG_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_cfg(cfg):
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = CONFIG_FILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(cfg, f)
    os.replace(tmp, CONFIG_FILE)


class NotConnected(Exception):
    pass


class ApiError(Exception):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {body}")
        self.status = status


def http(method, url, json_body=None, form=None, token=None, timeout=10):
    headers, data = {}, None
    if json_body is not None:
        data = json.dumps(json_body).encode()
        headers["Content-Type"] = "application/json"
    elif form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif method in ("POST", "PUT"):
        data = b""
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            if raw and r.headers.get_content_type() == "application/json":
                return r.status, json.loads(raw)
            return r.status, raw
    except urllib.error.HTTPError as e:
        raise ApiError(e.code, e.read().decode(errors="replace")[:300])


def get_token():
    with cfg_lock:
        cfg = load_cfg()
        if not cfg.get("refresh_token") or not cfg.get("client_id"):
            raise NotConnected()
        if cfg.get("access_token") and time.time() < cfg.get("expires_at", 0) - 30:
            return cfg["access_token"]
        try:
            _, tok = http("POST", ACCOUNTS + "/api/token", form={
                "grant_type": "refresh_token",
                "refresh_token": cfg["refresh_token"],
                "client_id": cfg["client_id"]})
        except ApiError as e:
            if e.status in (400, 401):  # Refresh-Token ungültig -> neu anmelden
                for k in ("access_token", "refresh_token", "expires_at", "user"):
                    cfg.pop(k, None)
                save_cfg(cfg)
                raise NotConnected()
            raise
        cfg["access_token"] = tok["access_token"]
        cfg["expires_at"] = time.time() + tok.get("expires_in", 3600)
        if tok.get("refresh_token"):
            cfg["refresh_token"] = tok["refresh_token"]
        save_cfg(cfg)
        return cfg["access_token"]


def api(method, path, **kw):
    return http(method, API + path, token=get_token(), **kw)


# ---------- Login (OAuth Authorization Code + PKCE, Loopback-Redirect) ----------
class CallbackHandler(BaseHTTPRequestHandler):
    result = None

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/callback":
            self.send_response(404)
            self.end_headers()
            return
        CallbackHandler.result = {k: v[0] for k, v in
                                  urllib.parse.parse_qs(parsed.query).items()}
        body = ("<html><body style='font-family:sans-serif'>"
                "<h3>Verbunden – du kannst dieses Fenster schließen.</h3>"
                "</body></html>").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


login_pending = threading.Event()
pi_contexts = {}  # context -> action UUID (offene Property Inspectors)


def b64url(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def state_payload(message=None, url=None):
    cfg = load_cfg()
    return {"type": "state", "connected": bool(cfg.get("refresh_token")),
            "user": cfg.get("user", ""), "clientId": cfg.get("client_id", ""),
            "redirectUri": REDIRECT_URI, "message": message, "url": url}


def send_pi(ws, ctx, action, payload):
    ws.send({"event": "sendToPropertyInspector", "action": action,
             "context": ctx, "payload": payload})


def push_state(ws, message=None, url=None):
    for ctx, action in list(pi_contexts.items()):
        try:
            send_pi(ws, ctx, action, state_payload(message, url))
        except Exception:
            pi_contexts.pop(ctx, None)


def start_login(ws, client_id):
    if not client_id:
        push_state(ws, message="Bitte zuerst die Client-ID eintragen.")
        return
    if login_pending.is_set():
        push_state(ws, message="Anmeldung läuft bereits …")
        return
    verifier = b64url(os.urandom(64))
    challenge = b64url(hashlib.sha256(verifier.encode()).digest())
    state = secrets.token_urlsafe(16)
    try:
        server = HTTPServer(("127.0.0.1", REDIRECT_PORT), CallbackHandler)
    except OSError as e:
        push_state(ws, message=f"Port {REDIRECT_PORT} nicht verfügbar: {e}")
        return
    with cfg_lock:
        cfg = load_cfg()
        cfg["client_id"] = client_id
        save_cfg(cfg)
    url = ACCOUNTS + "/authorize?" + urllib.parse.urlencode({
        "response_type": "code", "client_id": client_id, "scope": SCOPES,
        "redirect_uri": REDIRECT_URI, "state": state,
        "code_challenge_method": "S256", "code_challenge": challenge})
    login_pending.set()
    threading.Thread(target=login_worker,
                     args=(ws, server, client_id, verifier, state),
                     daemon=True).start()
    ws.send({"event": "openUrl", "payload": {"url": url}})
    push_state(ws, message="Warte auf Anmeldung im Browser …", url=url)


def login_worker(ws, server, client_id, verifier, state):
    err = None
    try:
        CallbackHandler.result = None
        server.timeout = 5
        deadline = time.time() + 180
        while time.time() < deadline and CallbackHandler.result is None:
            server.handle_request()
        res = CallbackHandler.result
        if not res:
            err = "Zeitüberschreitung beim Login."
        elif res.get("state") != state or "code" not in res:
            err = "Login abgebrochen: " + res.get("error", "ungültige Antwort")
        else:
            _, tok = http("POST", ACCOUNTS + "/api/token", form={
                "grant_type": "authorization_code", "code": res["code"],
                "redirect_uri": REDIRECT_URI, "client_id": client_id,
                "code_verifier": verifier})
            with cfg_lock:
                cfg = load_cfg()
                cfg.update(access_token=tok["access_token"],
                           refresh_token=tok["refresh_token"],
                           expires_at=time.time() + tok.get("expires_in", 3600))
                save_cfg(cfg)
            try:
                _, me = api("GET", "/me")
                with cfg_lock:
                    cfg = load_cfg()
                    cfg["user"] = me.get("display_name") or me.get("id", "")
                    save_cfg(cfg)
            except Exception as e:
                log(f"/me fehlgeschlagen: {e}")
    except Exception as e:
        err = f"Login fehlgeschlagen: {e}"
    finally:
        try:
            server.server_close()
        except Exception:
            pass
        login_pending.clear()
    if err:
        log(err)
    push_state(ws, message=err)


def logout(ws):
    with cfg_lock:
        cfg = load_cfg()
        for k in ("access_token", "refresh_token", "expires_at", "user"):
            cfg.pop(k, None)
        save_cfg(cfg)
    push_state(ws, message="Getrennt.")


# ---------- Web-API-Funktionen ----------
def pick_image(images):
    """Wählt aus der Bilderliste einer Playlist das kleinste Bild mit >= 144 px Breite."""
    imgs = [i for i in (images or []) if i and i.get("url")]
    if not imgs:
        return ""
    sized = [i for i in imgs if i.get("width")]
    if sized:
        big = [i for i in sized if i["width"] >= 144]
        pick = min(big, key=lambda i: i["width"]) if big else max(sized, key=lambda i: i["width"])
        return pick["url"]
    return imgs[0]["url"]


def list_playlists():
    _, me = api("GET", "/me")
    uid = me["id"]
    out, path = [], "/me/playlists?limit=50"
    for _ in range(10):
        _, d = api("GET", path)
        for p in d.get("items", []):
            if p and (p["owner"]["id"] == uid or p.get("collaborative")):
                out.append({"id": p["id"], "name": p["name"],
                            "image": pick_image(p.get("images"))})
        nxt = d.get("next")
        if not nxt:
            break
        path = nxt[len(API):]
    return out


def add_to_playlist(ws, ctx):
    pid = settings.get(ctx, {}).get("playlistId")
    if not pid:
        raise RuntimeError("Keine Playlist gewählt")
    info = read_player()
    if not info or not info["uri"]:
        raise RuntimeError("Kein Titel erkannt")
    api("POST", f"/playlists/{pid}/items", json_body={"uris": [info["uri"]]})
    log(f"Hinzugefügt: {info['title']} -> {pid}")
    t = threading.Timer(5, lambda: bg(refresh_playlist_image, ws, ctx))
    t.daemon = True
    t.start()


vol_cache = {"v": None, "t": 0.0}


def change_volume(delta):
    now = time.time()
    if vol_cache["v"] is None or now - vol_cache["t"] > 5:
        _, st = api("GET", "/me/player")
        if not isinstance(st, dict) or "device" not in st:
            raise RuntimeError("Kein aktives Spotify-Gerät")
        cur = st["device"].get("volume_percent")
        if cur is None:
            raise RuntimeError("Gerät unterstützt keine Lautstärkeregelung")
    else:
        cur = vol_cache["v"]
    new = max(0, min(100, cur + delta))
    api("PUT", f"/me/player/volume?volume_percent={new}")
    vol_cache.update(v=new, t=now)


# ---------- Cover ----------
art_cache = {}  # url -> data-URI oder None


def fetch_art(url):
    if url in art_cache:
        return art_cache[url]
    data = None
    if url.startswith(("http://", "https://")):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "opendeck-spotifycontrol"})
            with urllib.request.urlopen(req, timeout=8) as r:
                ctype = r.headers.get_content_type() or "image/jpeg"
                raw = r.read(2_000_000)
            data = f"data:{ctype};base64,{base64.b64encode(raw).decode()}"
        except Exception as e:
            log(f"Cover laden fehlgeschlagen: {e}")
    if data:
        if len(art_cache) > 20:
            art_cache.clear()
        art_cache[url] = data
    return data


# ---------- Minimal-WebSocket-Client (ohne externe Pakete) ----------
class WS:
    def __init__(self, port):
        self.sock = socket.create_connection(("127.0.0.1", port))
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((
            f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += self.sock.recv(1024)
        self.rest = buf.split(b"\r\n\r\n", 1)[1]
        self.lock = threading.Lock()

    def _read(self, n):
        while len(self.rest) < n:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("Verbindung geschlossen")
            self.rest += chunk
        data, self.rest = self.rest[:n], self.rest[n:]
        return data

    def send(self, obj, opcode=0x1):
        payload = json.dumps(obj).encode() if not isinstance(obj, bytes) else obj
        header = bytes([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header += bytes([0x80 | n])
        elif n < 65536:
            header += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            header += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        with self.lock:
            self.sock.sendall(header + mask + masked)

    def recv(self):
        message = b""
        while True:
            b1, b2 = self._read(2)
            fin, opcode = b1 & 0x80, b1 & 0x0F
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            data = self._read(n)
            if opcode == 0x8:
                raise ConnectionError("Server hat geschlossen")
            if opcode == 0x9:
                self.send(data, opcode=0xA)
                continue
            if opcode in (0x0, 0x1, 0x2):
                message += data
                if fin:
                    return message.decode()


# ---------- Plugin-Logik ----------
GREEN = "#1DB954"
contexts = {}   # context -> Action-UUID (sichtbare Tasten)
settings = {}   # context -> Einstellungen der Taste
shown = {}      # context -> zuletzt dargestellter Zustand (vermeidet unnötige Updates)
pl_images = {}  # playlistId -> aktuelle Cover-URL
refresh_lock = threading.Lock()


def _blank_png():
    raw = b"".join(b"\x00" + b"\x00\x00\x00" * 144 for _ in range(144))

    def chunk(t, d):
        c = struct.pack(">I", len(d)) + t + d
        return c + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", 144, 144, 8, 2, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
    return "data:image/png;base64," + base64.b64encode(png).decode()


BLANK = _blank_png()  # schwarzes Bild, verdeckt das Standardsymbol hinter Textanzeigen

# Symbole im 100x100-Raster für die optionale SVG-Überlagerung auf Covern
GLYPH_PLAY = '<path d="M32 16 L32 84 L88 50 Z"/>'
GLYPH_PAUSE = ('<rect x="22" y="16" width="20" height="68" rx="6"/>'
               '<rect x="58" y="16" width="20" height="68" rx="6"/>')
GLYPH_PLUS = ('<circle cx="76" cy="76" r="21" fill="#000" fill-opacity="0.65" stroke="none"/>'
              '<rect x="65" y="72" width="22" height="8" rx="3" stroke="none"/>'
              '<rect x="72" y="65" width="8" height="22" rx="3" stroke="none"/>')


def cover_svg_uri(img, glyph, dim):
    shade = f'<rect width="144" height="144" fill="#000" fill-opacity="{dim}"/>' if dim else ""
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
           'width="144" height="144" viewBox="0 0 144 144">'
           f'<image x="0" y="0" width="144" height="144" preserveAspectRatio="xMidYMid slice" xlink:href="{img}"/>'
           f'{shade}<g transform="scale(1.44)" fill="{GREEN}" stroke="{GREEN}" '
           f'stroke-width="4" stroke-linejoin="round">{glyph}</g></svg>')
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()


def bg(fn, *args):
    def work():
        try:
            fn(*args)
        except Exception as e:
            log(f"{getattr(fn, '__name__', 'task')} fehlgeschlagen: {e}")
    threading.Thread(target=work, daemon=True).start()


def set_title(ws, ctx, title):
    ws.send({"event": "setTitle", "context": ctx,
             "payload": {"title": title, "target": 0}})


def set_image(ws, ctx, image):
    payload = {"target": 0}
    if image:
        payload["image"] = image
    ws.send({"event": "setImage", "context": ctx, "payload": payload})


def set_state(ws, ctx, state):
    ws.send({"event": "setState", "context": ctx, "payload": {"state": state}})


def flash(ws, ctx, ok):
    ws.send({"event": "showOk" if ok else "showAlert", "context": ctx})


def refresh_playlist_image(ws, ctx):
    """Holt das aktuelle Cover der gewählten Playlist (Spotify erzeugt es aus den Titeln)."""
    pid = settings.get(ctx, {}).get("playlistId")
    if pid:
        try:
            _, d = api("GET", f"/playlists/{pid}?fields=images")
            url = pick_image(d.get("images")) if isinstance(d, dict) else ""
            if url:
                pl_images[pid] = url
        except NotConnected:
            pass
        except Exception as e:
            log(f"Playlist-Cover laden fehlgeschlagen: {e}")
    show_playlist_key(ws, ctx)


def show_playlist_key(ws, ctx):
    s = settings.get(ctx, {})
    pid = s.get("playlistId")
    url = (pl_images.get(pid) or s.get("playlistImage")) if pid else ""
    img = fetch_art(url) if url else None
    if not img:  # keine Playlist gewählt / kein Bild: Standard-Symbol
        set_image(ws, ctx, None)
        set_title(ws, ctx, "")
    elif s.get("overlay"):
        set_image(ws, ctx, cover_svg_uri(img, GLYPH_PLUS, 0))
        set_title(ws, ctx, "")
    else:
        set_image(ws, ctx, img)
        set_title(ws, ctx, "+")


def set_label(ws, ctx):
    action = contexts.get(ctx, "")
    if action in (PREFIX + "next", PREFIX + "previous",
                  PREFIX + "volumeup", PREFIX + "volumedown"):
        set_title(ws, ctx, "")  # das große Symbol im Icon reicht
    elif action == PREFIX + "addtoplaylist":
        show_playlist_key(ws, ctx)  # sofort mit bekanntem Bild
        bg(refresh_playlist_image, ws, ctx)


def refresh_playpause(ws, ctx, info):
    st = info["status"] if info else None
    playing = st == "Playing"
    art = info["art"] if info and st in ("Playing", "Paused") and info["art"] else None
    overlay = bool(settings.get(ctx, {}).get("overlay"))
    key = (playing, art, overlay)
    if shown.get(ctx) == key:
        return
    shown[ctx] = key
    set_state(ws, ctx, 1 if playing else 0)  # State 1 = Pause-Symbol, State 0 = Play-Symbol
    img = fetch_art(art) if art else None
    if not img:
        set_image(ws, ctx, None)
        set_title(ws, ctx, "")
    elif overlay:
        set_image(ws, ctx, cover_svg_uri(img, GLYPH_PAUSE if playing else GLYPH_PLAY, 0.5))
        set_title(ws, ctx, "")
    else:
        set_image(ws, ctx, img)
        set_title(ws, ctx, "⏸" if playing else "▶")


def refresh_nowplaying(ws, ctx, info):
    text = ""
    if info and info["title"]:
        text = info["title"] + (("\n" + info["artist"]) if info["artist"] else "")
    text = text[:40]
    if shown.get(ctx) == text:
        return
    shown[ctx] = text
    set_image(ws, ctx, BLANK if text else None)
    set_title(ws, ctx, text)


def refresh(ws):
    with refresh_lock:
        info = read_player()
        for ctx, action in list(contexts.items()):
            if action == PREFIX + "playpause":
                refresh_playpause(ws, ctx, info)
            elif action == PREFIX + "nowplaying":
                refresh_nowplaying(ws, ctx, info)


def poller(ws):
    while True:
        try:
            refresh(ws)
        except Exception as e:
            log(f"Poller-Fehler: {e}")
        time.sleep(2)


def run_async(ws, ctx, fn, *args, flash_ok=False):
    def work():
        try:
            fn(*args)
            if flash_ok:
                flash(ws, ctx, True)
        except NotConnected:
            log("Nicht mit Spotify verbunden (Tasteneinstellungen öffnen)")
            flash(ws, ctx, False)
        except Exception as e:
            log(f"Aktion fehlgeschlagen: {e}")
            flash(ws, ctx, False)
    threading.Thread(target=work, daemon=True).start()


def handle_pi(ws, msg):
    ctx, action = msg.get("context"), msg.get("action", "")
    p = msg.get("payload") or {}
    pi_contexts[ctx] = action
    cmd = p.get("cmd")
    if cmd == "getState":
        send_pi(ws, ctx, action, state_payload())
    elif cmd == "settings":
        settings[ctx] = p.get("settings") or {}
        if ctx in contexts:
            shown.pop(ctx, None)
            set_label(ws, ctx)
            bg(refresh, ws)
    elif cmd == "login":
        start_login(ws, (p.get("clientId") or "").strip())
    elif cmd == "logout":
        logout(ws)
    elif cmd == "playlists":
        def work():
            try:
                send_pi(ws, ctx, action, {"type": "playlists", "items": list_playlists()})
            except NotConnected:
                send_pi(ws, ctx, action, {"type": "error", "message": "Nicht verbunden."})
            except Exception as e:
                log(f"Playlists laden fehlgeschlagen: {e}")
                send_pi(ws, ctx, action, {"type": "error", "message": str(e)})
        threading.Thread(target=work, daemon=True).start()


def handle_event(ws, msg):
    event, action, ctx = msg.get("event"), msg.get("action", ""), msg.get("context")
    if event == "willAppear":
        contexts[ctx] = action
        settings[ctx] = (msg.get("payload") or {}).get("settings") or {}
        shown.pop(ctx, None)
        set_label(ws, ctx)
        bg(refresh, ws)
    elif event == "willDisappear":
        contexts.pop(ctx, None)
        settings.pop(ctx, None)
        shown.pop(ctx, None)
    elif event == "didReceiveSettings":
        settings[ctx] = (msg.get("payload") or {}).get("settings") or {}
        shown.pop(ctx, None)
        set_label(ws, ctx)
        bg(refresh, ws)
    elif event == "propertyInspectorDidAppear":
        pi_contexts[ctx] = action
        send_pi(ws, ctx, action, state_payload())
    elif event == "propertyInspectorDidDisappear":
        pi_contexts.pop(ctx, None)
    elif event == "sendToPlugin":
        handle_pi(ws, msg)
    elif event == "keyDown":
        if action in (PREFIX + "playpause", PREFIX + "nowplaying"):
            player_cmd("PlayPause")
        elif action == PREFIX + "next":
            player_cmd("Next")
        elif action == PREFIX + "previous":
            player_cmd("Previous")
        elif action == PREFIX + "addtoplaylist":
            run_async(ws, ctx, add_to_playlist, ws, ctx, flash_ok=True)
            return
        elif action in (PREFIX + "volumeup", PREFIX + "volumedown"):
            try:
                step = max(1, min(50, int(settings.get(ctx, {}).get("step", 5))))
            except (TypeError, ValueError):
                step = 5
            run_async(ws, ctx, change_volume,
                      step if action == PREFIX + "volumeup" else -step)
            return
        time.sleep(0.2)
        refresh(ws)


def main():
    args = dict(zip(sys.argv[1::2], sys.argv[2::2]))
    ws = WS(int(args["-port"]))
    ws.send({"event": args["-registerEvent"], "uuid": args["-pluginUUID"]})
    threading.Thread(target=poller, args=(ws,), daemon=True).start()
    while True:
        handle_event(ws, json.loads(ws.recv()))


if __name__ == "__main__":
    main()
