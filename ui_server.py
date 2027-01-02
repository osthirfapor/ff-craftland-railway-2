"""Craftland Ultra Pro — Crash-Free High-Performance VPS & Termux Server.

Zero-dependency Python 3 server wrapping app.py, protocol.py, and constants.py.
Optimized for 1,000+ accounts with O(1) log status matching and revision-based polling.
"""

import argparse
import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
import io
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_configured_data_dir = (os.environ.get("CRAFTLAND_DATA_DIR") or "").strip()
_railway_data_dir = "/data"
if _configured_data_dir:
    DATA_DIR = _configured_data_dir
elif (os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("RAILWAY_PROJECT_ID")) \
        and os.path.isdir(_railway_data_dir) and os.access(_railway_data_dir, os.W_OK):
    # Railway volumes commonly mount at /data. Detect that mount automatically
    # so persistence works without adding another Variables entry.
    DATA_DIR = _railway_data_dir
else:
    DATA_DIR = BASE_DIR
if not _configured_data_dir:
    os.environ["CRAFTLAND_DATA_DIR"] = DATA_DIR
os.makedirs(DATA_DIR, exist_ok=True)
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
SUPABASE_TABLE = os.environ.get("SUPABASE_ACCOUNTS_TABLE", "craftland_accounts")
if bool(SUPABASE_URL) != bool(SUPABASE_SERVICE_ROLE_KEY):
    raise RuntimeError("Set both SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY, or leave both unset.")
SUPABASE_ENABLED = bool(SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY)
FIREBASE_SERVICE_ACCOUNT = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON", "")
FIREBASE_COLLECTION = os.environ.get("FIREBASE_ACCOUNTS_COLLECTION", "craftland_accounts")
FIREBASE_ENABLED = bool(FIREBASE_SERVICE_ACCOUNT)
if FIREBASE_ENABLED and SUPABASE_ENABLED:
    raise RuntimeError("Configure either Firebase or Supabase account storage, not both.")
FIRESTORE_CLIENT = None
if FIREBASE_ENABLED:
    try:
        import firebase_admin
        from firebase_admin import credentials, firestore
        _firebase_options = json.loads(FIREBASE_SERVICE_ACCOUNT)
        _firebase_app = firebase_admin.initialize_app(credentials.Certificate(_firebase_options))
        FIRESTORE_CLIENT = firestore.client(_firebase_app)
    except Exception as exc:
        raise RuntimeError(f"Firebase configuration failed: {str(exc)[:240]}") from exc
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import app as bulk_app
import constants
import protocol as game_protocol

try:
    import uvloop  # type: ignore
    HAS_UVLOOP = True
except Exception:
    HAS_UVLOOP = False

AUTH_USER = os.environ.get("CRAFTLAND_USER", "admin")
_ON_RAILWAY = bool(os.environ.get("RAILWAY_ENVIRONMENT") or os.environ.get("RAILWAY_PROJECT_ID"))
_PUBLIC_DEPLOYMENT = os.environ.get("CRAFTLAND_PUBLIC", "0") == "1"
AUTH_PASS = os.environ.get("CRAFTLAND_PASS", "")
if not AUTH_PASS:
    if _ON_RAILWAY or _PUBLIC_DEPLOYMENT:
        raise RuntimeError("Set CRAFTLAND_PASS before starting a public service.")
    AUTH_PASS = "craftland123"
ACTIVE_TOKENS: set[str] = set()
SYNC_BUILD_ID = "active-map-counts-2027-01-02-b"


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except Exception:
        return default


# ── POWERFULL tunables (env se override karo) ──────────────────────────
# Upload ke baad JWT auto-check kitne threads par chale.
JWT_CHECK_THREADS = max(1, _env_int("CRAFTLAND_JWT_THREADS", 64))
# JWT API call ka timeout (seconds) — pehle 25 tha, slow uploads ka reason.
JWT_API_TIMEOUT = max(5, _env_int("CRAFTLAND_JWT_TIMEOUT", 12))
# Opt in to the destructive auto-check explicitly. By default, uploads stay
# saved until the user chooses to run a check from the UI.
JWT_AUTOCHECK = os.environ.get("CRAFTLAND_JWT_AUTOCHECK", "0") == "1"
# Purani external JWT API (ff-jwt-api.lovable.app) taken-down ho chuki hai.
# Ab default me real Garena login protocol se JWT check hota hai (local).
# Koi naya valid API ho to CRAFTLAND_JWT_API_URL se set karo.
JWT_API_URL = os.environ.get("CRAFTLAND_JWT_API_URL", "").strip()
JWT_LOCAL_CHECK = os.environ.get("CRAFTLAND_JWT_LOCAL", "1") != "0"
# Manual JWT scan max threads.
SCAN_MAX_THREADS = max(1, _env_int("CRAFTLAND_SCAN_MAX_THREADS", 200))
UID_TOKEN_RE = re.compile(r"\b(\d{6,14})\b|\[([A-Za-z0-9]{4,12})(?:#|\])")


def detect_environment() -> str:
    if os.environ.get("TERMUX_VERSION") or os.path.exists("/data/data/com.termux"):
        return "Termux"
    if sys.platform.startswith("win"):
        return "Windows"
    if sys.platform == "darwin":
        return "macOS"
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY") or not os.environ.get("DISPLAY"):
        return "Linux VPS"
    return "Linux Desktop"


def get_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _norm_account_entry(x):
    """Ek entry (dict/str/list) ko {uid, password, ...extra} me badle. None = invalid."""
    if isinstance(x, (list, tuple)):
        if len(x) >= 2:
            uid, pwd = str(x[0]).strip(), str(x[1]).strip()
            return {"uid": uid, "password": pwd} if uid and pwd else None
        return None
    if isinstance(x, str):
        s = x.strip()
        m = re.match(r"^([^\s:|,;]+)\s*[:|,;\t]\s*(.+)$", s) or re.match(r"^([^\s]+)\s+(.+)$", s)
        if not m:
            return None
        uid, pwd = m.group(1).strip(), m.group(2).strip()
        return {"uid": uid, "password": pwd} if uid and pwd else None
    if not isinstance(x, dict):
        return None
    lc = {}
    for k, v in x.items():
        lc[re.sub(r"[^a-z0-9]", "", str(k).lower())] = v

    def pick(*keys):
        for kk in keys:
            v = lc.get(kk)
            if v is not None and str(v).strip() != "":
                return str(v).strip()
        return ""

    uid = pick("uid", "userid", "user", "loginuid", "gameuid", "id", "username", "login", "accountid")
    pwd = pick("password", "pass", "pwd", "passwd", "pin")
    if not uid or not pwd:
        return None
    out = dict(x)
    out["uid"] = uid
    out["password"] = pwd
    return out


def _supabase_request(method, query="", payload=None, headers=None):
    """Make one server-side PostgREST request using only the Railway secret."""
    if not SUPABASE_ENABLED:
        return None
    url = f"{SUPABASE_URL}/rest/v1/{SUPABASE_TABLE}"
    if query:
        url += "?" + query
    req_headers = {
        "apikey": SUPABASE_SERVICE_ROLE_KEY,
        "Accept": "application/json",
        "User-Agent": "Craftland-Control-Center/1.0",
    }
    # New Supabase secret keys (sb_secret_...) are API keys, not JWTs.
    # Sending one as a Bearer token makes PostgREST reject the request (403).
    # Legacy service_role keys are JWTs and still belong in Authorization.
    if not SUPABASE_SERVICE_ROLE_KEY.startswith("sb_secret_"):
        req_headers["Authorization"] = f"Bearer {SUPABASE_SERVICE_ROLE_KEY}"
    req_headers.update(headers or {})
    data = None if payload is None else json.dumps(payload, separators=(",", ":")).encode("utf-8")
    if data is not None:
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as response:
            body = response.read()
            return json.loads(body.decode("utf-8")) if body else None
    except urllib.error.HTTPError as exc:
        # Keep the response body so storage failures report PostgREST's actual
        # reason (bad key, missing table, or permissions) instead of only 403.
        detail = exc.read().decode("utf-8", errors="replace").strip()
        if len(detail) > 320:
            detail = detail[:320]
        raise RuntimeError(f"Supabase HTTP {exc.code}: {detail or exc.reason}") from exc


def _fallback_from_supabase_permission_error(exc):
    """Use the persistent local store when PostgREST denies table privileges."""
    global SUPABASE_ENABLED
    message = str(exc)
    if "Supabase HTTP 403" not in message or '"code":"42501"' not in message:
        return False
    SUPABASE_ENABLED = False
    return True


def _load_supabase_accounts():
    rows = []
    start = 0
    page_size = 1000
    while True:
        page = _supabase_request(
            "GET",
            urllib.parse.urlencode({"select": "account_data", "order": "uid.asc"}),
            headers={"Range-Unit": "items", "Range": f"{start}-{start + page_size - 1}"},
        ) or []
        rows.extend(row.get("account_data") for row in page if isinstance(row, dict) and isinstance(row.get("account_data"), dict))
        if len(page) < page_size:
            return rows
        start += page_size


def _upsert_supabase_accounts(accounts):
    if not SUPABASE_ENABLED or not accounts:
        return
    for start in range(0, len(accounts), 500):
        batch = accounts[start:start + 500]
        payload = [{"uid": str(a["uid"]), "account_data": a} for a in batch]
        _supabase_request(
            "POST",
            urllib.parse.urlencode({"on_conflict": "uid"}),
            payload,
            {"Prefer": "resolution=merge-duplicates,return=minimal"},
        )


def _delete_supabase_accounts(uids=None, all_rows=False):
    if not SUPABASE_ENABLED:
        return
    if all_rows:
        _supabase_request("DELETE", "uid=not.is.null", headers={"Prefer": "return=minimal"})
        return
    values = list(dict.fromkeys(str(uid) for uid in (uids or []) if uid))
    for start in range(0, len(values), 100):
        batch = values[start:start + 100]
        escaped = [json.dumps(uid, ensure_ascii=False) for uid in batch]
        query = urllib.parse.urlencode({"uid": "in.(" + ",".join(escaped) + ")"})
        _supabase_request("DELETE", query, headers={"Prefer": "return=minimal"})


def _load_firebase_accounts():
    if not FIREBASE_ENABLED or FIRESTORE_CLIENT is None:
        return []
    return [doc.to_dict() for doc in FIRESTORE_CLIENT.collection(FIREBASE_COLLECTION).stream()
            if isinstance(doc.to_dict(), dict)]


def _upsert_firebase_accounts(accounts):
    if not FIREBASE_ENABLED or not accounts:
        return
    for start in range(0, len(accounts), 400):
        batch = FIRESTORE_CLIENT.batch()
        for account in accounts[start:start + 400]:
            uid = str(account["uid"])
            if not uid or "/" in uid:
                raise RuntimeError("Firebase account UID cannot be empty or contain '/'.")
            ref = FIRESTORE_CLIENT.collection(FIREBASE_COLLECTION).document(uid)
            batch.set(ref, account, merge=True)
        batch.commit()


