#!/usr/bin/env python3
"""
Fourth Discipline (formerly Energy Balance) — local backend.

Handles the Strava OAuth flow and calorie lookups server-side, because:
  1. Strava's token exchange endpoint has no CORS support, specifically so that
     apps can't do it from browser JS and leak their client_secret.
  2. Strava only puts `calories` on the per-activity DETAIL endpoint, not the
     summary list, so we have to make one authenticated call per activity.

Fetched activity data is cached to disk (strava_cache.json), keyed by date,
so a given historical date is only ever pulled from Strava once — including
across server restarts. Only "today" is always re-checked live, since new
activities can still land on it. Force a re-check of already-cached dates
with ?refresh=true, or wipe the whole cache via GET /api/strava/cache/clear.

Profile, nutrition log, weight log, and the intervals.icu cache are also
stored server-side now (app_store.json), not in the browser — so every
device pointed at this server (desktop, phone, tablet, on the same network)
sees and edits the same data, instead of each browser having its own copy.

A login is always required (HTTP Basic Auth) since this server is reachable
from your whole network, not just localhost. If config.json doesn't have
access_username/access_password set, one is generated automatically on first
run and saved there — check the terminal output after starting the server.

Optional real HTTPS via Tailscale: if you're on a tailnet, this server can get
a genuine, browser-trusted certificate (via Tailscale's built-in Let's Encrypt
integration) and serve HTTPS on a second port alongside the existing plain-HTTP
one — no self-signed-cert warnings, no browser settings to toggle. This is what
lets phones with "Always use secure connections" enabled (increasingly Chrome's
default) connect cleanly instead of erroring on a plain-HTTP server. See the
"HTTPS via Tailscale" section below.

This uses only the Python standard library — nothing to pip install.

IronMan mode (optional, profile.ironmanMode — toggled in Setup -> Goal):
  ironman_calibrate.py fits the athlete's own session costs (kcal/h by
  discipline and zone, from Strava calories with activity-kcal-overrides
  applied) and an effective NEAT multiplier + activity-kcal scale (Kalman
  filter over the weigh-ins, regularized toward the current profile). The
  result lives in the `ironman-calibration` store key.
    POST /api/ironman/calibrate   re-fit now and save (via update_store)
    GET  /api/ironman/projection  weekly calibrated kcal/carb demand for every
                                  week of the plan files in
                                  configs/schedule_sources/ (read-only;
                                  ?from=&to= week-start bounds)
  CLI: python3 src/python/ironman_calibrate.py --store secrets/app_store.json
       [--plan configs/schedule_sources/<plan>.json] [--out out.json]
  Tests: python3 -m unittest discover -s src/python -p 'test_*.py'

Expenditure audit (Setup -> Model tuning -> "Estimate from my data"):
  expenditure_audit.py measures non-exercise expenditure (BMR + NEAT + EPOC +
  TEF) as logged intake minus the smoothed weight change minus device workout
  kcal, and suggests the neatFactor / neatOffset that matches it.
    GET  /api/expenditure/audit?days=56   (read-only)
  CLI: python3 src/python/expenditure_audit.py --store secrets/app_store.json [--days 56] [--json]

Setup:
  1. Register an app at https://www.strava.com/settings/api
     - Authorization Callback Domain: localhost
  2. Copy configs/config.example.json to configs/config.json and fill in your
     client_id / client_secret. Leave access_username/access_password blank to
     have credentials generated for you, or set your own.
  3. Run (from the project root):  python3 src/python/server.py
     It prints your login credentials (first run only) and two URLs: one for
     this machine, one for other devices on your network.
  4. On THIS machine, open the localhost URL and click "Connect to Strava" —
     Strava's OAuth callback only works from localhost (it's tied to the
     Authorization Callback Domain you registered), so do this step here once.
  5. On other devices (phone, tablet, another computer), open the LAN URL
     printed on startup, and log in with the same credentials. They read/write
     the same server-side data and reuse the Strava connection made in step 4
     automatically — no separate Strava login needed.

HTTPS via Tailscale (optional):
  1. In the Tailscale admin console, DNS page: enable MagicDNS, then under
     "HTTPS Certificates" select Enable HTTPS. One-time, account-level.
     Details: https://tailscale.com/docs/how-to/set-up-https-certificates
  2. Make sure the `tailscale` CLI is installed and on PATH on this machine
     (it already is if you installed the Tailscale app).
  3. In config.json, set "tls_enabled": true. Leave "tls_hostname" blank to
     auto-detect this machine's MagicDNS name, or set it explicitly. Leave
     "tls_port" blank to default to port + 1 (e.g. 8082 if port is 8081).
  4. Restart the server. It obtains a real certificate automatically (via
     `tailscale cert`) and serves HTTPS on the new port, alongside the
     existing plain-HTTP server — nothing about the HTTP setup above changes.
     The certificate renews itself automatically in the background.
  5. Use https://<your-tailscale-hostname>:<tls_port>/ from any device on
     your tailnet — including the local Strava-connect step in step 4 above,
     which can still use the plain http://localhost URL as before.

MacrosFirst (optional):
  MacrosFirst now has its own personal API, so nutrition data is pulled
  directly from https://my.macrosfirst.com/v1/days — no more Google Sheets
  Importer add-on or column-mapping step.
  1. Create a personal access token at https://app.macrosfirst.com/personal-access-tokens.
  2. In config.json, set macrosfirst_api_token to that token (looks like
     "mf_live_...").
  3. Restart the server, open Setup → Nutrition logging connection, and click "Sync now" — or just
     wait for the nightly automatic sync (macrosfirst_sync_time in
     config.json, default 04:00).
  4. Optional: tick "Push my daily targets to MacrosFirst on every sync"
     in that same panel (or set macrosfirst_push_targets: true in
     config.json) to write this app's targets into your MacrosFirst
     Nutritional Plan on every Sync and nightly auto-sync. This switches an
     Autopilot/Copilot plan to Manual.
"""

import base64
import json
import os
import re
import secrets
import socket
import ssl
import subprocess
import threading
import time
from datetime import datetime, timedelta
import urllib.parse
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import schedule_sync
import ironman_calibrate
import expenditure_audit
import macrosfirst_targets

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
ASSETS_DIR = os.path.join(ROOT, "assets")
CONFIGS_DIR = os.path.join(ROOT, "configs")
JS_DIR = os.path.join(ROOT, "src", "js")

# Where the per-install data lives: config.json, schedule_sources/, the TLS
# cert/key, secrets/ and caches/. Defaults to the project dir itself (the
# bind-mounted checkout docker-compose.yml uses). EB_DATA_DIR moves all of it
# under one separate directory with the same layout — deploy/deploy.sh sets
# it to /data, a named Docker volume, so the image only carries code and an
# image update never touches the data. Shipped files (configs/manifest.json,
# configs/config.example.json) always come from the project dir.
DATA_DIR = os.environ.get("EB_DATA_DIR") or ROOT
DATA_CONFIGS_DIR = os.path.join(DATA_DIR, "configs")
CACHES_DIR = os.path.join(DATA_DIR, "caches")
SECRETS_DIR = os.path.join(DATA_DIR, "secrets")
# "remote" when the image was pushed by deploy/deploy.sh from another
# machine: there's no git checkout or update watcher on this host, so the
# in-app Update button is replaced by a note to run deploy.sh instead.
UPDATE_MODE = os.environ.get("EB_UPDATE_MODE") or "local"

CONFIG_PATH = os.path.join(DATA_CONFIGS_DIR, "config.json")
TOKENS_PATH = os.path.join(SECRETS_DIR, "tokens.json")
CACHE_PATH = os.path.join(CACHES_DIR, "strava_cache.json")
INTERVALS_CACHE_PATH = os.path.join(CACHES_DIR, "intervals_cache.json")
STORE_PATH = os.path.join(SECRETS_DIR, "app_store.json")
SCHEDULE_SOURCES_DIR = os.path.join(DATA_CONFIGS_DIR, "schedule_sources")
TLS_CERT_PATH = os.path.join(DATA_CONFIGS_DIR, "tailscale.crt")
TLS_KEY_PATH = os.path.join(DATA_CONFIGS_DIR, "tailscale.key")
# In-app updates: POST /api/update drops UPDATE_REQUEST_PATH; on the host,
# energy-balance-update.path (installed by install.sh) sees it and runs
# update.sh, which pulls origin/main and re-runs docker compose if main moved,
# reporting progress in UPDATE_STATUS_PATH. The server can't do the rebuild
# itself — it runs inside the container being rebuilt.
UPDATE_REQUEST_PATH = os.path.join(CACHES_DIR, "update_request.json")
UPDATE_STATUS_PATH = os.path.join(CACHES_DIR, "update_status.json")