def _delete_firebase_accounts(uids=None, all_rows=False):
    if not FIREBASE_ENABLED or FIRESTORE_CLIENT is None:
        return
    collection = FIRESTORE_CLIENT.collection(FIREBASE_COLLECTION)
    refs = (doc.reference for doc in collection.stream()) if all_rows else (
        collection.document(str(uid)) for uid in dict.fromkeys(str(x) for x in (uids or []) if x)
    )
    batch = FIRESTORE_CLIENT.batch()
    count = 0
    for ref in refs:
        batch.delete(ref)
        count += 1
        if count == 400:
            batch.commit()
            batch = FIRESTORE_CLIENT.batch()
            count = 0
    if count:
        batch.commit()


def normalize_account_entries(body):
    """Bulk upload ke saare common JSON shapes ko entries list me badle:
    [..] array, {accounts/data/users/...:[..]} wrapper, {uid:password} map,
    {uid:{password:..}} map, single {uid,password} object, 'uid:pass' strings."""
    arr = None
    if isinstance(body, list):
        arr = body
    elif isinstance(body, dict):
        wrap = None
        for k, v in body.items():
            if str(k).lower() in ("accounts", "data", "users", "items", "list", "records", "results", "fleet", "ids") and isinstance(v, list):
                wrap = v
                break
        if wrap is not None:
            arr = wrap
        elif _norm_account_entry(body):
            arr = [body]
        else:
            vals = list(body.values())
            if vals and all(isinstance(v, str) for v in vals):
                arr = [{"uid": str(k), "password": v} for k, v in body.items()]
            elif vals and all(isinstance(v, dict) for v in vals):
                arr = [dict({"uid": str(k)}, **v) for k, v in body.items()]
            else:
                arr = [body]
    else:
        return body  # invalid shape — caller 400 dega
    out = []
    for x in arr or []:
        e = _norm_account_entry(x)
        if e:
            out.append(e)
    return out


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 256

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class LogCapture(io.TextIOBase):
    def __init__(self, orig_stream, controller):
        self.orig = orig_stream
        self.controller = controller
        self._buf = ""
        self._lock = threading.Lock()

    def write(self, s):
        if self.orig:
            try:
                self.orig.write(s)
            except Exception:
                pass
        with self._lock:
            self._buf += s
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                line = line.rstrip("\r")
                if line.strip():
                    self.controller.push_log(line)
        return len(s)

    def flush(self):
        if self.orig:
            try:
                self.orig.flush()
            except Exception:
                pass


class LauncherController:
    def __init__(self):
        self.lock = threading.RLock()
        self.logs = deque(maxlen=1500)
        self.log_seq = 0
        self.accounts_rev = 1
        self.running = False
        self.started_at = None
        self.map_code = "#FREEFIRE58AE288D9791AED7096EEF7F8F714C8FQ905"
        self.map_queue = []
        self.map_index = 0
        self.map_loop = True
        self.map_account_counts = self._load_map_account_counts()
        self.map_used_uids = self._load_map_used_uids()
        self._last_map_counts_save = 0.0
        self._last_map_used_save = 0.0
        self.map_stats = {}
        self._uid_active_map = {}
        self._uid_retry_counts = {}
        self.map_accounts_done = 0
        self.map_accounts_total = 0
        self.likes_at_start = 0
        self._stop_requested = False
        self.rejoin_delay = 3.0
        self.max_matches = 5000
        self.lifetime = float(constants.MATCH_LIFETIME)
        self.accounts = []
        self.uid_index = {}
        self.tail_index = {}
        self.major_login_fails = {}
        self.blacklist_scan = {"running": False, "checked": 0, "total": 0, "found": 0, "deleted": 0, "done": False, "error": None, "threads": 10, "errors": 0}
        self.account_tasks = {}
        # Upload merge serialize (parallel chunks ek saath aayen to bhi
        # ek ke baad ek merge ho — data loss nahi).
        self._upload_lock = threading.Lock()
        # Single JWT auto-check queue + manager (har upload pe alag thread
        # nahi; pool hi 64 threads par chalta hai).
        self._jwt_cond = threading.Condition(threading.Lock())
        self._jwt_queue = []
        self._jwt_pending = set()
        self._jwt_alive = False
        self._jwt_done_count = 0
        self._jwt_bad_total = 0
        self.accounts_path = os.path.join(DATA_DIR, "accounts.json")
        self.banned_path = os.path.join(DATA_DIR, "banned_uids.json")
        self.banned_uids = self._load_banned_uids()
        self.state = None
        self.loop = None
        self.task = None
        self.thread = None
        self.raw_match_start = None
        self.extra_tasks = set()
        self.last_error = None
        self.env_name = detect_environment()
        self._load_default_accounts()

    def _load_banned_uids(self):
        try:
            p = os.path.join(DATA_DIR, "banned_uids.json")
            if os.path.exists(p):
                with open(p, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    data = data.get("banned_guest_uids", [])
                return set(str(x) for x in data)
        except Exception:
            pass
        return set()

    def _load_map_account_counts(self):
        path = os.path.join(DATA_DIR, "map_account_counts.json")
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return {str(k): max(0, int(v)) for k, v in data.items()}
        except (OSError, ValueError, TypeError):
            pass
        return {}

    def _load_map_used_uids(self):
        path = os.path.join(DATA_DIR, "map_used_uids.json")
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return {str(k).lstrip("#").strip().upper(): set(str(u) for u in v) for k, v in data.items() if isinstance(v, list)}
        except (OSError, ValueError, TypeError):
            pass
        return {}

    def _save_map_used_uids(self, force=True):
        with self.lock:
            now = time.monotonic()
            if not force and now - self._last_map_used_save < 3.0:
                return
            self._last_map_used_save = now
            try:
                path = os.path.join(DATA_DIR, "map_used_uids.json")
                tmp = path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump({k: sorted(v) for k, v in self.map_used_uids.items()}, f)
                os.replace(tmp, path)
            except OSError:
                pass

    def _record_map_accounts(self, map_code, count=1, save=True):
        code = str(map_code or "").lstrip("#").strip().upper()
        if not code or count <= 0:
            return
        with self.lock:
            self.map_account_counts[code] = self.map_account_counts.get(code, 0) + int(count)
            now = time.monotonic()
            if not save and now - self._last_map_counts_save < 2.0:
                return
            self._last_map_counts_save = now
            try:
                path = os.path.join(DATA_DIR, "map_account_counts.json")
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(self.map_account_counts, f, indent=2)
            except OSError:
                pass

    def _save_map_account_counts(self):
        with self.lock:
            self._last_map_counts_save = time.monotonic()
            try:
                path = os.path.join(DATA_DIR, "map_account_counts.json")
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(self.map_account_counts, f, indent=2)
            except OSError:
                pass

    def _save_banned_uids(self):
        try:
            with open(self.banned_path, "w", encoding="utf-8") as f:
                json.dump(sorted(self.banned_uids), f, indent=2)
        except Exception:
            pass

    def _mark_banned(self, uids):
        new = [u for u in uids if u not in self.banned_uids]
        if new:
            self.banned_uids.update(new)
            self._save_banned_uids()
        return new

    def _rebuild_indices(self):
        self.uid_index = {}
        self.tail_index = {}
        for acc in self.accounts:
            uid = acc["uid"]
            self.uid_index[uid] = acc
            if len(uid) >= 4:
                self.tail_index[uid[-4:]] = acc
        self.accounts_rev += 1

    def _load_default_accounts(self):
        try:
            remote_loaded = []
            remote_ok = False
            if FIREBASE_ENABLED:
                try:
                    remote_loaded = _load_firebase_accounts()
                    remote_ok = True
                    self.push_log(f"[+] Firebase Firestore account store connected · loaded {len(remote_loaded)} accounts")
                except Exception as exc:
                    self.push_log(f"[!] Firebase load failed; checking local backup: {str(exc)[:160]}")
            elif SUPABASE_ENABLED:
                try:
                    remote_loaded = _load_supabase_accounts()
                    remote_ok = True
                    self.push_log(f"[+] Supabase account store connected · loaded {len(remote_loaded)} accounts")
                except RuntimeError as exc:
                    _fallback_from_supabase_permission_error(exc)
                    self.push_log(f"[!] Supabase load failed; checking local backup: {str(exc)[:160]}")

            try:
                local_loaded = bulk_app.load_accounts(self.accounts_path) if os.path.exists(self.accounts_path) else []
            except Exception as exc:
                local_loaded = []
                self.push_log(f"[!] Local account backup could not be read: {str(exc)[:160]}")

            # A deployment can have a partially populated DB and a fuller
            # accounts.json snapshot. Merge by UID so one DB row cannot hide
            # the rest of the saved accounts. Remote values win duplicates.
            merged_by_uid = {}
            remote_uids = set()
            for source, is_remote in ((remote_loaded, True), (local_loaded, False)):
                for item in source:
                    normalized = _norm_account_entry(item)
                    if not normalized or normalized["uid"] in self.banned_uids:
                        continue
                    uid = normalized["uid"]
                    if uid not in merged_by_uid:
                        row = dict(item) if isinstance(item, dict) else {}
                        row.update(normalized)
                        merged_by_uid[uid] = row
                    if is_remote:
                        remote_uids.add(uid)
            loaded = list(merged_by_uid.values())

            # Restore local-only accounts to the configured durable store.
            missing_remote = [a for a in loaded if a["uid"] not in remote_uids]
            if remote_ok and missing_remote:
                try:
                    if FIREBASE_ENABLED:
                        _upsert_firebase_accounts(missing_remote)
                    elif SUPABASE_ENABLED:
                        _upsert_supabase_accounts(missing_remote)
                    self.push_log(f"[+] Restored {len(missing_remote)} local-only accounts to the remote store")
                except Exception as exc:
                    self.push_log(f"[!] Remote account restore failed; local backup kept: {str(exc)[:160]}")

            # Keep a complete local snapshot as a recovery copy as well.
            try:
                os.makedirs(os.path.dirname(self.accounts_path) or BASE_DIR, exist_ok=True)
                tmp_path = self.accounts_path + ".tmp"
                with open(tmp_path, "w", encoding="utf-8") as f:
                    json.dump(loaded, f, separators=(",", ":"))
                os.replace(tmp_path, self.accounts_path)
            except OSError as exc:
                self.push_log(f"[!] Local account backup could not be updated: {str(exc)[:160]}")

            if loaded:
                self.accounts = [
                    {
                        "uid": a["uid"],
                        "password": a["password"],
                        "ingame_name": a.get("ingame_name", ""),
                        "ingame_uid": a.get("ingame_uid", ""),
                        "honour_score": a.get("honour_score"),
                        "region": a.get("region", ""),
                        "game_uid": a.get("game_uid", ""),
                        "account_id": a.get("account_id", ""),
                        "nickname": a.get("nickname", ""),
                        "status": "available",
                        "joined": 0,
                    }
                    for a in loaded
                ]
                self._rebuild_indices()
        except Exception as exc:
            self.accounts = []
            self.push_log(f"[-] Account storage load failed: {str(exc)[:180]}")

    def push_log(self, raw_line: str):
        level = "info"
        if "[+]" in raw_line:
            level = "ok"
        elif "[!]" in raw_line:
            level = "warn"
        elif "[-]" in raw_line:
            level = "err"
        elif raw_line.startswith("====") or "PHASE" in raw_line:
            level = "hdr"

        lower = raw_line.lower()
        _pending_persist = False
        with self.lock:
            self.log_seq += 1
            self.logs.append({
                "id": self.log_seq,
                "ts": time.strftime("%H:%M:%S"),
                "level": level,
                "text": raw_line,
            })
            # O(1) account lookup via regex match
            matched_acc = None
            matched_exact = False
            for m in UID_TOKEN_RE.finditer(raw_line):
                tok = m.group(1) or m.group(2)
                if tok in self.uid_index:
                    matched_acc = self.uid_index[tok]
                    matched_exact = True
                    break
                if len(tok) >= 4 and tok[-4:] in self.tail_index:
                    matched_acc = self.tail_index[tok[-4:]]
                    break

            if matched_acc is not None:
                _deleted = False
                # RULE: jis ID me MajorLogin failed aaye use DIRECT DELETE
                # (list + file se, bot task dead_uids se band).
                if matched_exact and "MAJOR_LOGIN_FAILED" in raw_line:
                    _uid = matched_acc["uid"]
                    # 3 baar lagatar MajorLogin fail (beech me JOINED success par
                    # count reset hota hai — neeche dekho) — tabhi permanent ban:
                    # pool + file se delete, banned_uids.json me save, aur future
                    # adds par direct SKIP (count nahi hoga).
                    self.major_login_fails[_uid] = self.major_login_fails.get(_uid, 0) + 1
                    if self.major_login_fails[_uid] >= 3:
                        if self.state is not None:
                            try:
                                self.state.dead_uids.add(_uid)
                            except Exception:
                                pass
                        self.accounts = [a for a in self.accounts if a["uid"] != _uid]
                        self._rebuild_indices()
                        # accounts.json rewrite lock ke BAHAR hoga (neeche) —
                        # andar file IO rakhne se status/UI atak jata tha.
                        _pending_persist = True
                        self.major_login_fails.pop(_uid, None)
                        self._mark_banned([_uid])
                        _deleted = True
                        matched_acc = None
                if not _deleted and matched_acc is not None:
                    prev_status = matched_acc["status"]
                    # Sirf asli ban phrases — bare "ban"/"403" substring numbers
                    # (match_id, orderId) me bhi aata tha aur galat BANNED hota tha.
                    if any(k in lower for k in ("banned", "suspended", "account blocked", "blocked account")):
                        matched_acc["status"] = "banned"
                    elif "not joined" in lower or "session ends" in lower:
                        if matched_acc["status"] != "banned":
                            matched_acc["status"] = "off"
                    elif "joined" in lower or "udp" in lower or "ping" in lower:
                        # Sirf asli JOINED lines par count badhao (header wali
                        # summary "joined" se pehle galat count hota tha).
                        if "JOINED" in raw_line:
                            matched_acc["joined"] += 1
                            self.major_login_fails.pop(matched_acc["uid"], None)
                        matched_acc["status"] = "in_match"
                    elif any(k in lower for k in ("disconnect", "stopped", "timeout", "failed", "match finished")):
                        if matched_acc["status"] != "banned":
                            matched_acc["status"] = "off"
                    if matched_acc["status"] != prev_status:
                        self.accounts_rev += 1

        if _pending_persist:
            try:
                with self.lock:
                    _snapshot = [dict(a) for a in self.accounts]
                _remaining = []
                for a in _snapshot:
                    _row = {"uid": a["uid"], "password": a["password"]}
                    for _k in ("ingame_name", "ingame_uid", "region", "game_uid", "account_id", "nickname"):
                        if a.get(_k):
                            _row[_k] = a[_k]
                    if a.get("honour_score") is not None:
                        _row["honour_score"] = a["honour_score"]
                    _remaining.append(_row)
                _tmp = self.accounts_path + ".tmp"
                with open(_tmp, "w", encoding="utf-8") as _f:
                    json.dump(_remaining, _f, indent=2)
                os.replace(_tmp, self.accounts_path)
            except Exception:
                pass
            try:
                _delete_firebase_accounts([_uid])
                _delete_supabase_accounts([_uid])
            except Exception as exc:
                self.push_log(f"[-] Supabase delete sync failed: {str(exc)[:160]}")

    def purge_banned_accounts(self):
        """Pool se saare banned-status wale + banned_uids.json wale IDs hatao
        (memory + file dono se). Return count."""
        with self.lock:
            banned_now = {str(a["uid"]) for a in self.accounts if a.get("status") == "banned"}
            in_list = banned_now | set(self.banned_uids)
            removed = [a for a in self.accounts if str(a["uid"]) in in_list]
            if not removed:
                return 0
            self.accounts = [a for a in self.accounts if str(a["uid"]) not in in_list]
            self._rebuild_indices()
            try:
                remaining = []
                for a in self.accounts:
                    row = {"uid": a["uid"], "password": a["password"]}
                    for _k in ("ingame_name", "ingame_uid", "region", "game_uid", "account_id", "nickname"):
                        if a.get(_k):
                            row[_k] = a[_k]
                    if a.get("honour_score") is not None:
                        row["honour_score"] = a["honour_score"]
                    remaining.append(row)
                with open(self.accounts_path, "w", encoding="utf-8") as f:
                    json.dump(remaining, f, indent=2)
            except Exception:
                pass
            try:
                _delete_firebase_accounts([a["uid"] for a in removed])
                _delete_supabase_accounts([a["uid"] for a in removed])
            except Exception as exc:
                self.push_log(f"[-] Supabase banned purge sync failed: {str(exc)[:160]}")
            self._mark_banned([str(a["uid"]) for a in removed])
            if self.state is not None:
                try:
                    self.state.dead_uids.update(str(a["uid"]) for a in removed)
                except Exception:
                    pass
        self.push_log(f"[i] Banned purge: {len(removed)} IDs pool+file se hata diye")
        return len(removed)

    def get_logs(self, since: int = 0):
        with self.lock:
            items = [x for x in self.logs if x["id"] > since]
            if len(items) > 150:
                items = items[-150:]
            return {"logs": items, "next": self.log_seq}

    def set_accounts(self, entries: list[dict]):
        # Parallel upload chunks ko serialize karo — warna do chunk ek saath
        # padh kar ek dusre ka added data overwrite kar dete hain.
        with self._upload_lock:
            return self._set_accounts_locked(entries)

    def _set_accounts_locked(self, entries: list[dict]):
        # MERGE mode: nayi file upload karne par purani IDs NAHI hattengi.
        # Jo UID pehle se hai (same UID+PASS ya alag pass) wo skip hoga,
        # sirf naye UID add honge — jitna add karoge utna badhega.
        with self.lock:
            existing = [dict(a) for a in self.accounts]
        seen_uids = set()
        merged = []
        for a in existing:
            uid = str(a.get("uid") or "").strip()
            if not uid or uid in seen_uids:
                continue
            seen_uids.add(uid)
            if not a.get("password"):
                continue
            row = {"uid": uid, "password": a["password"]}
            for _k in ("ingame_name", "ingame_uid", "region", "game_uid", "account_id", "nickname"):
                if a.get(_k):
                    row[_k] = a[_k]
            if a.get("honour_score") is not None:
                row["honour_score"] = a["honour_score"]
            merged.append(row)

        added = 0
        skipped = 0
        skipped_banned = 0
        added_uids = []
        added_rows = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            uid = str(
                entry.get("uid")
                or entry.get("user")
                or entry.get("login_uid")
                or entry.get("game_uid")
                or ""
            ).strip()
            pwd = str(entry.get("password") or entry.get("pass") or "").strip()
            if not uid or not pwd:
                continue
            if uid in seen_uids:
                skipped += 1
                continue  # duplicate UID -> skip, purani entry rahegi
            if uid in self.banned_uids:
                skipped_banned += 1
                continue  # SKIP BAN ACCOUNT — pehle ban/blacklist par delete hua tha
            seen_uids.add(uid)
            row = {"uid": uid, "password": pwd}
            for _k in ("ingame_name", "ingame_uid", "region", "game_uid", "account_id", "nickname"):
                if entry.get(_k):
                    row[_k] = str(entry[_k]).strip()
            if entry.get("honour_score") is not None:
                try:
                    row["honour_score"] = int(entry["honour_score"])
                except Exception:
                    pass
            if not row.get("ingame_uid") and row.get("game_uid"):
                row["ingame_uid"] = row["game_uid"]
            elif not row.get("ingame_uid") and row.get("account_id"):
                row["ingame_uid"] = row["account_id"]
            if not row.get("ingame_name") and row.get("nickname"):
                row["ingame_name"] = row["nickname"]
            merged.append(row)
            added += 1
            added_uids.append(uid)
            added_rows.append(row)

        # Keep Supabase as the primary store. On a table-privilege denial,
        # switch to the persistent local file store so upload chunks can finish.
        try:
            _upsert_firebase_accounts(added_rows)
            _upsert_supabase_accounts(added_rows)
        except RuntimeError as exc:
            if not _fallback_from_supabase_permission_error(exc):
                raise
            self.push_log("[!] Supabase table permission denied; saving this upload to the local account file. Mount Railway Volume at /data and set CRAFTLAND_DATA_DIR=/data for persistence.")

        # Compact + atomic write: indent=2 se file 2x badi hoti thi aur
        # har chunk pe poora rewrite UI/disk dono ko slow karta tha.
        _tmp = self.accounts_path + ".tmp"
        with open(_tmp, "w", encoding="utf-8") as f:
            json.dump(merged, f, separators=(",", ":"))
        os.replace(_tmp, self.accounts_path)
        old_by_uid = {a["uid"]: a for a in existing}
        with self.lock:
            new_accounts = []
            for a in merged:
                old = old_by_uid.get(a["uid"])
                new_accounts.append({
                    "uid": a["uid"],
                    "password": a["password"],
                    "ingame_name": a.get("ingame_name", ""),
                    "ingame_uid": a.get("ingame_uid", ""),
                    "honour_score": a.get("honour_score"),
                    "region": a.get("region", ""),
                    "game_uid": a.get("game_uid", ""),
                    "account_id": a.get("account_id", ""),
                    "nickname": a.get("nickname", ""),
                    # Accounts added mid-run are not in the active run's task
                    # set. Keep them available until a real join callback.
                    "status": old["status"] if old else "available",
                    "joined": old["joined"] if old else 0,
                })
            self.accounts = new_accounts
            self._rebuild_indices()

        for _u in added_uids:
            self.major_login_fails.pop(_u, None)

        if skipped_banned:
            self.push_log(f"[!] SKIP BAN ACCOUNT: {skipped_banned} banned accounts skip kiye (wapas add nahi honge)")

        # Run ke beech me nayi IDs add huin to unke bot tasks abhi chala do
        # (restart ki zarurat nahi) aur in-game slots badha do.
        if added_uids and self.running and self.loop is not None \
                and self.raw_match_start is not None and self.state is not None:
            with self.lock:
                pos = {a["uid"]: i for i, a in enumerate(self.accounts, 1)}
                spawn_list = [(pos[u], len(self.accounts),
                               {"uid": u, "password": self.uid_index[u]["password"]})
                              for u in added_uids if u in self.uid_index]
            if spawn_list:
                self.state.max += len(spawn_list)
                _loop = self.loop
                _raw = self.raw_match_start
                _st = self.state
                _delay = self.rejoin_delay
                _life = self.lifetime
                _map = self.map_code

                def _spawn(items=spawn_list, raw_ref=_raw, st_ref=_st,
                           dly=_delay, lf=_life, mcode=_map):
                    for _idx, _tot, _acc in items:
                        _t = asyncio.create_task(bulk_app.run_account(
                            idx=_idx, total=_tot, uid=_acc["uid"],
                            pwd=_acc["password"], raw_match_start=raw_ref,
                            rejoin_delay=dly, state=st_ref, lifetime=lf,
                            map_code=mcode))
                        self.extra_tasks.add(_t)
                        self.account_tasks[_acc["uid"]] = _t
                        _t.add_done_callback(lambda done, _u=_acc["uid"]: (self.extra_tasks.discard(done), self.account_tasks.pop(_u, None)))

                try:
                    _loop.call_soon_threadsafe(_spawn)
                except Exception:
                    pass
        # Upload ke baad naye accounts ka JWT auto-check (single queue,
        # 64 threads) — token dene wale rahenge, na dene wale delete + SKIP.
        if added_uids:
            self._queue_jwt_check(added_uids)
        return {"added": added, "skipped": skipped, "skipped_banned": skipped_banned, "total": len(merged)}

    @staticmethod
    def _is_jwt_string(tok):
        return (isinstance(tok, str) and tok.startswith("eyJ")
                and tok.count(".") == 2 and len(tok) > 100)

    def _jwt_remote_ok(self, uid, pwd):
        """Optional custom JWT API (CRAFTLAND_JWT_API_URL). Fail-safe:
        True sirf asli JWT par, False sirf explicit invalid-credential par,
        baaki sab (HTML/JSON error/429/5xx/network) = None (account rakho)."""
        url = JWT_API_URL + ("&" if "?" in JWT_API_URL else "?") + urllib.parse.urlencode(
            {"uid": str(uid), "password": str(pwd)})
        for attempt in range(2):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=JWT_API_TIMEOUT) as r:
                    body = r.read().decode("utf-8", errors="ignore")
                    if r.status != 200:
                        return None
                try:
                    j = json.loads(body)
                except Exception:
                    # HTML/plain text kabhi bhi "bad account" nahi — silent None
                    return None
                if not isinstance(j, dict):
                    return None
                for _k in ("token", "jwt", "access_token", "accessToken"):
                    if self._is_jwt_string(j.get(_k)):
                        return True
                if j.get("success") is True and not j.get("error"):
                    # success=true par bhi asli JWT field na ho to ambiguous
                    return True if self._is_jwt_string(j.get("data")) else None
                if j.get("success") is False or j.get("error"):
                    _msg = f"{j.get('error', '')} {j.get('message', '')} {j.get('code', '')} {body[:200]}"
                    if any(x in _msg for x in ("NO_TOKEN_IN_RESPONSE", "TOKEN_GRANT_FAILED")):
                        return False
                    if game_protocol.is_auth_reject(_msg):
                        return False
                return None
            except urllib.error.HTTPError as e:
                _body = ""
                try:
                    _body = e.read().decode("utf-8", errors="ignore")
                except Exception:
                    pass
                _msg = ""
                try:
                    _j = json.loads(_body)
                    if isinstance(_j, dict):
                        _msg = f"{_j.get('error', '')} {_j.get('message', '')} {_j.get('code', '')}"
                        if _msg.strip() in ("NO_TOKEN_IN_RESPONSE", "TOKEN_GRANT_FAILED"):
                            return False
                except Exception:
                    _msg = ""
                if e.code in (400, 401, 403) and game_protocol.is_auth_reject(_msg):
                    return False
                if e.code in (429, 500, 502, 503, 504) or e.code == 408:
                    if attempt == 0:
                        time.sleep(2)
                    continue
                return None
            except Exception:
                if attempt == 0:
                    time.sleep(1)
                continue
        return None

    def _jwt_api_ok(self, uid, pwd):
        """Tri-state account validity check:
        True  = real JWT mila (account valid)
        False = Garena ne uid/password PAKKA invalid bola (sirf tab delete)
        None  = network/proxy/429/5xx/HTML/parse — kuch delete mat karo

        Primary: local real Garena login (protocol.jwt_check).
        Optional: custom remote API via CRAFTLAND_JWT_API_URL.
        Purani dead API (ff-jwt-api.lovable.app) ab use nahi hoti.
        """
        uid, pwd = str(uid), str(pwd)
        if JWT_LOCAL_CHECK:
            try:
                st, _detail = game_protocol.jwt_check(uid, pwd)
            except Exception:
                st = "unknown"
            if st == "ok":
                return True
            if st == "bad":
                return False
            if not JWT_API_URL:
                return None
        if JWT_API_URL:
            return self._jwt_remote_ok(uid, pwd)
        return None

    def _delete_bad_uids(self, uids):
        """Token na dene wale accounts: dead_uids + permanent banned list me
        daalo (future adds par SKIP), phir pool+file se purge karo."""
        bad = [str(u) for u in (uids or []) if u]
        if not bad:
            return 0
        with self.lock:
            if self.state is not None:
                try:
                    self.state.dead_uids.update(bad)
                except Exception:
                    pass
            self._mark_banned(bad)
        return self.purge_banned_accounts()

    def _queue_jwt_check(self, uids):
        """Naye accounts ko single JWT queue me daalo. Manager unhe
        JWT_CHECK_THREADS (default 64) parallel threads par check karta hai."""
        if not JWT_AUTOCHECK:
            return
        with self.lock:
            todo = []
            for u in (uids or []):
                u = str(u)
                if u in self._jwt_pending:
                    continue
                acc = self.uid_index.get(u)
                if not acc:
                    continue
                self._jwt_pending.add(u)
                todo.append((u, acc["password"]))
        if not todo:
            return
        self.push_log(f"[i] JWT auto-check queue: +{len(todo)} accounts (parallel threads={JWT_CHECK_THREADS})")
        with self._jwt_cond:
            self._jwt_queue.extend(todo)
            if not self._jwt_alive:
                self._jwt_alive = True
                threading.Thread(target=self._jwt_manager_loop, daemon=True).start()
            else:
                self._jwt_cond.notify()

    def _jwt_manager_loop(self):
        """Ek hi background manager — queue khali na ho tab tak batches
        uthata hai aur JWT_CHECK_THREADS pool par check karta hai."""
        try:
            while True:
                with self._jwt_cond:
                    while not self._jwt_queue:
                        if not self._jwt_cond.wait(timeout=3.0):
                            if not self._jwt_queue:
                                self._jwt_alive = False
                                return
                    batch = self._jwt_queue
                    self._jwt_queue = []
                try:
                    bad = []
                    done = 0
                    with ThreadPoolExecutor(max_workers=JWT_CHECK_THREADS, thread_name_prefix="jwt") as ex:
                        futs = {ex.submit(self._jwt_api_ok, u, p): u for u, p in batch}
                        for fut in as_completed(futs):
                            try:
                                _r = fut.result()
                            except Exception:
                                _r = None
                            if _r is False:
                                bad.append(futs[fut])
                            done += 1
                            if done and done % 100 == 0:
                                self.push_log(f"[i] JWT auto-check: {done}/{len(batch)} checked · bad {len(bad)}")
                    with self.lock:
                        for u, _p in batch:
                            self._jwt_pending.discard(u)
                        self._jwt_done_count += done
                        self._jwt_bad_total += len(bad)
                        _total_done = self._jwt_done_count
                        _total_bad = self._jwt_bad_total
                    if bad:
                        self._delete_bad_uids(bad)
                        self.push_log(f"[!] JWT auto-check: token na dene wale {len(bad)} accounts delete (total bad {_total_bad}, future me SKIP)")
                    else:
                        self.push_log(f"[+] JWT auto-check batch done: {done}/{len(batch)} OK · total checked {_total_done} · bad {_total_bad}")
                except Exception as exc:
                    self.push_log(f"[-] JWT auto-check batch error: {str(exc)[:140]}")
                    time.sleep(1.0)
        except Exception as exc:
            self.push_log(f"[-] JWT auto-check manager error: {str(exc)[:140]}")
        finally:
            _restart = False
            with self._jwt_cond:
                self._jwt_alive = False
                if self._jwt_queue:
                    self._jwt_alive = True
                    _restart = True
            if _restart:
                threading.Thread(target=self._jwt_manager_loop, daemon=True).start()

    def _jwt_validate_background(self, uids):
        # purana naam — ab queue manager ko forward karta hai.
        self._queue_jwt_check(uids)

    def start_blacklist_scan(self, threads=10):
        try:
            threads = int(threads)
        except Exception:
            threads = 10
        threads = max(1, min(SCAN_MAX_THREADS, threads))
        with self.lock:
            if self.blacklist_scan.get("running"):
                return False, "JWT check pehle se chal raha hai"
            targets = []
            for a in self.accounts:
                if a.get("uid") and a.get("password"):
                    targets.append((a["uid"], a["password"]))
            self.blacklist_scan = {"running": True, "checked": 0, "total": len(targets), "found": 0, "deleted": 0, "done": False, "error": None, "threads": threads, "errors": 0}
        if not targets:
            with self.lock:
                self.blacklist_scan.update({"running": False, "done": True})
            return False, "Pool me koi account nahi hai JWT check ke liye"
        threading.Thread(target=self._blacklist_scan_worker, args=(targets, threads), daemon=True).start()
        return True, f"JWT check started ({len(targets)} accounts uid+password API par, {threads} threads) — token na dene wale DELETE honge"

    def _blacklist_scan_worker(self, targets, threads=10):
        self.push_log(f"[i] JWT CHECK started: {len(targets)} accounts (uid+password API), {threads} threads — token nahi mila to DELETE")
        found_uids = []
        try:
            with ThreadPoolExecutor(max_workers=threads) as ex:
                futs = {ex.submit(self._jwt_api_ok, u, p): u for u, p in targets}
                for fut in as_completed(futs):
                    u = futs[fut]
                    try:
                        _r = fut.result()
                    except Exception:
                        _r = None
                    if _r is False:
                        found_uids.append(u)
                        with self.lock:
                            self.blacklist_scan["found"] = len(found_uids)
                    elif _r is None:
                        with self.lock:
                            self.blacklist_scan["errors"] = self.blacklist_scan.get("errors", 0) + 1
                    with self.lock:
                        self.blacklist_scan["checked"] += 1
        except Exception as exc:
            with self.lock:
                self.blacklist_scan["error"] = str(exc)[:120]
        deleted = self._delete_bad_uids(found_uids) if found_uids else 0
        with self.lock:
            self.blacklist_scan.update({"running": False, "done": True, "deleted": deleted, "found": len(found_uids)})
        self.push_log(f"[+] JWT CHECK done: checked {len(targets)} · pakka-invalid {len(found_uids)} · deleted {deleted} · safe-errors {self.blacklist_scan.get('errors', 0)} (network/429 par kuch delete nahi)")

    def start_account(self, uid, cfg=None):
        uid = str(uid or "").strip()
        with self.lock:
            acc = self.uid_index.get(uid)
            if acc is None:
                return False, "Ye ID list me nahi hai"
            if acc.get("status") == "banned":
                return False, "Ye ID banned hai — nahi chalegi"
            existing = self.account_tasks.get(uid)
            if existing is not None and not existing.done():
                return False, "Ye ID pehle se game me hai"
            running = self.running
            loop = self.loop
            raw = self.raw_match_start
            state = self.state
            pwd = acc["password"]
            idx = next((i for i, a in enumerate(self.accounts, 1) if a["uid"] == uid), len(self.accounts))
            tot = len(self.accounts)
        if not running:
            cfg2 = dict(cfg or {})
            cfg2["selected_uids"] = [uid]
            return self.start(cfg2)
        if loop is None or raw is None or state is None:
            return False, "Launcher taiyaar nahi hai — pehle START MATCH dabao"
        try:
            state.max += 1
        except Exception:
            pass
        with self.lock:
            if uid in self.uid_index:
                self.uid_index[uid]["status"] = "in_match"
                self.accounts_rev += 1

        def _spawn_one():
            t = asyncio.create_task(bulk_app.run_account(
                idx=idx, total=tot, uid=uid, pwd=pwd,
                raw_match_start=raw, rejoin_delay=self.rejoin_delay,
                state=state, lifetime=self.lifetime,
                map_code=self.map_code))
            self.account_tasks[uid] = t
            t.add_done_callback(lambda done: self.account_tasks.pop(uid, None))

        try:
            loop.call_soon_threadsafe(_spawn_one)
        except Exception as e:
            return False, f"Start nahi hua: {e}"
        return True, f"{uid} START ho rahi hai"

    def stop_account(self, uid):
        uid = str(uid or "").strip()
        with self.lock:
            acc = self.uid_index.get(uid)
            if acc is None:
                return False, "Ye ID list me nahi hai"
            task = self.account_tasks.get(uid)
            loop = self.loop
        if task is None or task.done():
            return False, "Ye ID abhi chal nahi rahi"
        if loop is None or loop.is_closed():
            return False, "Launcher band hai"
        try:
            loop.call_soon_threadsafe(task.cancel)
        except Exception as e:
            return False, f"Stop nahi hua: {e}"
        with self.lock:
            if uid in self.uid_index:
                self.uid_index[uid]["status"] = "available"
                self.accounts_rev += 1
        return True, f"{uid} END ho rahi hai"

    def clear_all_accounts(self):
        with self.lock:
            uids = [a["uid"] for a in self.accounts]
        if self.state is not None:
            try:
                self.state.dead_uids.update(uids)
            except Exception:
                pass
        with self.lock:
            self.accounts = []
            self._rebuild_indices()
            try:
                with open(self.accounts_path, "w", encoding="utf-8") as _f:
                    json.dump([], _f)
            except Exception:
                pass
        try:
            _delete_firebase_accounts(all_rows=True)
            _delete_supabase_accounts(all_rows=True)
        except Exception as exc:
            self.push_log(f"[-] Supabase delete-all sync failed: {str(exc)[:160]}")
        self.push_log("[!] DELETE ALL: saari IDs hata di gayin")
        return len(uids)

    def maps_payload(self):
        prog = {}
        prog_path = os.path.join(BASE_DIR, "maps_progress.json")
        try:
            if os.path.exists(prog_path):
                with open(prog_path, encoding="utf-8-sig") as f:
                    prog = json.load(f)
        except Exception:
            prog = {}
        maps = prog.get("maps") or list(MAPS_FALLBACK)
        per_uid = prog.get("per_uid_success") or {}
        completed = int(prog.get("completed_maps") or 0)
        with self.lock:
            accs = [dict(a) for a in self.accounts]
        acc_map = {a["uid"]: a for a in accs}
        bots = []
        for uid in set(per_uid.keys()) | set(acc_map.keys()):
            arr = per_uid.get(uid) or []
            a = acc_map.get(uid) or {}
            bots.append({
                "uid": uid,
                "name": a.get("ingame_name") or a.get("nickname") or "",
                "game_uid": a.get("ingame_uid") or a.get("game_uid") or a.get("account_id") or "",
                "success": sum(1 for x in arr if x),
                "total_maps": len(maps),
                "results": list(arr),
                "qualified": bool(maps) and len(arr) >= len(maps) and all(arr[:len(maps)]),
            })
        bots.sort(key=lambda b: (not b["qualified"], -b["success"], b["name"] or b["uid"]))
        per_map = [sum(1 for arr in per_uid.values() if i < len(arr) and arr[i]) for i in range(len(maps))]
        st = self.get_status()
        return {
            "maps": maps,
            "completed_maps": completed,
            "total_bots": len(bots),
            "qualified_count": sum(1 for b in bots if b["qualified"]),
            "per_map": per_map,
            "bots": bots,
            "main_status": {
                "running": st.get("running"), "joined": st.get("joined"),
                "pending": st.get("pending"), "total": st.get("account_count"),
                "map_code": st.get("map_code"), "counts": st.get("id_counts"),
            },
            "runner_running": len(find_runner_pids()) > 0,
        }

    def qualified_entries(self):
        p = os.path.join(BASE_DIR, "20MATCHES_IDS.json")
        try:
            if os.path.exists(p):
                with open(p, encoding="utf-8-sig") as f:
                    data = json.load(f)
                if isinstance(data, list):
                    return data
        except Exception:
            pass
        payload = self.maps_payload()
        q_uids = {b["uid"] for b in payload["bots"] if b["qualified"]}
        with self.lock:
            out = []
            for a in self.accounts:
                if a["uid"] in q_uids:
                    row = {"uid": a["uid"], "password": a["password"]}
                    for _k in ("ingame_name", "ingame_uid", "region", "game_uid", "account_id", "nickname"):
                        if a.get(_k):
                            row[_k] = a[_k]
                    out.append(row)
            return out

    def start_maps_runner(self):
        pids = find_runner_pids()
        if pids:
            return False, f"Maps runner pehle se chal raha hai (PID {pids[0]})"
        with self.lock:
            running = self.running
        if running:
            return False, "Main server par bots already chal rahe hain — runner active lagta hai"
        runner_path = os.path.join(BASE_DIR, "runner.py")
        if not os.path.exists(runner_path):
            return False, "runner.py nahi mila (project folder me hona chahiye)"
        try:
            log_fh = open(os.path.join(BASE_DIR, "maps_run.log"), "a", encoding="utf-8")
            proc = subprocess.Popen(
                [sys.executable, runner_path], cwd=BASE_DIR,
                stdout=log_fh, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
            try:
                with open(os.path.join(BASE_DIR, "maps_runner.pid"), "w", encoding="utf-8") as f:
                    f.write(str(proc.pid))
            except Exception:
                pass
            _runner_pid_cache["at"] = 0.0
            return True, f"Maps runner start ho gaya (PID {proc.pid})"
        except Exception as e:
            return False, f"Start fail: {e}"

    def stop_maps_runner(self):
        killed = []
        for pid in find_runner_pids():
            try:
                subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, timeout=15)
                killed.append(pid)
            except Exception:
                pass
        _runner_pid_cache["at"] = 0.0
        return killed

    def get_accounts_safe(self):
        with self.lock:
            return {
                "rev": self.accounts_rev,
                "accounts": [
                    {
                        "uid": a["uid"],
                        "status": a["status"],
                        "joined": a["joined"],
                        "ingame_name": a.get("ingame_name", ""),
                        "ingame_uid": a.get("ingame_uid", ""),
                        "honour_score": a.get("honour_score"),
                        "region": a.get("region", ""),
                    }
                    for a in self.accounts
                ],
            }

    def get_status(self):
        with self.lock:
            joined = self.state.joined if self.state else 0
            pending = self.state.pending if self.state else 0
            attempts = self.state.attempts if self.state else 0
            max_m = self.state.max if self.state else self.max_matches
            elapsed = (time.time() - self.started_at) if (self.running and self.started_at) else 0.0
            join_ok, join_fail, ok_per_sec, fail_per_sec = self.state.rates() if self.state else (0, 0, 0.0, 0.0)
            fail_breakdown = dict(self.state.fail_by_stage) if self.state else {"phase2": 0, "join": 0, "crash": 0}
            likes_ok = int(getattr(bulk_app, "LIKE_STATS", {}).get("ok", 0))
            counts = {"available": 0, "in_match": 0, "off": 0, "banned": 0}
            low_honour = 0
            for a in self.accounts:
                st = a.get("status", "available")
                counts[st] = counts.get(st, 0) + 1
                hs = a.get("honour_score")
                if isinstance(hs, int) and hs < 90:
                    low_honour += 1
            if self.running:
                # Account status can lag behind a worker/session transition.
                # The map tracker is updated by the same join/leave callback
                # that renders each map card, so use it as the live source of
                # truth for the fleet's In Match total as well.
                live_sessions = sum(
                    max(0, int(stats.get("active", 0) or 0))
                    for stats in self.map_stats.values()
                )
                counts["in_match"] = live_sessions
                counts["available"] = max(
                    0, len(self.accounts) - live_sessions - counts["off"] - counts["banned"]
                )
            cur_norm = str(self.map_code or "").lstrip("#").strip().upper()
            saved_used = len(self.map_used_uids.get(cur_norm, set())) if cur_norm else 0
            done_cnt = self.map_accounts_done if self.running else saved_used
            total_cnt = self.map_accounts_total if self.running else len(self.accounts)
            return {
                "running": self.running,
                "server_build": SYNC_BUILD_ID,
                "env": self.env_name,
                "uvloop": HAS_UVLOOP,
                "accounts_rev": self.accounts_rev,
                "joined": joined,
                "pending": pending,
                "attempts": attempts,
                "max_matches": max_m,
                "rejoin_delay": self.rejoin_delay,
                "lifetime": self.lifetime,
                "map_code": self.map_code,
                "map_queue": list(self.map_queue),
                "map_index": self.map_index,
                "map_total": len(self.map_queue),
                "map_loop": self.map_loop,
                "map_account_counts": dict(self.map_account_counts),
                "map_used_counts": {k: len(v) for k, v in self.map_used_uids.items()},
                "map_stats": {k: dict(v) for k, v in self.map_stats.items()},
                "map_accounts_done": done_cnt,
                "map_accounts_total": total_cnt,
                "map_accounts_remaining": max(0, total_cnt - done_cnt),
                "likes_per_min": round(max(0, likes_ok - self.likes_at_start) * 60 / elapsed, 1) if elapsed > 0 else 0,
                "join_ok": join_ok,
                "join_fail": join_fail,
                "fail_breakdown": fail_breakdown,
                "ok_per_sec": ok_per_sec,
                "fail_per_sec": fail_per_sec,
                "elapsed": round(elapsed, 1),
                "account_count": len(self.accounts),
                "low_honour_count": low_honour,
                "likes_ok": likes_ok,
                "likes_session": max(0, likes_ok - self.likes_at_start),
                "likes_fail": int(getattr(bulk_app, "LIKE_STATS", {}).get("fail", 0)),
                "retry_avg": round(sum(self._uid_retry_counts.values()) / len(self._uid_retry_counts), 1) if self._uid_retry_counts else 0,
                "retry_max": max(self._uid_retry_counts.values()) if self._uid_retry_counts else 0,
                "retry_limit": 9,
                "proxy_count": len(game_protocol._load_proxy_pool()),
                "proxy_stats": game_protocol.proxy_stats(),
                "blacklist_scan": dict(self.blacklist_scan),
                "id_counts": counts,
                "last_error": self.last_error,
            }

    def _parse_map_codes(self, cfg: dict):
        raw = cfg.get("map_codes")
        items = []
        if isinstance(raw, list):
            items = [str(x or "") for x in raw]
        elif isinstance(raw, str) and raw.strip():
            items = re.split(r"[\r\n,;]+", raw)
        else:
            single = str(cfg.get("map_code", "") or "")
            items = re.split(r"[\r\n,;]+", single) if single.strip() else []
        cleaned = []
        for item in items:
            code = item.strip()
            if code.startswith("#"):
                code = code[1:].strip()
            if code:
                cleaned.append(code)
        if not cleaned:
            cleaned = ["FREEFIRE58AE288D9791AED7096EEF7F8F714C8FQ905"]
        return cleaned

    def update_map_queue(self, cfg: dict):
        with self.lock:
            raw = cfg.get("map_codes")
            if isinstance(raw, list):
                cleaned = []
                for item in raw:
                    c = str(item or "").strip()
                    if c.startswith("#"):
                        c = c[1:].strip()
                    if c and c not in cleaned:
                        cleaned.append(c)
                if cleaned:
                    self.map_queue = cleaned
                elif self.running and self.map_code:
                    cur = self.map_code.lstrip("#").strip()
                    self.map_queue = [cur] if cur else []
                else:
                    self.map_queue = []
            if "map_loop" in cfg:
                self.map_loop = bool(cfg.get("map_loop"))
            total = len(self.map_queue)
            if self.running and self.map_code and total > 1:
                cur = self.map_code.lstrip("#").strip()
                if cur in self.map_queue:
                    self.map_index = self.map_queue.index(cur) + 1
            idx = self.map_index
            running = self.running
        if running and total > 1:
            self.push_log(f"[MAP QUEUE] Live updated: {total} map(s) (currently at {idx}/{total})")
        return True, {"map_queue": list(self.map_queue), "map_index": idx, "map_total": total, "map_loop": self.map_loop}

    def start(self, cfg: dict):
        with self.lock:
            if self.running:
                thread_alive = bool(self.thread and self.thread.is_alive())
                just_started = bool(self.started_at and time.time() - self.started_at < 5)
                if thread_alive or just_started:
                    return False, "Launcher is already running. Stop it first or wait for the current run to finish."
                # Recover a stale flag left behind if the worker thread died
                # before its async cleanup could clear running.
                self.running = False
                self.task = None
                self.loop = None
                self.raw_match_start = None
                self.map_index = 0
                for account in self.accounts:
                    if account.get("status") == "in_match":
                        account["status"] = "available"
                self.accounts_rev += 1
            map_codes = self._parse_map_codes(cfg)
            if len(map_codes) > 1:
                map_codes.sort(key=lambda c: self.map_account_counts.get(str(c).lstrip("#").strip().upper(), 0))
            map_loop = bool(cfg.get("map_loop", True))
            rejoin_delay = float(cfg.get("rejoin_delay", 3.0) or 3.0)
            raw_cap = cfg.get("max_matches")
            lifetime = float(cfg.get("lifetime", constants.MATCH_LIFETIME) or constants.MATCH_LIFETIME)
            selected_uids = set(cfg.get("selected_uids") or [])

            if not self.accounts:
                return False, "No accounts loaded. Upload accounts.json first."

            if selected_uids:
                accounts_copy = [dict(a) for a in self.accounts if a["uid"] in selected_uids and a["status"] != "banned"]
            else:
                accounts_copy = [dict(a) for a in self.accounts if a["status"] != "banned"]

            if not accounts_copy:
                return False, "No eligible/selected IDs available."

            # Har selected ID ko kam se kam 1 join slot mile — Repeat
            # ki value IDs se kam ho to bhi sab IDs game me jayengi (no 5000 cap).
            max_matches = max(int(raw_cap or 0), len(accounts_copy))

            active_uids = {x["uid"] for x in accounts_copy}
            for a in self.accounts:
                # Clear in-match leftovers from a previous run, including IDs
                # that are not selected for this run.
                if a["uid"] in active_uids or a["status"] == "in_match":
                    a["status"] = "available"
                elif a["status"] == "available":
                    a["status"] = "off"
            self.accounts_rev += 1

            self.map_queue = list(map_codes)
            self.map_index = 1 if len(map_codes) > 1 else 0
            self.map_loop = map_loop
            self._stop_requested = False
            self.map_code = map_codes[0]
            self.rejoin_delay = max(0.5, rejoin_delay)
            self.max_matches = max(1, max_matches)
            self.lifetime = max(10.0, lifetime)
            self.last_error = None
            self.running = True
            self.started_at = time.time()
            self.likes_at_start = int(getattr(bulk_app, "LIKE_STATS", {}).get("ok", 0))
            self.map_stats = {
                str(c).lstrip("#").strip().upper(): {"joined": 0, "active": 0, "likes": 0, "already": 0, "rounds": 0, "started_at": None}
                for c in map_codes if str(c).strip()
            }
            self._uid_active_map = {}
            self.map_accounts_done = 0
            self.map_accounts_total = len(accounts_copy)
            self.state = bulk_app.GlobalState(self.max_matches)
            self.extra_tasks = set()
            self.account_tasks = {}

        def runner():
            loop = uvloop.new_event_loop() if HAS_UVLOOP else asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            with self.lock:
                self.loop = loop

            def _set_account_status(uid, status, code_item=""):
                uid_s = str(uid)
                code = str(code_item or "").lstrip("#").strip().upper()
                with self.lock:
                    if isinstance(status, str) and status.startswith("retry:"):
                        try:
                            self._uid_retry_counts[uid_s] = int(status.split(":", 1)[1])
                        except ValueError:
                            pass
                        return
                    account = self.uid_index.get(uid_s)
                    if account and account.get("status") != status:
                        account["status"] = status
                        if status in ("off", "banned"):
                            self.accounts_rev += 1
                    if status == "in_match" and code:
                        st = self.map_stats.setdefault(code, {"joined": 0, "active": 0, "likes": 0, "already": 0, "rounds": 0, "started_at": None})
                        if self._uid_active_map.get(uid_s) != code:
                            prev = self._uid_active_map.get(uid_s)
                            if prev and prev in self.map_stats:
                                self.map_stats[prev]["active"] = max(0, self.map_stats[prev]["active"] - 1)
                                if self.map_stats[prev]["active"] == 0:
                                    self.map_stats[prev]["started_at"] = None
                            st["joined"] += 1
                            st["active"] += 1
                            if not st.get("started_at"):
                                st["started_at"] = time.time()
                            self._uid_active_map[uid_s] = code
                    elif uid_s in self._uid_active_map:
                        prev = self._uid_active_map.pop(uid_s)
                        if prev in self.map_stats:
                            self.map_stats[prev]["active"] = max(0, self.map_stats[prev]["active"] - 1)
                            if self.map_stats[prev]["active"] == 0:
                                self.map_stats[prev]["started_at"] = None

            def _on_round_done(uid, code_item, like_status=False):
                self._record_map_accounts(code_item, 1, save=False)
                code = str(code_item or "").lstrip("#").strip().upper()
                with self.lock:
                    if code:
                        used_for_code = self.map_used_uids.setdefault(code, set())
                        was_used = str(uid) in used_for_code
                        if not was_used:
                            used_for_code.add(str(uid))
                            self.map_accounts_done += 1
                        st = self.map_stats.setdefault(code, {"joined": 0, "active": 0, "likes": 0, "already": 0, "rounds": 0, "started_at": None})
                        st["rounds"] += 1
                        if like_status == "ok" or like_status is True:
                            st["likes"] += 1
                        elif like_status == "already" or was_used:
                            st["already"] += 1
                    else:
                        self.map_accounts_done += 1
                self._save_map_used_uids(force=False)

            async def run_single_map(code_item, map_pos=0, map_tot=1, iters=0):
                norm_code = str(code_item or "").lstrip("#").strip().upper()
                did_reset = False
                with self.lock:
                    used_set = set(self.map_used_uids.get(norm_code, set()))
                    fresh_accs = [a for a in accounts_copy if str(a["uid"]) not in used_set]
                    old_accs = [a for a in accounts_copy if str(a["uid"]) in used_set]
                    if not fresh_accs and old_accs:
                        self.map_used_uids[norm_code] = set()
                        run_list = list(accounts_copy)
                        self.map_accounts_done = 0
                        did_reset = True
                    else:
                        run_list = fresh_accs
                        self.map_accounts_done = len(old_accs)
                    self.map_code = code_item
                    self.map_index = map_pos
                    self.map_accounts_total = len(accounts_copy)
                    self.state = bulk_app.GlobalState(self.max_matches)
                    self.extra_tasks = set()
                    self.account_tasks = {}
                    self._uid_retry_counts = {}
                if did_reset:
                    self._save_map_used_uids(force=True)
                    self.push_log(f"[MAP] #{code_item} all {len(accounts_copy)} IDs used — reset used count to 0")
                raw = bulk_app.phase1_build_match_start(code_item)
                self.raw_match_start = raw

                if map_tot > 1 or (old_accs and not did_reset):
                    self.push_log(f"[MAP {map_pos}/{map_tot}] Starting #{code_item} · fresh={len(run_list)} · used={0 if did_reset else len(old_accs)} · {int(self.lifetime)}s")

                # Single parallel pass: failing accounts stay available and retry up to 9x
                # immediately without waiting for in-match accounts to finish; only marked off at 9.
                work_q = asyncio.Queue()
                for i, acc in enumerate(run_list, 1):
                    work_q.put_nowait((i, acc))

                _w = _env_int("CRAFTLAND_WORKERS", 2500)
                worker_count = len(run_list) if _w <= 0 else min(len(run_list), _w)

                async def map_worker(total_len=len(run_list)):
                    while not self._stop_requested and not self.state.stop.is_set():
                        try:
                            idx, acc = work_q.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                        try:
                            await bulk_app.run_account(
                                idx=idx,
                                total=total_len,
                                uid=acc["uid"],
                                pwd=acc["password"],
                                raw_match_start=raw,
                                rejoin_delay=self.rejoin_delay,
                                state=self.state,
                                lifetime=self.lifetime,
                                map_code=code_item,
                                max_iterations=iters,
                                status_callback=_set_account_status,
                                round_callback=_on_round_done,
                            )
                        finally:
                            work_q.task_done()

                tasks = [asyncio.create_task(map_worker()) for _ in range(worker_count)]
                with self.lock:
                    self.task = asyncio.gather(*tasks, return_exceptions=True)
                await self.task
                with self.lock:
                    used_now = self.map_used_uids.get(norm_code, set())
                    if not self._stop_requested and len(used_now & active_uids) >= len(accounts_copy):
                        self.map_used_uids[norm_code] = set()
                        self.map_accounts_done = 0
                self._save_map_account_counts()
                self._save_map_used_uids(force=True)

            async def run_wrapped():
                try:
                    if len(map_codes) <= 1:
                        while not self._stop_requested:
                            await run_single_map(map_codes[0], map_pos=0, map_tot=1, iters=1)
                            if self._stop_requested or not self.map_loop:
                                break
                    else:
                        cycle = 0
                        pos = 0
                        while not self._stop_requested:
                            with self.lock:
                                q = list(self.map_queue)
                                loop_on = self.map_loop
                            if not q:
                                break
                            if pos >= len(q):
                                if not loop_on:
                                    break
                                cycle += 1
                                pos = 0
                                self.push_log(f"[MAP QUEUE] Cycle #{cycle} complete — looping back to Map 1/{len(q)}")
                            code_item = q[pos]
                            map_pos = pos + 1
                            map_tot = len(q)
                            await run_single_map(code_item, map_pos=map_pos, map_tot=map_tot, iters=1)
                            if self._stop_requested:
                                break
                            with self.lock:
                                q_after = list(self.map_queue)
                                loop_after = self.map_loop
                            pos = (q_after.index(code_item) + 1) if code_item in q_after else (pos + 1)
                            if pos < len(q_after) or loop_after:
                                self.push_log(f"[MAP {map_pos}/{len(q_after)}] Done — switching to next map in 5s...")
                                await asyncio.sleep(5.0)
                            else:
                                break
                except asyncio.CancelledError:
                    self.push_log("[i] Launcher stopped by user.")
                except Exception as exc:
                    with self.lock:
                        self.last_error = str(exc)
                    self.push_log(f"[-] Launcher error: {exc}")
                finally:
                    self._save_map_account_counts()
                    self._save_map_used_uids()
                    with self.lock:
                        self.running = False
                        self.task = None
                        self.loop = None
                        self.raw_match_start = None
                        self.map_index = 0
                        for a in self.accounts:
                            if a["status"] in ("in_match", "off"):
                                a["status"] = "available"
                        self.accounts_rev += 1

            try:
                loop.run_until_complete(run_wrapped())
            finally:
                loop.close()

        self.thread = threading.Thread(target=runner, daemon=True)
        self.thread.start()
        # Counter cumulative rehta hai (likes_stats.json se load hota hai) —
        # naya Start karo to bhi counter 0/negative nahi jata, wahi se aage badhta hai.
        if len(map_codes) > 1:
            self.push_log(f"[i] Multi-Map Run started ({len(map_codes)} maps, loop={'ON' if map_loop else 'OFF'}) — Likes={bulk_app.LIKE_STATS.get('ok', 0)}")
            return True, f"Started {len(accounts_copy)} ID(s) across {len(map_codes)} maps"
        self.push_log(f"[i] Run started — cumulative likes counter se continue (Likes={bulk_app.LIKE_STATS.get('ok', 0)})")
        return True, f"Started {len(accounts_copy)} ID(s)"

    def stop(self):
        with self.lock:
            if not self.running:
                return False, "Launcher is not running."
            self._stop_requested = True
            loop = self.loop
            task = self.task
            state = self.state

        if state is not None and loop and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(state.stop.set)
            except Exception:
                pass
        if task is not None and loop and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(task.cancel)
            except Exception:
                pass
        if self.extra_tasks and loop and not loop.is_closed():
            for _t in list(self.extra_tasks):
                try:
                    loop.call_soon_threadsafe(_t.cancel)
                except Exception:
                    pass
        self.push_log("[!] Stop signal sent to all active tasks.")
        return True, "Stopping"