STRAVA_AUTHORIZE_URL = "https://www.strava.com/oauth/authorize"
STRAVA_TOKEN_URL = "https://www.strava.com/oauth/token"
STRAVA_API = "https://www.strava.com/api/v3"
INTERVALS_API = "https://intervals.icu/api/v1"

# A device (watch, bike computer) can take a while to sync a finished
# activity up to Strava/intervals.icu — well past midnight into the next
# day, in practice. Treating only literal "today" as live meant a session
# recorded late on a day that had already rolled over to "not today" could
# get cached-as-final without it, and (since only "today" is ever rechecked)
# would then never be picked up at all short of a manual ?refresh=true. Keep
# today AND yesterday live so a late-arriving activity still gets picked up
# on the next normal poll.
LIVE_REFETCH_DAYS = 1
MACROSFIRST_API = "https://my.macrosfirst.com"
MACROSFIRST_SYNC_LOOKBACK_DAYS = 35

# Python's urllib sends "Python-urllib/3.x" by default, which Cloudflare's
# Browser Integrity Check (and similar bot-detection on other APIs) flags
# and blocks outright — surfaces as a 403 "error code: 1010". A normal-looking
# browser User-Agent on our outbound requests avoids that.
OUTBOUND_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
}

# Icon/manifest assets served as static files — see logo-master.svg for the source.
STATIC_ASSETS = {
    "/favicon.ico": (ASSETS_DIR, "favicon.ico", "image/x-icon"),
    "/favicon-16x16.png": (ASSETS_DIR, "favicon-16x16.png", "image/png"),
    "/favicon-32x32.png": (ASSETS_DIR, "favicon-32x32.png", "image/png"),
    "/apple-touch-icon.png": (ASSETS_DIR, "apple-touch-icon.png", "image/png"),
    "/icon-192.png": (ASSETS_DIR, "icon-192.png", "image/png"),
    "/icon-512.png": (ASSETS_DIR, "icon-512.png", "image/png"),
    "/icon-192-maskable.png": (ASSETS_DIR, "icon-192-maskable.png", "image/png"),
    "/icon-512-maskable.png": (ASSETS_DIR, "icon-512-maskable.png", "image/png"),
    "/logo-header.png": (ASSETS_DIR, "logo-header.png", "image/png"),
    "/manifest.json": (CONFIGS_DIR, "manifest.json", "application/manifest+json"),
}


# Guards every JSON file's read-modify-write cycle. One global lock is simpler
# than per-file locks and these writes are infrequent/small enough that it
# costs nothing in practice — the goal is just to stop two nearly-simultaneous
# requests from truncating/writing the same file at the same time, which is
# exactly what corrupts it (interleaved partial writes -> invalid JSON).
_json_lock = threading.Lock()


def load_json(path, default=None):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r") as f:
            return json.load(f)
    except json.JSONDecodeError as e:
        # Don't let one corrupted file permanently break every request that
        # touches it — back it up for manual recovery and start fresh.
        backup_path = f"{path}.corrupt-{int(time.time())}"
        try:
            os.replace(path, backup_path)
            print(f"⚠️  {path} was corrupted ({e}); backed up to {backup_path} and starting fresh.")
        except OSError as backup_err:
            print(f"⚠️  {path} was corrupted ({e}); could not back it up: {backup_err}")
        return default


def save_json(path, data):
    """Writes to a temp file and atomically renames it into place, so a
    reader never sees a partially-written file, and a crash mid-write can't
    corrupt the original. Combined with _json_lock, this is what actually
    fixes the race — atomicity alone isn't enough if two writers still
    interleave their read-modify-write cycles."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = f"{path}.tmp-{os.getpid()}-{threading.get_ident()}"
    with open(tmp_path, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_path, path)


def load_store():
    """Generic key -> JSON value store, replacing what used to be per-browser
    localStorage. Keys used by the frontend: 'profile', 'nutrition-log',
    'weight-log', 'intervals-cache'."""
    with _json_lock:
        return load_json(STORE_PATH, {})


def save_store(store):
    with _json_lock:
        save_json(STORE_PATH, store)


def update_store(mutate_fn):
    """Atomic read-modify-write for the store: loads it, calls mutate_fn(store)
    to modify it in place (or return a replacement), and saves — all under one
    lock acquisition, so no other request's read-modify-write can interleave
    in between the read and the write. This is the piece that was missing:
    load_store()+save_store() called separately (as two lock acquisitions)
    still leaves a window for another thread to read stale data in between."""
    with _json_lock:
        store = load_json(STORE_PATH, {})
        result = mutate_fn(store)
        save_json(STORE_PATH, result if result is not None else store)
        return result if result is not None else store


def get_lan_ip():
    """Best-effort local network IP (doesn't actually send anything to 8.8.8.8,
    just uses a UDP socket to ask the OS which interface would be used)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return None
    finally:
        s.close()


def get_tls_config():
    """TLS is opt-in via config.json ('tls_enabled': true). Hostname can be
    set explicitly ('tls_hostname') or auto-detected from `tailscale status`.
    Requires MagicDNS + "Enable HTTPS" turned on once in the Tailscale admin
    console (DNS page) — tailscale.com/docs/how-to/set-up-https-certificates."""
    cfg = load_json(CONFIG_PATH, {})
    if not cfg.get("tls_enabled"):
        return None
    pinned = bool(cfg.get("tls_hostname"))
    hostname = cfg.get("tls_hostname") or get_tailscale_hostname()
    if not hostname:
        print("⚠️  tls_enabled is true but no tls_hostname is set and none could be")
        print("     auto-detected from `tailscale status`. Set tls_hostname in config.json,")
        print("     or make sure the tailscale CLI is on PATH and you're logged in.")
        return None
    tls_port = cfg.get("tls_port") or (cfg.get("port", 8081) + 1)
    return {"hostname": hostname, "port": tls_port, "pinned": pinned}