MAPS_FALLBACK = [
    '#V28H3O', '#Q34J04', '#Q41H52',
    '#FREEFIRE3CD53102DB4B27F23D0FAE2844A39493Q984',
    '#FREEFIRE4A078345D010C601F7788604282A618AQ563',
    '#FREEFIRE9B4131333B507C452EBB17CF7A2DDF7EQ690',
    '#R10X6J', '#FREEFIREB441393469BE6D6C63B5DB3676B41A4BQ905',
    '#8N47J5', '#U17B5F', '#R05E7X', '#R10R7H', '#6E11B0', '#W88H77', '#8B72T5',
    '#FREEFIRE27E3D547D47F10A30F04D60159A29021Q916',
    '#FREEFIRE84B27E9591F88D619689DCB722C6B843Q726',
    '#FREEFIREB10BC19243273FE9F9065DAA7B9F0860Q340',
    '#Z82D12', '#3C71J7',
    '#FREEFIRED4F911C20977B3B305BF51AA0CF182EAQ727',
    '#8C02R1', '#Z06H2A', '#Z27S32', '#R28E61', '#W08M3H', '#Y29I8T',
    '#FREEFIRE0B5BF99F7DF08DE0A8A39306F2101F41Q374',
    '#PEAKRA', '#LASTBR', '#DIGXUP', '#6A58G2', '#GUNPRO', '#R06Z1H',
    '#FREEFIRE09ED9B8577F7CF004FCC8BC5448194F3Q524',
]
_runner_pid_cache = {"at": 0.0, "pids": []}


def find_runner_pids():
    now = time.time()
    if now - _runner_pid_cache["at"] < 5:
        return list(_runner_pid_cache["pids"])
    pids = []
    try:
        cmd = ("Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
               "Where-Object { $_.CommandLine -like '*run_maps.py*' -or $_.CommandLine -like '*CRAFTLAND_WEB*runner.py*' -or $_.CommandLine -like '*CRAFTLAND_MAPS_WEB*runner.py*' } | "
               "Select-Object -ExpandProperty ProcessId")
        out = subprocess.run(["powershell", "-NoProfile", "-Command", cmd],
                             capture_output=True, text=True, timeout=20)
        for line in (out.stdout or "").splitlines():
            line = line.strip()
            if line.isdigit():
                pids.append(int(line))
    except Exception:
        pass
    _runner_pid_cache["at"] = now
    _runner_pid_cache["pids"] = pids
    return pids


CONTROLLER = LauncherController()


class UIHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        return

    def _send_json(self, code: int, data: dict):
        body = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(raw.decode("utf-8"))

    def _is_authed(self) -> bool:
        token = self.headers.get("X-Auth-Token", "")
        return token in ACTIVE_TOKENS

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            index_path = os.path.join(BASE_DIR, "index.html")
            if not os.path.exists(index_path):
                self.send_error(404, "index.html not found")
                return
            with open(index_path, "rb") as f:
                content = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return

        if parsed.path == "/maps":
            maps_path = os.path.join(BASE_DIR, "maps.html")
            if not os.path.exists(maps_path):
                self.send_error(404, "maps.html not found")
                return
            with open(maps_path, "rb") as f:
                content = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return

        if not self._is_authed():
            self._send_json(401, {"ok": False, "error": "Unauthorized"})
            return

        if parsed.path == "/api/events":
            # One lightweight event stream per open dashboard tab. Events are
            # shared from the controller, while each client keeps its own cursor.
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache, no-transform")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            cursor = 0
            last_signature = None
            last_status_sent = 0.0
            try:
                while True:
                    logs = CONTROLLER.get_logs(cursor)
                    status = CONTROLLER.get_status()
                    cursor = logs["next"]
                    signature = json.dumps({
                        key: status.get(key) for key in (
                            "running", "joined", "pending", "attempts", "account_count",
                            "accounts_rev", "id_counts", "map_code", "map_queue",
                            "map_index", "map_total", "map_account_counts", "map_used_counts", "map_stats",
                            "map_accounts_done", "map_accounts_total",
                            "map_accounts_remaining", "likes_ok", "likes_session", "likes_fail",
                            "likes_per_min", "join_ok", "join_fail", "fail_breakdown", "ok_per_sec", "fail_per_sec",
                            "blacklist_scan", "last_error"
                        )
                    }, sort_keys=True, separators=(",", ":"))
                    now = time.monotonic()
                    changed = signature != last_signature
                    if logs["logs"] or changed or now - last_status_sent >= 1.0:
                        payload = json.dumps({"status": status, "logs": logs["logs"]}, ensure_ascii=False)
                        self.wfile.write(("event: update\ndata: " + payload + "\n\n").encode("utf-8"))
                        self.wfile.flush()
                        last_signature = signature
                        last_status_sent = now
                    time.sleep(0.5)
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
        elif parsed.path == "/api/status":
            self._send_json(200, CONTROLLER.get_status())
        elif parsed.path == "/api/accounts":
            self._send_json(200, CONTROLLER.get_accounts_safe())
        elif parsed.path == "/api/logs":
            qs = urllib.parse.parse_qs(parsed.query)
            since = int((qs.get("since") or ["0"])[0])
            self._send_json(200, CONTROLLER.get_logs(since))
        elif parsed.path == "/api/progress":
            self._send_json(200, CONTROLLER.maps_payload())
        elif parsed.path == "/api/qualified":
            self._send_json(200, {"entries": CONTROLLER.qualified_entries()})
        else:
            self.send_error(404, "Not found")

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        try:
            body = self._read_json()
        except Exception as e:
            self._send_json(400, {"ok": False, "error": f"Invalid JSON: {e}"})
            return

        if parsed.path == "/api/login":
            u = str(body.get("username", "")).strip()
            p = str(body.get("password", "")).strip()
            if u == AUTH_USER and p == AUTH_PASS:
                tok = secrets.token_hex(24)
                ACTIVE_TOKENS.add(tok)
                self._send_json(200, {"ok": True, "token": tok, "username": u})
            else:
                self._send_json(401, {"ok": False, "error": "Invalid username or password"})
            return

        if parsed.path == "/api/logout":
            tok = self.headers.get("X-Auth-Token", "")
            ACTIVE_TOKENS.discard(tok)
            self._send_json(200, {"ok": True})
            return

        if not self._is_authed():
            self._send_json(401, {"ok": False, "error": "Unauthorized"})
            return

        if parsed.path == "/api/accounts":
            entries = normalize_account_entries(body)
            if not isinstance(entries, list):
                self._send_json(400, {"ok": False, "error": "Expected a list of accounts"})
                return
            try:
                result = CONTROLLER.set_accounts(entries)
            except Exception as exc:
                self._send_json(503, {"ok": False, "error": f"Account storage save failed: {str(exc)[:180]}"})
                return
            # POWER: poora accounts list har chunk pe wapas nahi bhejte
            # (2631 IDs = 430KB per chunk waste). UI last me ek baar
            # refreshAccounts() karta hai.
            res = {
                "ok": True,
                "added": result["added"],
                "skipped_duplicates": result["skipped"],
                "skipped_banned": result.get("skipped_banned", 0),
                "count": result["total"],
            }
            self._send_json(200, res)
        elif parsed.path == "/api/upload-accounts":
            entries = normalize_account_entries(body)
            if not isinstance(entries, list):
                self._send_json(400, {"ok": False, "message": "Expected a list of accounts"})
            else:
                try:
                    result = CONTROLLER.set_accounts(entries)
                except Exception as exc:
                    self._send_json(503, {"ok": False, "message": f"Account storage save failed: {str(exc)[:180]}"})
                    return
                self._send_json(200, {"ok": True, "added": result["added"], "skipped_duplicates": result["skipped"], "skipped_banned": result.get("skipped_banned", 0), "count": result["total"]})
        elif parsed.path == "/api/workshop-like":
            code = str(body.get("map_code") or body.get("code") or "").strip()
            if not code:
                self._send_json(400, {"ok": False, "message": "Map code daalo pehle (map_code)"})
                return
            try:
                limit = int(body.get("limit") or body.get("count") or 20)
            except Exception:
                limit = 20
            limit = max(1, min(200, limit))
            want_uids = body.get("uids") if isinstance(body.get("uids"), list) else None
            with CONTROLLER.lock:
                pool = [dict(a) for a in CONTROLLER.accounts]
            if want_uids:
                wset = {str(u) for u in want_uids}
                targets = [a for a in pool if str(a.get("uid")) in wset][:limit]
            else:
                targets = pool[:limit]
            if not targets:
                self._send_json(400, {"ok": False, "message": "Pool me koi account nahi hai like ke liye"})
                return

            def _like_worker(tlist=targets, map_code=code):
                ok_n = fail_n = 0
                CONTROLLER.push_log(f"==== WORKSHOP LIKE start · code={map_code} · accounts={len(tlist)} ====")
                for acc in tlist:
                    _uid = str(acc.get("uid") or "")
                    try:
                        _sess = game_protocol.login(_uid, str(acc.get("password") or ""))
                        _res = game_protocol.send_workshop_like(_sess["jwt"], map_code)
                        ok_n += 1
                        CONTROLLER.push_log(f"[+] WorkshopLike OK uid={_uid} fields={_res.get('fields')}")
                    except Exception as _e:
                        fail_n += 1
                        CONTROLLER.push_log(f"[-] WorkshopLike FAIL uid={_uid}: {str(_e)[:140]}")
                    time.sleep(0.5)
                CONTROLLER.push_log(f"[i] WorkshopLike done · OK={ok_n} FAIL={fail_n} · code={map_code}")

            threading.Thread(target=_like_worker, daemon=True).start()
            self._send_json(200, {"ok": True, "started": True, "count": len(targets),
                                   "message": f"Workshop LIKE start — {len(targets)} accounts se like jayega, progress live logs me dekho"})
        elif parsed.path == "/api/control/start":
            ok_flag, msg = CONTROLLER.start_maps_runner()
            self._send_json(200 if ok_flag else 409, {"ok": ok_flag, "message": msg})
        elif parsed.path == "/api/control/stop":
            killed = CONTROLLER.stop_maps_runner()
            self._send_json(200, {"ok": True, "message": (f"Maps runner band kar diya (PID {killed})" if killed else "Koi maps runner chal nahi raha tha")})
        elif parsed.path == "/api/blacklist-scan":
            ok_flag, msg = CONTROLLER.start_blacklist_scan(body.get("threads", 10))
            self._send_json(200 if ok_flag else 409, {"ok": ok_flag, "message": msg, "blacklist_scan": dict(CONTROLLER.blacklist_scan)})
        elif parsed.path == "/api/purge-banned":
            cnt = CONTROLLER.purge_banned_accounts()
            self._send_json(200, {"ok": True, "message": f"Banned purge: {cnt} IDs hata diye (pool + file dono se)", "count": cnt})
        elif parsed.path == "/api/reset-used":
            with CONTROLLER.lock:
                CONTROLLER.map_used_uids = {}
                CONTROLLER.map_account_counts = {}
                CONTROLLER.map_accounts_done = 0
                CONTROLLER.map_stats = {}
                CONTROLLER._uid_retry_counts = {}
            CONTROLLER._save_map_used_uids(force=True)
            CONTROLLER._save_map_account_counts()
            CONTROLLER.push_log("[i] Reset Used: all map used counts reset to 0 (likes kept)")
            self._send_json(200, {"ok": True, "message": "All used counts reset to 0 (likes kept)"})
        elif parsed.path == "/api/proxies/upload":
            raw_text = str(body.get("text") or "")
            new_items = [ln.strip() for ln in raw_text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
            px_path = game_protocol.proxy_file_path()
            os.makedirs(os.path.dirname(px_path) or BASE_DIR, exist_ok=True)
            existing = []
            if os.path.exists(px_path):
                with open(px_path, encoding="utf-8", errors="ignore") as f:
                    existing = [ln.strip() for ln in f if ln.strip() and not ln.strip().startswith("#")]
            seen = set(existing)
            merged = list(existing)
            added = 0
            skipped = 0
            for item in new_items:
                if item in seen:
                    skipped += 1
                else:
                    seen.add(item)
                    merged.append(item)
                    added += 1
            tmp = px_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("\n".join(merged) + ("\n" if merged else ""))
            os.replace(tmp, px_path)
            game_protocol.reload_proxy_pool()
            bulk_app.reload_like_proxy_pool()
            CONTROLLER.push_log(f"[+] Proxies imported: +{added} new · {skipped} duplicates skipped · total {len(merged)}")
            self._send_json(200, {"ok": True, "added": added, "skipped": skipped, "total": len(merged), "message": f"Added {added} proxies ({skipped} duplicates skipped, total {len(merged)})"})
        elif parsed.path == "/api/proxies/sort":
            def _run_proxy_sort():
                import subprocess
                CONTROLLER.push_log("[i] Proxy test & clean started (keeping working proxies only)...")
                try:
                    proc = subprocess.run(
                        [sys.executable, os.path.join(BASE_DIR, "sort_proxies.py"),
                         "--file", game_protocol.proxy_file_path(),
                         "--workers", "150", "--timeout", "5"],
                        cwd=BASE_DIR, capture_output=True, text=True, timeout=600
                    )
                    for ln in (proc.stdout or "").splitlines():
                        if ln.strip():
                            CONTROLLER.push_log(ln)
                    if proc.stderr:
                        CONTROLLER.push_log("[-] Proxy sort stderr: " + proc.stderr.strip()[:200])
                    game_protocol.reload_proxy_pool()
                    bulk_app.reload_like_proxy_pool()
                except Exception as exc:
                    CONTROLLER.push_log(f"[-] Proxy sort failed: {exc}")
            threading.Thread(target=_run_proxy_sort, daemon=True).start()
            self._send_json(200, {"ok": True, "message": "Proxy test & clean started in background — check console logs"})
        elif parsed.path == "/api/delete-all":
            if CONTROLLER.running:
                CONTROLLER.stop()
                time.sleep(1.0)
            cnt = CONTROLLER.clear_all_accounts()
            self._send_json(200, {"ok": True, "message": f"Delete All: {cnt} IDs hata di gayin", "count": cnt})
        elif parsed.path == "/api/account/start":
            ok_flag, msg = CONTROLLER.start_account(str(body.get("uid", "")), body)
            self._send_json(200 if ok_flag else 409, {"ok": ok_flag, "message": msg})
        elif parsed.path == "/api/account/stop":
            ok_flag, msg = CONTROLLER.stop_account(str(body.get("uid", "")))
            self._send_json(200 if ok_flag else 409, {"ok": ok_flag, "message": msg})
        elif parsed.path == "/api/map-queue":
            ok_flag, data = CONTROLLER.update_map_queue(body)
            self._send_json(200 if ok_flag else 400, {"ok": ok_flag, **data})
        elif parsed.path == "/api/start":
            ok_flag, msg = CONTROLLER.start(body)
            self._send_json(200 if ok_flag else 409, {"ok": ok_flag, "message": msg})
        elif parsed.path == "/api/stop":
            ok_flag, msg = CONTROLLER.stop()
            self._send_json(200 if ok_flag else 409, {"ok": ok_flag, "message": msg})
        else:
            self._send_json(404, {"ok": False, "error": "Unknown endpoint"})


def main():
    env = detect_environment()
    env_port = os.environ.get("PORT", "").strip()
    default_port = int(env_port) if env_port.isdigit() else 8765
    default_host = "0.0.0.0" if (env in ("Linux VPS", "Termux") or env_port) else "127.0.0.1"
    parser = argparse.ArgumentParser(description="Craftland Ultra Pro Web UI")
    parser.add_argument("--host", default=default_host)
    parser.add_argument("--port", type=int, default=default_port)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    sys.stdout = LogCapture(sys.stdout, CONTROLLER)
    sys.stderr = LogCapture(sys.stderr, CONTROLLER)

    server = ReusableThreadingHTTPServer((args.host, args.port), UIHandler)
    local_ip = get_local_ip()
    print(f"[+] Environment: {env} | uvloop: {'ON' if HAS_UVLOOP else 'OFF'}")
    print(f"[+] Login username: {AUTH_USER}")
    print(f"[+] Local URL:   http://127.0.0.1:{args.port}")
    if args.host == "0.0.0.0":
        print(f"[+] Network URL: http://{local_ip}:{args.port}")

    if not args.no_browser and env in ("Windows", "macOS", "Linux Desktop"):
        threading.Timer(0.6, lambda: webbrowser.open(f"http://127.0.0.1:{args.port}")).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[i] Shutting down UI server...")
        CONTROLLER.stop()
        server.shutdown()


if __name__ == "__main__":
    main()