def get_tailscale_hostname():
    """Reads this machine's MagicDNS name from `tailscale status --json`."""
    try:
        result = subprocess.run(
            ["tailscale", "status", "--json"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            return None
        data = json.loads(result.stdout)
        dns_name = (data.get("Self", {}) or {}).get("DNSName", "")
        return dns_name.rstrip(".") or None
    except Exception:
        return None


# A machine's FIRST `tailscale cert` has to go through Let's Encrypt's DNS
# challenge, which regularly takes over a minute; after that tailscaled
# answers from its cache instantly. A short timeout kills that first request
# every time, so it could never succeed.
TLS_CERT_TIMEOUT = 300
# If getting a cert fails, try again this often (instead of staying on HTTP
# until someone restarts the server).
TLS_RETRY_SECONDS = 5 * 60


def ensure_tls_cert(hostname, cert_path, key_path):
    """Obtains (or renews) a real, trusted certificate for this hostname via
    Tailscale's built-in Let's Encrypt integration. Safe to call repeatedly —
    Tailscale just hands back the existing cert if it's still valid, so this
    can run on every startup and periodically thereafter without any cost."""
    try:
        result = subprocess.run(
            ["tailscale", "cert", "--cert-file", cert_path, "--key-file", key_path, hostname],
            capture_output=True, text=True, timeout=TLS_CERT_TIMEOUT,
        )
        if result.returncode != 0:
            print(f"  `tailscale cert` failed: {result.stderr.strip()}")
            return False
        return True
    except FileNotFoundError:
        print("  `tailscale` CLI not found on PATH — install Tailscale and make sure it's on PATH.")
        return False
    except Exception as e:
        print(f"  `tailscale cert` error: {e}")
        return False


def run_https_server(port, cert_path, key_path, ready_box):
    """Runs a second, HTTPS listener alongside the main HTTP one — same
    Handler, same data, different transport. Kept separate from the primary
    HTTP server (rather than replacing it) specifically so the Strava OAuth
    callback — which is hardcoded to plain http://localhost by Strava's own
    Authorization Callback Domain rules — keeps working unmodified."""
    https_server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    https_server.socket = context.wrap_socket(https_server.socket, server_side=True)
    ready_box["server"] = https_server
    ready_box["context"] = context
    ready_box["event"].set()
    https_server.serve_forever()


def https_setup_loop(tls_cfg):
    """Gets a cert and starts the HTTPS listener, retrying every
    TLS_RETRY_SECONDS until it works; then hands off to tls_renewal_loop."""
    hostname, port = tls_cfg["hostname"], tls_cfg["port"]
    while True:
        if ensure_tls_cert(hostname, TLS_CERT_PATH, TLS_KEY_PATH):
            ready_box = {"event": threading.Event()}
            threading.Thread(
                target=run_https_server,
                args=(port, TLS_CERT_PATH, TLS_KEY_PATH, ready_box),
                daemon=True,
            ).start()
            ready_box["event"].wait(timeout=10)
            if "context" in ready_box:
                print(f"  HTTPS (real, trusted cert): https://{hostname}:{port}/")
                tls_renewal_loop(hostname, TLS_CERT_PATH, TLS_KEY_PATH, ready_box["context"])
                return
            print("  ⚠️  HTTPS listener failed to start — staying on HTTP only.")
            return
        print("  ⚠️  Could not obtain a TLS certificate — on HTTP only for now.")
        print("     Make sure MagicDNS + \"Enable HTTPS\" are turned on for your tailnet:")
        print("     https://tailscale.com/docs/how-to/set-up-https-certificates")
        print(f"     Retrying in {TLS_RETRY_SECONDS // 60} minutes.")
        time.sleep(TLS_RETRY_SECONDS)


def tls_renewal_loop(hostname, cert_path, key_path, ssl_context):
    """Re-runs `tailscale cert` roughly daily. Reloading the context in place
    (rather than restarting the server) means already-open connections are
    unaffected and new ones just start picking up the renewed cert."""
    while True:
        time.sleep(20 * 60 * 60)
        if ensure_tls_cert(hostname, cert_path, key_path):
            try:
                ssl_context.load_cert_chain(cert_path, key_path)
                print("[tls] Certificate renewed.")
            except Exception as e:
                print(f"[tls] Renewed cert failed to load: {e}")


def load_cache():
    """Persistent on-disk cache of Strava activities, keyed by ISO date.
    An empty list for a date means "confirmed no activities that day" — a
    known rest day, not a gap. This survives server restarts, so a date is
    only ever fetched from Strava once (except today, always re-checked)."""
    return load_json(CACHE_PATH, {"by_date": {}})


def save_cache(cache):
    save_json(CACHE_PATH, cache)


def load_intervals_cache():
    """Same idea as the Strava cache, but for intervals.icu: activities and
    wellness entries, both keyed by ISO date. Fetched server-side now, so
    the data is available to every device without any browser having to
    have made the request first."""
    return load_json(INTERVALS_CACHE_PATH, {"activities_by_date": {}, "wellness_by_date": {}})


def save_intervals_cache(cache):
    save_json(INTERVALS_CACHE_PATH, cache)


def get_intervals_config():
    """intervals.icu credentials come from config.json now — a server-side
    default — rather than requiring each browser to have entered/cached an
    API key itself."""
    cfg = load_json(CONFIG_PATH, {})
    key = cfg.get("intervals_api_key")
    if not key:
        return None
    athlete_id = cfg.get("intervals_athlete_id") or "0"
    return {"api_key": key, "athlete_id": athlete_id}


def http_get_json_basic_auth(url, username, password):
    auth = base64.b64encode(f"{username}:{password}".encode()).decode()
    req = urllib.request.Request(url, headers={**OUTBOUND_HEADERS, "Authorization": f"Basic {auth}"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode())


def date_range(start_date, end_date):
    d0 = time.mktime(time.strptime(start_date, "%Y-%m-%d"))
    d1 = time.mktime(time.strptime(end_date, "%Y-%m-%d"))
    dates = []
    cur = d0
    while cur <= d1:
        dates.append(time.strftime("%Y-%m-%d", time.localtime(cur)))
        cur += 86400
    return dates


def get_config():
    cfg = load_json(CONFIG_PATH)
    if not cfg or not cfg.get("client_id") or not cfg.get("client_secret"):
        return None
    cfg.setdefault("port", 8081)
    return cfg


def get_macrosfirst_config():
    cfg = load_json(CONFIG_PATH, {})
    token = cfg.get("macrosfirst_api_token")
    if not token:
        return None
    return {"token": token, "sync_time": cfg.get("macrosfirst_sync_time") or "04:00",
            "push_targets": cfg.get("macrosfirst_push_targets") is True}


def set_macrosfirst_push_targets(enabled):
    """Persists the push-targets flag into config.json (the same file the
    server already writes for generated login credentials), so the UI toggle
    and a hand edit of config.json are the same setting."""
    with _json_lock:
        cfg = load_json(CONFIG_PATH, {})
        cfg["macrosfirst_push_targets"] = bool(enabled)
        save_json(CONFIG_PATH, cfg)


# Nutrient-map keys (USDA codes, per the MacrosFirst API's DayResponse.nutrients)
# for the four macros the app tracks. Preferred over the same-named top-level
# fields on DayResponse, which the API marks deprecated.
MACROSFIRST_NUTRIENT_KEYS = {"calories": "208", "protein": "203", "carbs": "205", "fat": "204"}


def macrosfirst_day_macros(day):
    """Returns None when the day has no nutrient data at all (e.g. a future
    date that hasn't been logged yet), so callers can omit it rather than
    writing a false all-zero entry that the chart would then plot as a real
    (and wrong) intake value."""
    nutrients = day.get("nutrients") or {}
    result = {}
    has_data = False
    for field, nutrient_key in MACROSFIRST_NUTRIENT_KEYS.items():
        value = nutrients.get(nutrient_key)
        if value is None:
            value = day.get(field)  # fall back to the deprecated top-level field
        if value is not None:
            has_data = True
        result[field] = value or 0
    return result if has_data else None


def fetch_macrosfirst_days(token, from_date, to_date):
    """GET /v1/days, which returns full day detail (including the nutrients
    map) for every day in the range — max 62 days per the API's own limit,
    well above MACROSFIRST_SYNC_LOOKBACK_DAYS."""
    url = f"{MACROSFIRST_API}/v1/days?from_date={from_date}&to_date={to_date}"
    return http_get_json(url, token)


def http_post_json(url, token, payload):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), method="POST",
        headers={**OUTBOUND_HEADERS, "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode())


def macrosfirst_local_today(tz_offset_min):
    """The athlete's calendar date. The server can't use its own clock: the
    Docker image has no timezone configured, so datetime.now() is UTC, which
    is already "tomorrow" by afternoon/evening in the Americas. That made
    the push window start a day late and skip today entirely. The browser
    sends its UTC offset with each push; it's saved so the nightly re-push
    (no browser involved) uses the same local date."""
    if isinstance(tz_offset_min, (int, float)) and not isinstance(tz_offset_min, bool) and abs(tz_offset_min) <= 14 * 60:
        return (datetime.utcnow() + timedelta(minutes=tz_offset_min)).date()
    return datetime.now().date()


def push_macrosfirst_targets(mcfg, target_plan=None, tz_offset_min=None):
    """Writes the app's macro targets for today..today+6 into the user's
    MacrosFirst Nutritional Plan (see macrosfirst_targets for why it's a
    rolling weekday window). `target_plan` ({date: targets}) is what the
    browser just computed; it's saved to the store first so the nightly
    auto-sync can re-push it once the day rolls over. With no plan given,
    the saved one is used. Returns a summary dict; the same summary is kept
    at store key macrosfirst-target-push. Skips the POST when MacrosFirst
    already holds these exact targets."""
    if target_plan is not None:
        def save_plan(s):
            s["macrosfirst-target-plan"] = target_plan
            if tz_offset_min is not None:
                s["macrosfirst-target-tz-offset"] = tz_offset_min
            return s
        update_store(save_plan)
    else:
        target_plan = load_store().get("macrosfirst-target-plan") or {}
    if tz_offset_min is None:
        tz_offset_min = load_store().get("macrosfirst-target-tz-offset")

    today = macrosfirst_local_today(tz_offset_min)
    if not any(macrosfirst_targets.clean_targets(target_plan.get((today + timedelta(days=i)).isoformat()))
               for i in range(macrosfirst_targets.PUSH_WINDOW_DAYS)):
        raise ValueError("No targets for the coming week yet — open the dashboard and Sync once.")

    user = http_get_json(f"{MACROSFIRST_API}/v1/users/", mcfg["token"])
    if not user.get("has_nutritional_plan"):
        raise ValueError("This MacrosFirst account has no Nutritional Plan yet (it still uses the older "
                         "scheduled goals, which this app doesn't write). Set up a plan in the MacrosFirst app first.")
    plan = http_get_json(f"{MACROSFIRST_API}/v1/nutritional-plan/", mcfg["token"])
    current = plan.get("schedule") or {}
    schedule, pushed = macrosfirst_targets.build_week_schedule(current, target_plan, today)
    previous_mode = plan.get("mode")
    changed = not macrosfirst_targets.schedules_equal(current, schedule) or previous_mode != 2
    if changed:
        http_post_json(f"{MACROSFIRST_API}/v1/nutritional-plan/", mcfg["token"], {"schedule": schedule})
    # Read today back, so the UI can say so if MacrosFirst keeps an older
    # target for a day that's already started instead of taking the new one.
    today_key = today.isoformat()
    want = schedule[macrosfirst_targets.WEEKDAYS[today.weekday()]]
    today_goal = None
    try:
        today_goal = (http_get_json(f"{MACROSFIRST_API}/v1/days/{today_key}", mcfg["token"]) or {}).get("goal")
    except (urllib.error.URLError, OSError, ValueError) as e:
        print(f"[macrosfirst-push] couldn't read back {today_key}: {e}")
    today_check = None
    if today_goal is not None:
        got = {f: today_goal.get(f) for f in macrosfirst_targets.FIELDS}
        today_check = {
            "date": today_key, "sent": want, "macrosfirst": got,
            "matches": all(got[f] is not None and abs(float(got[f]) - float(want[f])) <= 1 for f in macrosfirst_targets.FIELDS),
        }
    summary = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "changed": changed,
        "previousMode": macrosfirst_targets.PLAN_MODES.get(previous_mode, previous_mode),
        "today": today_key,
        "todayCheck": today_check,
        "pushed": {d: {"weekday": wd, **schedule[wd]} for d, wd in pushed.items()},
    }

    def save_summary(s):
        s["macrosfirst-target-push"] = summary
        return s
    update_store(save_summary)
    return summary


def normalize_nutrition_entry(raw):
    """Python mirror of the frontend's normalizeNutritionEntry — keeps manual
    and macrosfirst entries separate so one never silently clobbers the other."""
    if not raw:
        return {"manual": None, "macrosfirst": None}
    if "manual" in raw or "macrosfirst" in raw:
        return {"manual": raw.get("manual"), "macrosfirst": raw.get("macrosfirst")}
    return {"manual": raw, "macrosfirst": None}  # legacy flat shape


def merge_macrosfirst_into_nutrition(nutrition, updates):
    """Merges {date: {calories,protein,carbs,fat}} into nutrition-log's
    macrosfirst slot per date, preserving each date's manual entry (never
    touching it). Mutates and returns `nutrition`. Shared by the MacrosFirst
    auto-sync background job and the client-triggered CSV/MacrosFirst bulk
    import, so the two merge rules can't drift apart."""
    for date_key, macros in updates.items():
        existing = normalize_nutrition_entry(nutrition.get(date_key))
        existing["macrosfirst"] = macros
        nutrition[date_key] = existing
    return nutrition


def sync_macrosfirst(mcfg, days_back=MACROSFIRST_SYNC_LOOKBACK_DAYS):
    """Fetches the last `days_back` days from the MacrosFirst API and writes
    them straight into nutrition-log's macrosfirst slot for each date.
    Re-fetching already-synced dates is intentional and harmless (the merge
    is a per-date overwrite of just the macrosfirst slot) — it's how a
    correction made in MacrosFirst after the fact still reaches this app.
    Shared by the manual /api/macrosfirst/sync endpoint and the nightly
    auto-sync job, so the two can't drift apart."""
    today = time.strftime("%Y-%m-%d", time.localtime())
    from_date = time.strftime("%Y-%m-%d", time.localtime(time.time() - days_back * 86400))
    days = fetch_macrosfirst_days(mcfg["token"], from_date, today)  # network call — kept outside the lock below
    updates = {day["day"]: macrosfirst_day_macros(day) for day in days}
    updates = {date_key: macros for date_key, macros in updates.items() if macros is not None}  # skip days with no logged data (e.g. not-yet-happened)

    # Only this part touches the shared file, and it's a fast in-memory merge —
    # re-reads nutrition-log fresh under the lock so a concurrent write to some
    # other date (e.g. a manual entry from the browser) can't get clobbered.
    def mutate(s):
        nutrition = s.get("nutrition-log") or {}
        merge_macrosfirst_into_nutrition(nutrition, updates)
        s["nutrition-log"] = nutrition
        s["macrosfirst-last-auto-sync"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        return s
    update_store(mutate)
    return updates


def seconds_until_next(hh, mm):
    now = datetime.now()
    target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def macrosfirst_auto_sync_loop():
    while True:
        mcfg = get_macrosfirst_config()
        time_str = (mcfg or {}).get("sync_time") or "04:00"
        try:
            hh, mm = (int(x) for x in time_str.split(":"))
        except Exception:
            hh, mm = 4, 0
        wait = seconds_until_next(hh, mm)
        print(f"[macrosfirst-sync] next automatic sync at {hh:02d}:{mm:02d} (in {wait / 3600:.1f}h)")
        time.sleep(wait)
        if not mcfg:
            continue
        try:
            updates = sync_macrosfirst(mcfg)
            print(f"[macrosfirst-sync] imported {len(updates)} day(s)")
            if mcfg.get("push_targets"):
                summary = push_macrosfirst_targets(mcfg)
                print(f"[macrosfirst-sync] targets pushed for {len(summary['pushed'])} day(s)"
                      f"{'' if summary['changed'] else ' (already up to date)'}")
        except urllib.error.HTTPError as e:
            print(f"[macrosfirst-sync] failed: MacrosFirst API error {e.code}: {e.read().decode()}")
        except Exception as e:
            print(f"[macrosfirst-sync] failed: {e}")


def schedule_sources_sync_loop(poll_seconds=30):
    """Watches every schedule_sources/*.json file and re-imports one the
    moment its content changes — detected by sha256, not mtime, so a touch
    or a checkout that doesn't actually change the plan can't trigger a
    pointless re-import. Hashes are kept in the store itself
    (schedule-source-hashes) so a server restart doesn't re-import every
    file from scratch. A file that fails to parse is logged and its bad
    hash is still recorded, so it's only retried once its content changes
    again (e.g. once you fix it) rather than every poll."""
    while True:
        time.sleep(poll_seconds)
        try:
            sources = schedule_sync.discover_schedule_sources(SCHEDULE_SOURCES_DIR)
        except OSError as e:
            print(f"[schedule-sync] failed to list {SCHEDULE_SOURCES_DIR}: {e}")
            continue

        for path, source_tag in sources:
            try:
                new_hash = schedule_sync.file_sha256(path)
            except OSError as e:
                print(f"[schedule-sync] {source_tag}: could not read {path}: {e}")
                continue

            store = load_store()
            old_hash = (store.get("schedule-source-hashes") or {}).get(source_tag)
            if old_hash == new_hash:
                continue

            try:
                with open(path) as f:
                    plan = json.load(f)
            except (OSError, json.JSONDecodeError) as e:
                print(f"[schedule-sync] {source_tag}: invalid JSON in {path}: {e}")

                def mark_bad(s, tag=source_tag, h=new_hash):
                    hashes = s.setdefault("schedule-source-hashes", {})
                    hashes[tag] = h
                    return s
                update_store(mark_bad)
                continue

            try:
                def mutate(s, plan=plan, tag=source_tag, h=new_hash):
                    new_schedule, lines = schedule_sync.sync_source_into_store(s, plan, tag)
                    s["training-schedule"] = new_schedule
                    hashes = s.setdefault("schedule-source-hashes", {})
                    hashes[tag] = h
                    for line in lines:
                        print(f"[schedule-sync] {line}")
                    return s
                update_store(mutate)
            except Exception as e:
                # A syntactically-valid-JSON-but-wrong-shape file (missing keys
                # a plan/entries file is expected to have) must not take the
                # whole background thread down with it — every other source
                # file would silently stop auto-importing too. Log it and mark
                # the hash bad, same as the JSON-parse-failure case above, so
                # it's only retried once the file's content actually changes.
                print(f"[schedule-sync] {source_tag}: import failed: {e}")

                def mark_bad(s, tag=source_tag, h=new_hash):
                    hashes = s.setdefault("schedule-source-hashes", {})
                    hashes[tag] = h
                    return s
                update_store(mark_bad)


def load_schedule_source_plans():
    """Every schedule_sources/*.json file in "plan" shape ({meta, weeks}),
    oldest-modified first, so ironman_calibrate.project_plan lets the newest
    file win for any week two files both cover. "entries"-shape files carry
    no week structure and are skipped. Read-only — never touches the store."""
    plans = []
    for path, tag in schedule_sync.discover_schedule_sources(SCHEDULE_SOURCES_DIR):
        try:
            with open(path) as f:
                data = json.load(f)
            mtime = os.path.getmtime(path)
        except (OSError, json.JSONDecodeError) as e:
            print(f"[ironman] skipping {path}: {e}")
            continue
        if isinstance(data, dict) and isinstance(data.get("weeks"), list):
            plans.append((mtime, tag, data))
    plans.sort(key=lambda t: t[0])
    return [(tag, data) for _, tag, data in plans]


def run_ironman_calibration():
    """Re-fits IronMan-mode parameters from the current store and saves them
    under `ironman-calibration`. The (slow-ish, ~1s) fit runs on a snapshot
    OUTSIDE the store lock; only the final single-key write goes through
    update_store, so a concurrent nutrition/weight save is never blocked on
    it or clobbered by it."""
    snapshot = load_store()
    plans = [p for _, p in load_schedule_source_plans()]
    calibration = ironman_calibrate.run_calibration(snapshot, plans)

    def mutate(s):
        s["ironman-calibration"] = calibration
        return s
    update_store(mutate)
    return calibration


def ensure_auth_config():
    """Guarantees a username/password exist — generating and saving one on
    first run if config.json doesn't have them — so the server never runs
    open to the network. Returns (username, password, was_just_generated)."""
    cfg = load_json(CONFIG_PATH, {})
    changed = False
    generated = False
    if not cfg.get("access_username"):
        cfg["access_username"] = "athlete"
        changed = True
    if not cfg.get("access_password"):
        cfg["access_password"] = secrets.token_urlsafe(9)
        changed = True
        generated = True
    if changed:
        save_json(CONFIG_PATH, cfg)
    return cfg["access_username"], cfg["access_password"], generated


def http_post_form(url, fields):
    data = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(url, data=data, method="POST", headers=OUTBOUND_HEADERS)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode())


def http_get_json(url, token):
    req = urllib.request.Request(url, headers={**OUTBOUND_HEADERS, "Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode())


def ensure_fresh_token(cfg):
    tokens = load_json(TOKENS_PATH)
    if not tokens:
        return None
    if tokens.get("expires_at", 0) > time.time() + 60:
        return tokens
    # refresh
    try:
        result = http_post_form(STRAVA_TOKEN_URL, {
            "client_id": cfg["client_id"],
            "client_secret": cfg["client_secret"],
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
        })
    except urllib.error.HTTPError as e:
        print("Token refresh failed:", e.read())
        return None
    tokens["access_token"] = result["access_token"]
    tokens["refresh_token"] = result["refresh_token"]
    tokens["expires_at"] = result["expires_at"]
    save_json(TOKENS_PATH, tokens)
    return tokens


DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print("[server]", fmt % args)

    def _check_auth(self):
        """HTTP Basic Auth, always required — this server is reachable from
        every device on your network, not just localhost, so there's no
        "off" mode. Credentials come from config.json (auto-generated on
        first run if not set — see the terminal output at startup)."""
        user, pw, _ = ensure_auth_config()
        header = self.headers.get("Authorization", "")
        if header.startswith("Basic "):
            try:
                decoded = base64.b64decode(header[6:]).decode()
                got_user, got_pw = decoded.split(":", 1)
                if got_user == user and got_pw == pw:
                    return True
            except Exception:
                pass
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Fourth Discipline"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def _send_json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html, status=200):
        body = html.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path, content_type, no_cache=False):
        """no_cache forces the browser to revalidate on every load — without it,
        mobile browsers (and home-screen PWAs especially) can keep running a
        stale app.js for days after a deploy, silently computing targets with
        old logic against the same server-side data."""
        if not os.path.exists(path):
            self.send_response(404)
            self.end_headers()
            return
        with open(path, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if no_cache:
            self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self):
        """Raises json.JSONDecodeError on bad input — callers turn that into
        a 400, same convention everywhere this is used."""
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b"null"
        return json.loads(raw.decode())

    def do_GET(self):
        if not self._check_auth():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/":
            return self._send_file(os.path.join(ROOT, "index.html"), "text/html; charset=utf-8", no_cache=True)
        if path == "/app.js":
            return self._send_file(os.path.join(JS_DIR, "app.js"), "application/javascript", no_cache=True)
        if path in STATIC_ASSETS:
            fdir, fname, ctype = STATIC_ASSETS[path]
            return self._send_file(os.path.join(fdir, fname), ctype)

        if path == "/login":
            cfg = get_config()
            if not cfg:
                return self._send_html(MISSING_CONFIG_HTML, 500)
            host = (self.headers.get("Host") or "").split(":")[0]
            if host not in ("localhost", "127.0.0.1"):
                return self._send_html(WRONG_HOST_LOGIN_HTML.format(port=cfg["port"]), 400)
            redirect_uri = f"http://localhost:{cfg['port']}/callback"
            params = {
                "client_id": cfg["client_id"],
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "approval_prompt": "auto",
                "scope": "activity:read_all,profile:read_all",
            }
            url = STRAVA_AUTHORIZE_URL + "?" + urllib.parse.urlencode(params)
            self.send_response(302)
            self.send_header("Location", url)
            self.end_headers()
            return

        if path == "/callback":
            cfg = get_config()
            if not cfg:
                return self._send_html(MISSING_CONFIG_HTML, 500)
            error = qs.get("error", [None])[0]
            if error:
                return self._send_html(f"<h2>Strava authorization failed</h2><p>{error}</p>", 400)
            code = qs.get("code", [None])[0]
            if not code:
                return self._send_html("<h2>Missing authorization code</h2>", 400)
            try:
                result = http_post_form(STRAVA_TOKEN_URL, {
                    "client_id": cfg["client_id"],
                    "client_secret": cfg["client_secret"],
                    "code": code,
                    "grant_type": "authorization_code",
                })
            except urllib.error.HTTPError as e:
                return self._send_html(f"<h2>Token exchange failed</h2><pre>{e.read().decode()}</pre>", 500)
            tokens = {
                "access_token": result["access_token"],
                "refresh_token": result["refresh_token"],
                "expires_at": result["expires_at"],
                "athlete": result.get("athlete"),
            }
            save_json(TOKENS_PATH, tokens)
            self.send_response(302)
            self.send_header("Location", "/")
            self.end_headers()
            return

        if path == "/api/macrosfirst/status":
            mcfg = get_macrosfirst_config()
            if not mcfg:
                return self._send_json({"connected": False, "configError": True})
            store = load_store()
            return self._send_json({"connected": True, "pushTargets": mcfg["push_targets"],
                                    "lastTargetPush": store.get("macrosfirst-target-push")})

        if path == "/api/strava/status":
            cfg = get_config()
            if not cfg:
                return self._send_json({"connected": False, "configError": True})
            tokens = ensure_fresh_token(cfg)
            if not tokens:
                return self._send_json({"connected": False})
            athlete = tokens.get("athlete") or {}
            return self._send_json({
                "connected": True,
                "athlete": {
                    "firstname": athlete.get("firstname"),
                    "lastname": athlete.get("lastname"),
                },
            })

        if path == "/api/strava/disconnect":
            if os.path.exists(TOKENS_PATH):
                os.remove(TOKENS_PATH)
            return self._send_json({"ok": True})

        if path == "/api/update/status":
            request = load_json(UPDATE_REQUEST_PATH) if os.path.exists(UPDATE_REQUEST_PATH) else None
            return self._send_json({
                "mode": UPDATE_MODE,
                "pending": request is not None,
                "requested_at": (request or {}).get("requested_at"),
                "status": load_json(UPDATE_STATUS_PATH),
            })

        if path == "/api/strava/cache/status":
            cache = load_cache()
            dates = list(cache.get("by_date", {}).keys())
            return self._send_json({"cachedDates": len(dates), "oldest": min(dates) if dates else None, "newest": max(dates) if dates else None})

        if path == "/api/strava/cache/clear":
            if os.path.exists(CACHE_PATH):
                os.remove(CACHE_PATH)
            return self._send_json({"ok": True})

        if path == "/api/store":
            key = qs.get("key", [None])[0]
            if not key:
                return self._send_json({"error": "missing key"}, 400)
            store = load_store()
            return self._send_json({"key": key, "value": store.get(key)})

        # IronMan mode's whole-plan forward projection. Reads the plan files
        # in schedule_sources/ directly (schedule_sync only imports 8 weeks of
        # sessions into training-schedule, which is far short of a full IM
        # build). Read-only: uses the saved `ironman-calibration` if there is
        # one, else fits on the fly without saving it.
        #   ?from=YYYY-MM-DD&to=YYYY-MM-DD  (week-start bounds; default: this
        #   week's Monday .. end of plan)
        if path == "/api/ironman/projection":
            store = load_store()
            plans = load_schedule_source_plans()
            if not plans:
                return self._send_json({"weeks": [], "sources": [], "error": "no plan files in schedule_sources/"})
            calibration = store.get("ironman-calibration")
            saved = bool(calibration)
            if not calibration:
                calibration = ironman_calibrate.run_calibration(store, [p for _, p in plans])
            today = datetime.now().date()
            start = qs.get("from", [None])[0] or (today - timedelta(days=today.weekday())).isoformat()
            end = qs.get("to", [None])[0]
            if (start and not DATE_RE.match(start)) or (end and not DATE_RE.match(end)):
                return self._send_json({"error": "from/to must be YYYY-MM-DD"}, 400)
            plan_dicts = [p for _, p in plans]
            athlete = ironman_calibrate.athlete_inputs(store, plan_dicts)
            weeks = ironman_calibrate.project_plan(plan_dicts, calibration, athlete, start, end)
            races = []
            for _, p in plans:
                for r in (p.get("meta") or {}).get("races", []):
                    if r.get("date") and r["date"] >= start and r not in races:
                        races.append({"date": r["date"], "name": r.get("name"), "id": r.get("id")})
            return self._send_json({
                "weeks": weeks,
                "races": sorted(races, key=lambda r: r["date"]),
                "sources": [tag for tag, _ in plans],
                "calibrationSaved": saved,
                "calibrationFittedAt": calibration.get("fittedAt"),
                "weightKg": athlete["weightKg"],
            })

        # Measured non-exercise expenditure (BMR + NEAT + EPOC + TEF) from
        # logged intake vs the smoothed weight trend, compared with the app's
        # current NEAT/EPOC settings (Setup -> Model tuning). Read-only.
        #   ?days=N  recommendation window ending at the last weigh-in (default 56)
        if path == "/api/expenditure/audit":
            try:
                days = int(qs.get("days", ["56"])[0])
            except ValueError:
                return self._send_json({"error": "days must be an integer"}, 400)
            days = max(14, min(365, days))
            try:
                result = expenditure_audit.run_audit(load_store(), days=days)
            except Exception as e:
                return self._send_json({"error": f"audit failed: {e}"}, 500)
            return self._send_json(result)

        if path == "/api/intervals/status":
            cfg = get_intervals_config()
            return self._send_json({"configured": cfg is not None, "athleteId": cfg["athlete_id"] if cfg else None})

        if path == "/api/intervals/activities":
            cfg = get_intervals_config()
            if not cfg:
                return self._send_json({"error": "intervals.icu not configured. Add intervals_api_key to config.json."}, 500)

            dates_param = qs.get("dates", [None])[0]
            force_refresh = qs.get("refresh", ["false"])[0].lower() == "true"
            today = time.strftime("%Y-%m-%d", time.localtime())
            live_cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - LIVE_REFETCH_DAYS * 86400))

            if dates_param:
                requested_dates = sorted(set(d for d in dates_param.split(",") if d))
            else:
                days = int(qs.get("days", ["21"])[0])
                oldest = time.strftime("%Y-%m-%d", time.localtime(time.time() - days * 86400))
                requested_dates = date_range(oldest, today)

            cache = load_intervals_cache()
            acts_by_date = cache.setdefault("activities_by_date", {})
            wellness_by_date = cache.setdefault("wellness_by_date", {})

            # Same idea as the Strava cache: skip intervals.icu entirely for
            # any date we've already fetched, except the still-live window
            # (today and the last LIVE_REFETCH_DAYS day(s), to catch
            # activities a device synced up late).
            dates_to_fetch = [d for d in requested_dates if force_refresh or d >= live_cutoff or d not in acts_by_date]

            if dates_to_fetch:
                oldest_f, newest_f = min(dates_to_fetch), max(dates_to_fetch)
                try:
                    act_url = f"{INTERVALS_API}/athlete/{cfg['athlete_id']}/activities?oldest={oldest_f}&newest={newest_f}"
                    act_data = http_get_json_basic_auth(act_url, "API_KEY", cfg["api_key"])

                    well_url = f"{INTERVALS_API}/athlete/{cfg['athlete_id']}/wellness.json?oldest={oldest_f}&newest={newest_f}"
                    try:
                        well_data = http_get_json_basic_auth(well_url, "API_KEY", cfg["api_key"])
                    except urllib.error.HTTPError:
                        well_data = []

                    fetched_acts_by_date = {d: [] for d in dates_to_fetch}
                    for a in act_data:
                        d = (a.get("start_date_local") or a.get("start_date") or "")[:10]
                        if d in fetched_acts_by_date:
                            fetched_acts_by_date[d].append(a)
                        elif d:
                            fetched_acts_by_date.setdefault(d, []).append(a)

                    fetched_wellness_by_date = {}
                    for w in well_data:
                        d = w.get("id") or w.get("date")
                        if d:
                            fetched_wellness_by_date[d] = w

                    for d in dates_to_fetch:
                        acts_by_date[d] = fetched_acts_by_date.get(d, [])
                        wellness_by_date[d] = fetched_wellness_by_date.get(d)  # may be None — cached as such
                    save_intervals_cache(cache)
                except urllib.error.HTTPError as e:
                    body = e.read().decode()
                    return self._send_json({"error": f"intervals.icu API error {e.code}: {body}"}, 502)

            activities = []
            wellness = []
            for d in requested_dates:
                activities.extend(acts_by_date.get(d, []))
                w = wellness_by_date.get(d)
                if w:
                    wellness.append(w)

            return self._send_json({
                "activities": activities,
                "wellness": wellness,
                "syncedDates": requested_dates,
                "fromCache": len(requested_dates) - len(dates_to_fetch),
                "fetchedFromIntervals": len(dates_to_fetch),
            })

        if path == "/api/strava/activities":
            cfg = get_config()
            if not cfg:
                return self._send_json({"error": "Server not configured. See config.example.json."}, 500)
            tokens = ensure_fresh_token(cfg)
            if not tokens:
                return self._send_json({"error": "Not connected to Strava. Visit /login first."}, 401)

            dates_param = qs.get("dates", [None])[0]
            force_refresh = qs.get("refresh", ["false"])[0].lower() == "true"
            today = time.strftime("%Y-%m-%d", time.localtime())
            live_cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - LIVE_REFETCH_DAYS * 86400))

            if dates_param:
                requested_dates = sorted(set(d for d in dates_param.split(",") if d))
            else:
                # Full-range mode: used for the initial bootstrap sync.
                days = int(qs.get("days", ["21"])[0])
                oldest = time.strftime("%Y-%m-%d", time.localtime(time.time() - days * 86400))
                requested_dates = date_range(oldest, today)

            cache = load_cache()
            by_date = cache.setdefault("by_date", {})

            # Skip Strava entirely for any date already on disk — except the
            # still-live window (today and the last LIVE_REFETCH_DAYS day(s)),
            # which stays "live" since more activities can still land on it
            # (including a late device sync of a session from that day).
            dates_to_fetch = [d for d in requested_dates if force_refresh or d >= live_cutoff or d not in by_date]

            if dates_to_fetch:
                oldest_f, newest_f = min(dates_to_fetch), max(dates_to_fetch)
                after_ts = int(time.mktime(time.strptime(oldest_f, "%Y-%m-%d")))
                before_ts = int(time.mktime(time.strptime(newest_f, "%Y-%m-%d"))) + 86400
                try:
                    summaries = []
                    page = 1
                    while True:
                        url = f"{STRAVA_API}/athlete/activities?after={after_ts}&before={before_ts}&per_page=100&page={page}"
                        batch = http_get_json(url, tokens["access_token"])
                        if not batch:
                            break
                        summaries.extend(batch)
                        if len(batch) < 100:
                            break
                        page += 1
                        if page > 5:  # safety cap: 500 activities
                            break

                    wanted = set(dates_to_fetch)
                    summaries = [s for s in summaries if (s.get("start_date_local") or "")[:10] in wanted]

                    fetched_by_date = {d: [] for d in dates_to_fetch}
                    for s in summaries:
                        d = (s.get("start_date_local") or "")[:10]
                        act_id = s["id"]
                        try:
                            detail = http_get_json(f"{STRAVA_API}/activities/{act_id}", tokens["access_token"])
                        except urllib.error.HTTPError:
                            detail = {}
                        fetched_by_date.setdefault(d, []).append({
                            "id": act_id,
                            "name": s.get("name"),
                            "type": s.get("type"),
                            "start_date_local": s.get("start_date_local"),
                            "moving_time": s.get("moving_time"),
                            "kilojoules": s.get("kilojoules"),
                            "calories": detail.get("calories"),
                            "suffer_score": detail.get("suffer_score") or s.get("suffer_score"),
                        })

                    for d, acts in fetched_by_date.items():
                        by_date[d] = acts  # empty list = confirmed rest day, cached as such
                    save_cache(cache)
                except urllib.error.HTTPError as e:
                    body = e.read().decode()
                    return self._send_json({"error": f"Strava API error {e.code}: {body}"}, 502)

            results = []
            for d in requested_dates:
                results.extend(by_date.get(d, []))

            return self._send_json({
                "activities": results,
                "syncedDates": requested_dates,
                "fromCache": len(requested_dates) - len(dates_to_fetch),
                "fetchedFromStrava": len(dates_to_fetch),
            })

        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        if not self._check_auth():
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/api/store":
            key = qs.get("key", [None])[0]
            if not key:
                return self._send_json({"error": "missing key"}, 400)
            try:
                value = self._read_json_body()
            except json.JSONDecodeError:
                return self._send_json({"error": "invalid JSON body"}, 400)

            def mutate(s):
                s[key] = value
                return s
            update_store(mutate)
            return self._send_json({"ok": True, "key": key})

        if path == "/api/update":
            if UPDATE_MODE == "remote":
                return self._send_json({"error": "This install is deployed from another machine — run deploy/deploy.sh there to update it."}, 409)
            requested_at = datetime.now().astimezone().isoformat(timespec="seconds")
            save_json(UPDATE_REQUEST_PATH, {"requested_at": requested_at})
            return self._send_json({"ok": True, "requested_at": requested_at})

        # ---- Per-date merge endpoints for nutrition-log / weight-log ----
        # Unlike the generic /api/store above (which trusts the client's whole
        # object wholesale — fine for keys only ever edited from one place at
        # a time), these re-read the store fresh under update_store's lock and
        # merge just the one date touched, the same pattern already proven in
        # sync_macrosfirst. This is what actually stops a stale client (a
        # second device, or a browser tab left open across the nightly
        # MacrosFirst auto-sync) from wholesale-overwriting every other
        # date's data with its own out-of-date in-memory copy.
        if path == "/api/nutrition/day":
            date = qs.get("date", [None])[0]
            if not date or not DATE_RE.match(date):
                return self._send_json({"error": "missing or invalid date (expected YYYY-MM-DD)"}, 400)
            try:
                body = self._read_json_body()
            except json.JSONDecodeError:
                return self._send_json({"error": "invalid JSON body"}, 400)
            manual = body.get("manual") if isinstance(body, dict) else None

            def mutate(s):
                nutrition = s.get("nutrition-log") or {}
                existing = normalize_nutrition_entry(nutrition.get(date))
                existing["manual"] = manual
                nutrition[date] = existing
                s["nutrition-log"] = nutrition
                return s
            result = update_store(mutate)
            return self._send_json({"ok": True, "date": date, "entry": result["nutrition-log"][date]})

        if path == "/api/nutrition/day/delete":
            date = qs.get("date", [None])[0]
            if not date:
                return self._send_json({"error": "missing date"}, 400)

            def mutate(s):
                nutrition = s.get("nutrition-log") or {}
                nutrition.pop(date, None)
                s["nutrition-log"] = nutrition
                return s
            update_store(mutate)
            return self._send_json({"ok": True, "date": date})

        # Manual correction for the Schedule tab's auto-matched planned-vs-
        # actual pairing (which is only ever a same-activity-type-plus-
        # closest-duration guess). Per-date merge, same reasoning as the
        # nutrition/weight endpoints above: two devices/tabs correcting
        # different days at once must not clobber each other.
        #   {"plannedKey": "...", "actualKey": "<key>"}      -> force that match
        #   {"plannedKey": "...", "actualKey": null}         -> force "no match"
        #   {"plannedKey": "..."}  (no actualKey field at all) -> clear the
        #     override for that plannedKey, reverting to the auto-guess
        if path == "/api/schedule/match-override":
            date = qs.get("date", [None])[0]
            if not date or not DATE_RE.match(date):
                return self._send_json({"error": "missing or invalid date (expected YYYY-MM-DD)"}, 400)
            try:
                body = self._read_json_body()
            except json.JSONDecodeError:
                return self._send_json({"error": "invalid JSON body"}, 400)
            planned_key = body.get("plannedKey") if isinstance(body, dict) else None
            if not planned_key:
                return self._send_json({"error": "missing plannedKey"}, 400)
            clear = not (isinstance(body, dict) and "actualKey" in body)
            actual_key = None if clear else body.get("actualKey")

            def mutate(s):
                overrides = s.get("schedule-match-overrides") or {}
                day = dict(overrides.get(date) or {})
                if clear:
                    day.pop(planned_key, None)
                else:
                    day[planned_key] = actual_key
                if day:
                    overrides[date] = day
                else:
                    overrides.pop(date, None)
                s["schedule-match-overrides"] = overrides
                return s
            result = update_store(mutate)
            return self._send_json({
                "ok": True,
                "date": date,
                "overrides": result.get("schedule-match-overrides", {}).get(date, {}),
            })

        # Manual override for a fetched activity's calories-burned figure
        # (Strava/intervals.icu estimates are sometimes way off for a given
        # workout). Keyed directly by activity key rather than by date, since
        # each activity is only ever edited from one place (its own chip) so
        # there's no cross-device/tab race to guard against like nutrition
        # and weight logs have.
        #   {"activityKey": "strava-12345", "kcal": 812}  -> set override
        #   {"activityKey": "strava-12345", "kcal": null}  -> clear override
        if path == "/api/activity/kcal-override":
            try:
                body = self._read_json_body()
            except json.JSONDecodeError:
                return self._send_json({"error": "invalid JSON body"}, 400)
            activity_key = body.get("activityKey") if isinstance(body, dict) else None
            if not activity_key:
                return self._send_json({"error": "missing activityKey"}, 400)
            kcal = body.get("kcal") if isinstance(body, dict) else None
            if kcal is not None and not isinstance(kcal, (int, float)):
                return self._send_json({"error": "'kcal' must be a number or null"}, 400)

            def mutate(s):
                overrides = s.get("activity-kcal-overrides") or {}
                if kcal is None:
                    overrides.pop(activity_key, None)
                else:
                    overrides[activity_key] = kcal
                s["activity-kcal-overrides"] = overrides
                return s
            result = update_store(mutate)
            return self._send_json({
                "ok": True,
                "activityKey": activity_key,
                "kcal": result.get("activity-kcal-overrides", {}).get(activity_key),
            })

        if path == "/api/nutrition/bulk":
            try:
                body = self._read_json_body()
            except json.JSONDecodeError:
                return self._send_json({"error": "invalid JSON body"}, 400)
            days = body.get("days") if isinstance(body, dict) else None
            if not isinstance(days, dict):
                return self._send_json({"error": "missing 'days' object"}, 400)

            def mutate(s):
                nutrition = s.get("nutrition-log") or {}
                merge_macrosfirst_into_nutrition(nutrition, days)
                s["nutrition-log"] = nutrition
                return s
            update_store(mutate)
            return self._send_json({"ok": True, "count": len(days)})

        if path == "/api/macrosfirst/sync":
            mcfg = get_macrosfirst_config()
            if not mcfg:
                return self._send_json({"error": "MacrosFirst not configured. Add macrosfirst_api_token to config.json."}, 500)
            try:
                body = self._read_json_body()
            except json.JSONDecodeError:
                return self._send_json({"error": "invalid JSON body"}, 400)
            days_back = (body or {}).get("days") if isinstance(body, dict) else None
            if days_back is None:
                days_back = MACROSFIRST_SYNC_LOOKBACK_DAYS
            elif not isinstance(days_back, int) or isinstance(days_back, bool) or days_back <= 0:
                return self._send_json({"error": "'days' must be a positive integer"}, 400)
            try:
                updates = sync_macrosfirst(mcfg, days_back=days_back)
            except urllib.error.HTTPError as e:
                return self._send_json({"error": f"MacrosFirst API error {e.code}: {e.read().decode()}"}, 502)
            except (urllib.error.URLError, OSError) as e:
                # Network-level failure (DNS, proxy, timeout): answer with a
                # readable error instead of dropping the connection.
                reason = getattr(e, "reason", e)
                return self._send_json({"error": f"Couldn't reach MacrosFirst: {reason}"}, 502)
            return self._send_json({"ok": True, "count": len(updates), "days": updates})

        if path == "/api/macrosfirst/settings":
            if not get_macrosfirst_config():
                return self._send_json({"error": "MacrosFirst not configured. Add macrosfirst_api_token to config.json."}, 500)
            try:
                body = self._read_json_body()
            except json.JSONDecodeError:
                return self._send_json({"error": "invalid JSON body"}, 400)
            if not isinstance(body, dict) or not isinstance(body.get("pushTargets"), bool):
                return self._send_json({"error": "'pushTargets' must be true or false"}, 400)
            set_macrosfirst_push_targets(body["pushTargets"])
            return self._send_json({"ok": True, "pushTargets": body["pushTargets"]})

        # Body: {"targets": {"YYYY-MM-DD": {calories, protein, carbs, fat}}},
        # the browser's own per-date targets (they're computed client-side in
        # dailyRows). Refused while the config flag is off, so nothing reaches
        # MacrosFirst unless the user opted in.
        if path == "/api/macrosfirst/push-targets":
            mcfg = get_macrosfirst_config()
            if not mcfg:
                return self._send_json({"error": "MacrosFirst not configured. Add macrosfirst_api_token to config.json."}, 500)
            if not mcfg["push_targets"]:
                return self._send_json({"error": "Pushing targets to MacrosFirst is turned off (macrosfirst_push_targets)."}, 409)
            try:
                body = self._read_json_body()
            except json.JSONDecodeError:
                return self._send_json({"error": "invalid JSON body"}, 400)
            target_plan = macrosfirst_targets.clean_target_plan((body or {}).get("targets") if isinstance(body, dict) else None)
            if not target_plan:
                return self._send_json({"error": "'targets' must map dates to {calories, protein, carbs, fat}"}, 400)
            # Optional: a page loaded before this field existed (a tab or
            # installed app left open across an update) doesn't send it.
            # Missing or bad -> None, and push_macrosfirst_targets falls back
            # to the last offset a browser sent, then the server clock.
            tz_offset_min = body.get("tzOffsetMin")
            if isinstance(tz_offset_min, bool) or not isinstance(tz_offset_min, (int, float)) or abs(tz_offset_min) > 14 * 60:
                tz_offset_min = None
            try:
                summary = push_macrosfirst_targets(mcfg, target_plan, tz_offset_min)
            except ValueError as e:
                return self._send_json({"error": str(e)}, 409)
            except urllib.error.HTTPError as e:
                return self._send_json({"error": f"MacrosFirst API error {e.code}: {e.read().decode()}"}, 502)
            except (urllib.error.URLError, OSError) as e:
                reason = getattr(e, "reason", e)
                return self._send_json({"error": f"Couldn't reach MacrosFirst: {reason}"}, 502)
            return self._send_json({"ok": True, **summary})

        # Lets the browser's own file picker/drop zone (ScheduleTab) trigger
        # the same import schedule_sources_sync_loop does automatically in
        # the background — but immediately, with a real success/error result
        # to show in the UI, instead of waiting up to poll_seconds for the
        # next poll. The uploaded file is also saved into schedule_sources/
        # so it's a first-class watched source from then on: editing it later
        # and dropping it in again (or just leaving the original file there,
        # if this was uploaded from that same directory) keeps working through
        # the normal hash-based auto-reimport, no re-upload required.
        if path == "/api/schedule/import":
            try:
                body = self._read_json_body()
            except json.JSONDecodeError:
                return self._send_json({"error": "invalid JSON body"}, 400)
            if not isinstance(body, dict):
                return self._send_json({"error": "expected a JSON object with 'filename' and 'data'"}, 400)
            data = body.get("data")
            if data is None:
                return self._send_json({"error": "missing 'data'"}, 400)
            safe_name = schedule_sync.sanitize_source_filename(body.get("filename"))
            if not safe_name:
                return self._send_json(
                    {"error": "filename must contain at least one letter, digit, '.', '_' or '-'"}, 400)
            source_tag = safe_name[:-len(".json")]

            os.makedirs(SCHEDULE_SOURCES_DIR, exist_ok=True)
            dest_path = os.path.join(SCHEDULE_SOURCES_DIR, safe_name)
            save_json(dest_path, data)
            new_hash = schedule_sync.file_sha256(dest_path)

            summary = []
            try:
                def mutate(s):
                    new_schedule, lines = schedule_sync.sync_source_into_store(s, data, source_tag)
                    s["training-schedule"] = new_schedule
                    hashes = s.setdefault("schedule-source-hashes", {})
                    hashes[source_tag] = new_hash
                    summary.extend(lines)
                    return s
                result = update_store(mutate)
            except Exception as e:
                # The file is left in place either way — a broken upload is
                # still visible/fixable in schedule_sources/ rather than
                # vanishing — but the hash is intentionally NOT recorded here,
                # so a later fix to the same filename (different content, thus
                # a different hash) is picked up on the very next poll rather
                # than needing another manual upload.
                return self._send_json({"error": f"could not import {safe_name}: {e}"}, 400)

            for line in summary:
                print(f"[schedule-import] {line}")
            return self._send_json({
                "ok": True,
                "source": source_tag,
                "filename": safe_name,
                "summary": summary,
                "schedule": result["training-schedule"],
            })

        # Re-fits IronMan-mode calibration on demand (Setup -> Goal ->
        # "Recalibrate"). Writes `ironman-calibration` via update_store.
        if path == "/api/ironman/calibrate":
            try:
                calibration = run_ironman_calibration()
            except Exception as e:
                return self._send_json({"error": f"calibration failed: {e}"}, 500)
            return self._send_json({"ok": True, "calibration": calibration})

        if path == "/api/weight/day":
            date = qs.get("date", [None])[0]
            if not date or not DATE_RE.match(date):
                return self._send_json({"error": "missing or invalid date (expected YYYY-MM-DD)"}, 400)
            try:
                body = self._read_json_body()
            except json.JSONDecodeError:
                return self._send_json({"error": "invalid JSON body"}, 400)
            kg = body.get("kg") if isinstance(body, dict) else None
            if not isinstance(kg, (int, float)):
                return self._send_json({"error": "missing numeric 'kg'"}, 400)

            def mutate(s):
                weight = s.get("weight-log") or {}
                weight[date] = kg
                s["weight-log"] = weight
                return s
            update_store(mutate)
            return self._send_json({"ok": True, "date": date, "kg": kg})

        if path == "/api/weight/day/delete":
            date = qs.get("date", [None])[0]
            if not date:
                return self._send_json({"error": "missing date"}, 400)

            def mutate(s):
                weight = s.get("weight-log") or {}
                weight.pop(date, None)
                s["weight-log"] = weight
                return s
            update_store(mutate)
            return self._send_json({"ok": True, "date": date})

        self.send_response(404)
        self.end_headers()


MISSING_CONFIG_HTML = """
<h2>config.json not found or incomplete</h2>
<p>Copy <code>configs/config.example.json</code> to <code>configs/config.json</code>,
and fill in your Strava <code>client_id</code> and
<code>client_secret</code> from <a href="https://www.strava.com/settings/api">
strava.com/settings/api</a> (set Authorization Callback Domain to <code>localhost</code>),
then restart the server.</p>
"""

WRONG_HOST_LOGIN_HTML = """
<h2>Connect from this machine, not over the network</h2>
<p>This OAuth callback is tied to the domain registered with the provider
(<code>localhost</code>), so the one-time "Connect" step only works when opened
as <code>http://localhost:{port}/</code> directly on the computer running <code>server.py</code>.</p>
<p>Once you've connected it there, every other device on your network (phone, tablet, etc.)
automatically shares that same connection — they never need to do this step themselves.</p>
"""


def main():
    cfg = get_config()
    port = cfg["port"] if cfg else 8081
    if not cfg:
        print(f"⚠️  No valid config.json found in {DATA_CONFIGS_DIR}.")
        print("   Copy configs/config.example.json -> configs/config.json and fill in your Strava client_id/client_secret.")
        print(f"   The server will still start on port {port} so you can see setup instructions at /login.")

    user, pw, generated = ensure_auth_config()
    lan_ip = get_lan_ip()

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print("Fourth Discipline server running.")
    print(f"  This machine: http://localhost:{port}/")
    if lan_ip:
        print(f"  Other devices on your network: http://{lan_ip}:{port}/")
    else:
        print("  Could not detect a LAN IP — check your network connection if you need other devices to connect.")

    tls_cfg = get_tls_config()
    if tls_cfg:
        source = "from tls_hostname in config.json" if tls_cfg["pinned"] else "auto-detected"
        print(f"  Setting up HTTPS for {tls_cfg['hostname']} ({source}) …")
        # In the background: plain HTTP serves right away while the (possibly
        # slow, first-ever) cert request runs, and failures are retried.
        threading.Thread(target=https_setup_loop, args=(tls_cfg,), daemon=True).start()

    if get_macrosfirst_config():
        threading.Thread(target=macrosfirst_auto_sync_loop, daemon=True).start()
        print("  MacrosFirst auto-sync scheduled (set macrosfirst_sync_time in config.json, default 04:00).")

    threading.Thread(target=schedule_sources_sync_loop, daemon=True).start()
    n_sources = len(schedule_sync.discover_schedule_sources(SCHEDULE_SOURCES_DIR))
    print(f"  Watching schedule_sources/ for training-plan changes ({n_sources} file(s) found).")

    if generated:
        print("  🔑 Generated login credentials (saved to config.json):")
        print(f"     username: {user}")
        print(f"     password: {pw}")
        print("     Use these to log in from every device — change them any time in config.json.")
    else:
        print(f"  🔑 Login required — username: {user} (password set in config.json)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")


if __name__ == "__main__":
    main()
