import asyncio
import base64
import collections
import hashlib
import hmac
import html
import io
import json
import logging
import mimetypes
import os
import random
import re
import secrets
import sys
import tempfile
import time
import zlib
from urllib.parse import quote, unquote, urlparse

import aiohttp
from aiohttp import web
from cryptography.fernet import Fernet, InvalidToken
from telethon import TelegramClient, errors, events, functions, types
from telethon.sessions import StringSession

VERSION = "5.0.0"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.getenv("DATA_DIR") or os.path.join(BASE_DIR, "data")
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
STATE_FILE = os.path.join(DATA_DIR, "state.json")
PORT = int(os.getenv("PORT", "10000"))

TG_CHUNK = 512 * 1024
SEG_SIZE = 2 * 1024 * 1024
MARK = "#AYHOST_CONFIG"
BACKUP_MARK = "#AYHOST_BACKUP"
MANIFEST_MARK = "#AYM"
CHUNK_MARK = "#AYCHUNK"
BACKUP_PREFIX = "AYB2."
STARTED = time.time()

B62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
B62_MAP = {c: i for i, c in enumerate(B62)}
CODE_RE = re.compile(r"^([A-Za-z0-9]{6,16})(?:\.([A-Za-z0-9._-]+))?$")
UNIQUE_LINK_RE = re.compile(r"/f/([A-Za-z0-9]{6,16})/[^\s?]+")
LINK_CODE_RE = re.compile(r"/f/([A-Za-z0-9]{6,16})(?:/[^\s?]+|\.[A-Za-z0-9._-]+)?(?=[?\s]|$)")
BACKUP_RE = re.compile(r"AYB[12]\.[\w-]+\.[\w=-]+")

LOGS = collections.deque(maxlen=250)


class RingHandler(logging.Handler):
    def emit(self, record):
        try:
            LOGS.append({"t": int(record.created), "l": record.levelname, "m": self.format(record)})
        except Exception:
            pass


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
_rh = RingHandler()
_rh.setFormatter(logging.Formatter("%(message)s"))
logging.getLogger().addHandler(_rh)
logging.getLogger("telethon").setLevel(logging.WARNING)
log = logging.getLogger("aystorage")

APP_EXTS = {
    ".apk", ".xapk", ".apks", ".aab", ".exe", ".msi",
    ".dmg", ".pkg", ".ipa", ".deb", ".rpm", ".appimage",
}

EXT_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".jpe": "image/jpeg",
    ".jfif": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
    ".avif": "image/avif",
    ".bmp": "image/bmp",
    ".ico": "image/x-icon",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".mov": "video/quicktime",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".pdf": "application/pdf",
    ".json": "application/json",
    ".apk": "application/vnd.android.package-archive",
    ".xapk": "application/octet-stream",
    ".apks": "application/octet-stream",
    ".aab": "application/octet-stream",
    ".exe": "application/x-msdownload",
    ".msi": "application/x-msi",
    ".dmg": "application/x-apple-diskimage",
    ".ipa": "application/octet-stream",
    ".deb": "application/vnd.debian.binary-package",
    ".7z": "application/x-7z-compressed",
    ".rar": "application/vnd.rar",
    ".zip": "application/zip",
    ".iso": "application/x-iso9660-image",
}
for _ext, _mt in EXT_MIME.items():
    mimetypes.add_type(_mt, _ext)

CORE_ENV = {
    "api_id": "API_ID",
    "api_hash": "API_HASH",
    "bots_env": "BOT_TOKENS",
    "groups_env": "GROUP_IDS",
    "pw": "ADMIN_PW_HASH",
    "public_url": "PUBLIC_URL",
    "render_key": "RENDER_API_KEY",
    "render_service": "RENDER_SERVICE_ID",
}

DEFAULTS = {
    "max_size_mb": 10240,
    "chunk_size_mb": 50,
    "html_sandbox": True,
    "api_upload": True,
    "caption": True,
    "blocked_ext": "",
    "concurrency": 3,
    "cache_seconds": 300,
    "session_days": 7,
    "keepalive": True,
    "link_secret": "",
    "api_keys": [],
    "last_base_url": "",
}

SCHEMA = {
    "max_size_mb": ("int", 1, 102400),
    "chunk_size_mb": ("int", 10, 500),
    "html_sandbox": ("bool",),
    "api_upload": ("bool",),
    "caption": ("bool",),
    "blocked_ext": ("exts",),
    "concurrency": ("int", 1, 10),
    "cache_seconds": ("int", 0, 31536000),
    "session_days": ("int", 1, 90),
    "keepalive": ("bool",),
}


class State:
    pass


ST = State()
ST.core = {"bots": [], "groups": [], "public_urls": []}
ST.cfg = dict(DEFAULTS)
ST.bots = []
ST.group_titles = {}
ST.cfg_mids = {}
ST.error = ""
ST.top = {}
ST.lock = None
ST.sem = None
ST.meta_cache = {}
ST.name_idx = {}
ST.media_cache = {}
ST.fallback_idx = {}
ST.replicas = {}
ST.fallback_at = 0
ST.stats = (0, None)
ST.uploads = {}
ST.cmd_seen = collections.deque(maxlen=100)
ST.sync_msg = ""
ST.bot_rr = 0
ST.counters = {"uploads": 0, "upload_bytes": 0, "downloads": 0, "download_bytes": 0}
PAGES = {}


def human(n):
    n = float(n or 0)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.2f} {u}"
        n /= 1024


def jr(data, status=200):
    return web.json_response(data, status=status, headers={"Cache-Control": "no-store"})


def guess_mime(name, fallback="application/octet-stream"):
    ext = os.path.splitext(name or "")[1].lower()
    if ext in EXT_MIME:
        return EXT_MIME[ext]
    return mimetypes.guess_type(name or "")[0] or fallback


def safe_name(name, mime=""):
    name = os.path.basename((name or "file").replace("\\", "/")).strip()
    name = re.sub(r'[:*?"<>|\x00-\x1f]', "_", name).strip(".") or "file"
    if not os.path.splitext(name)[1] and mime:
        ext = mimetypes.guess_extension(mime) or ""
        if ext == ".jpe":
            ext = ".jpg"
        name += ext
    root, ext = os.path.splitext(name)
    return root[: 150 - len(ext)] + ext


def mask(v, keep=4):
    v = str(v or "")
    if not v:
        return ""
    if len(v) <= keep * 2 + 2:
        return "•" * len(v)
    return v[:keep] + "•••" + v[-keep:]


def cget(key, default=""):
    return ST.core.get(key) or default


def parse_list(val):
    if isinstance(val, list):
        items = [str(x).strip() for x in val if str(x).strip()]
    else:
        s = str(val or "").strip()
        if s.startswith("["):
            try:
                items = [str(x).strip() for x in json.loads(s) if str(x).strip()]
            except Exception:
                items = []
        else:
            items = [x.strip() for x in re.split(r"[\s,;]+", s) if x.strip()]
    out, seen = [], set()
    for x in items:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def parse_urls(val):
    out, seen = [], set()
    for u in parse_list(val):
        u = u.strip().rstrip("/")
        if re.fullmatch(r"https?://[^\s/]+(/[^\s]*)?", u) and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def norm_gid(gid):
    gid = str(gid or "").strip()
    if not gid or not re.fullmatch(r"-?\d+", gid):
        return ""
    if not gid.startswith("-") and len(gid) >= 9:
        gid = "-100" + gid
    return gid


def chunk_bytes_limit():
    return int(ST.cfg.get("chunk_size_mb", 50)) * 1024 * 1024


def max_bytes():
    return int(ST.cfg.get("max_size_mb", 10240)) * 1024 * 1024


def req_scheme(request):
    cfv = request.headers.get("CF-Visitor", "")
    if '"https"' in cfv:
        return "https"
    xfp = request.headers.get("X-Forwarded-Proto", "")
    if xfp:
        return xfp.split(",")[0].strip().lower()
    return request.scheme


def req_host(request):
    xfh = request.headers.get("X-Forwarded-Host", "")
    if xfh:
        return xfh.split(",")[0].strip()
    return request.host


def base_url(request=None):
    urls = ST.core.get("public_urls") or []
    if urls:
        return urls[0].rstrip("/")
    if request is not None:
        bu = f"{req_scheme(request)}://{req_host(request)}".rstrip("/")
        if ST.cfg.get("last_base_url") != bu:
            ST.cfg["last_base_url"] = bu
        return bu
    return (cget("_auto_url") or ST.cfg.get("last_base_url") or "").rstrip("/")


def _sync_core_env_strings():
    ST.core["bots_env"] = ",".join(ST.core.get("bots") or [])
    ST.core["groups_env"] = ",".join(ST.core.get("groups") or [])
    urls = ST.core.get("public_urls") or []
    ST.core["public_url"] = ",".join(urls)


def _normalize_key_item(item, idx=0):
    if not isinstance(item, dict) or not item.get("key"):
        return None
    return {
        "id": str(item.get("id") or secrets.token_hex(4)),
        "name": str(item.get("name") or f"Key #{idx + 1}")[:40],
        "key": str(item["key"]),
        "created": int(item.get("created") or time.time()),
        "expire_days": max(0, int(item.get("expire_days") or 0)),
        "expires_at": max(0, int(item.get("expires_at") or 0)),
        "max_file_mb": max(0, int(item.get("max_file_mb") or 0)),
        "quota_mb": max(0, int(item.get("quota_mb") or 0)),
        "used_bytes": max(0, int(item.get("used_bytes") or 0)),
        "uploads": max(0, int(item.get("uploads") or 0)),
        "enabled": bool(item.get("enabled", True)),
    }


def _normalize_all_keys(raw_keys):
    out = []
    for i, item in enumerate(raw_keys or []):
        nk = _normalize_key_item(item, i)
        if nk:
            out.append(nk)
    return out


def core_load():
    core = {"bots": [], "groups": [], "public_urls": []}
    for k, env in CORE_ENV.items():
        v = os.getenv(env, "").strip()
        if v:
            core[k] = v

    core["bots"] = parse_list(core.get("bots_env") or os.getenv("BOT_TOKEN", ""))
    core["groups"] = [g for g in (norm_gid(x) for x in parse_list(core.get("groups_env") or os.getenv("GROUP_ID", ""))) if g]
    core["public_urls"] = parse_urls(core.get("public_url", ""))

    if os.getenv("RENDER_EXTERNAL_URL"):
        core["_auto_url"] = os.getenv("RENDER_EXTERNAL_URL").rstrip("/")

    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            saved = json.load(f)
        sc = saved.get("core") or {}
        for k in ("api_id", "api_hash", "pw", "render_key", "render_service", "sess_key"):
            if sc.get(k):
                core[k] = str(sc[k])
        if sc.get("public_urls"):
            core["public_urls"] = parse_urls(sc["public_urls"])
        elif sc.get("public_url"):
            core["public_urls"] = parse_urls(sc["public_url"])
        if sc.get("bots"):
            core["bots"] = parse_list(sc["bots"])
        elif sc.get("token"):
            core["bots"] = parse_list(sc["token"])
        if sc.get("groups"):
            core["groups"] = [g for g in (norm_gid(x) for x in parse_list(sc["groups"])) if g]
        elif sc.get("group_id"):
            g = norm_gid(sc["group_id"])
            if g:
                core["groups"] = [g]

        saved_cfg = saved.get("cfg") or {}
        ST.cfg = {**DEFAULTS, **{k: v for k, v in saved_cfg.items() if k in DEFAULTS}}
        if saved_cfg.get("api_key") and not ST.cfg.get("api_keys"):
            ST.cfg["api_keys"] = [{"id": "default", "name": "Default Key", "key": saved_cfg["api_key"], "created": int(time.time())}]
        ST.cfg["api_keys"] = _normalize_all_keys(ST.cfg.get("api_keys"))
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning("state file unreadable: %s", e)

    if not core.get("sess_key"):
        core["sess_key"] = secrets.token_hex(24)
    ST.core = core
    _sync_core_env_strings()


def state_write():
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        _sync_core_env_strings()
        tmp = STATE_FILE + ".tmp"
        clean_core = {
            k: v for k, v in ST.core.items()
            if not k.startswith("_") and k not in ("bots_env", "groups_env")
        }
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"core": clean_core, "cfg": ST.cfg}, f, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)
        return True
    except Exception as e:
        log.warning("state write failed: %s", e)
        return False


def render_ready():
    return bool(cget("render_key") and cget("render_service"))


async def render_sync(force=False):
    if not render_ready():
        ST.sync_msg = "Render API Key সেট নেই"
        return False
    _sync_core_env_strings()
    pairs = {env: cget(k) for k, env in CORE_ENV.items() if cget(k) and (force or os.getenv(env, "") != cget(k))}
    if not pairs:
        ST.sync_msg = "সব মান Render-এ সেভ আছে"
        return True
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
            for env, v in pairs.items():
                async with s.put(
                    f"https://api.render.com/v1/services/{cget('render_service')}/env-vars/{env}",
                    json={"value": v},
                    headers={"Authorization": f"Bearer {cget('render_key')}", "Accept": "application/json"},
                ) as r:
                    if r.status >= 300:
                        txt = (await r.text())[:150]
                        ST.sync_msg = f"Render API ত্রুটি ({r.status}) {txt}"
                        return False
                    os.environ[env] = v
        ST.sync_msg = f"Render-এ সেভ হয়েছে ({len(pairs)}টি)"
        return True
    except Exception as e:
        ST.sync_msg = f"Render সংযোগ ব্যর্থ: {e}"
        return False


async def core_save(sync=True):
    ok_file = state_write()
    synced = await render_sync() if sync else False
    return {"file": ok_file, "render": synced}


def persistence():
    return {
        "file_ok": os.access(DATA_DIR, os.W_OK) if os.path.isdir(DATA_DIR) else os.access(BASE_DIR, os.W_OK),
        "render": render_ready(),
        "env_password": bool(os.getenv("ADMIN_PASSWORD")),
        "sync_msg": ST.sync_msg,
        "on_render": bool(os.getenv("RENDER")),
    }


def _fernet(seed):
    key = base64.urlsafe_b64encode(hashlib.sha256((seed + "|ay-storage-server").encode()).digest())
    return Fernet(key)


def token_tag(tok):
    return hashlib.sha256(("tag:" + tok).encode()).hexdigest()[:10]


def fernets():
    out = [_fernet("tok:" + t) for t in ST.core.get("bots") or []]
    if cget("api_hash"):
        out.append(_fernet(cget("api_hash")))
    return out


def ensure_secrets():
    changed = False
    if not ST.cfg.get("link_secret"):
        ST.cfg["link_secret"] = secrets.token_hex(16)
        changed = True
    if not isinstance(ST.cfg.get("api_keys"), list):
        ST.cfg["api_keys"] = []
        changed = True
    if not ST.cfg["api_keys"]:
        ST.cfg["api_keys"].append(_normalize_key_item({
            "id": secrets.token_hex(4),
            "name": "প্রাথমিক Key",
            "key": "ays_" + secrets.token_urlsafe(22),
            "created": int(time.time()),
        }))
        changed = True
    return changed


def active_bots():
    return [b for b in ST.bots if b.get("client") and b.get("entities")]


def primary_bot():
    ab = active_bots()
    return ab[0] if ab else None


def primary_group():
    for g in ST.core.get("groups") or []:
        if any(g in b["entities"] for b in active_bots()):
            return g
    return ""


def ready():
    return bool(active_bots() and primary_group() and ST.cfg.get("link_secret"))


def encode_code(mid):
    secret = ST.cfg["link_secret"].encode()
    mask29 = int.from_bytes(hmac.new(secret, b"mask29", "sha256").digest()[:4], "big") & 0x1FFFFFFF
    tag18 = int.from_bytes(hmac.new(secret, f"id:{mid}".encode(), "sha256").digest()[:3], "big") & 0x3FFFF
    num = ((int(mid) ^ mask29) << 18) | tag18
    out = []
    while num:
        num, r = divmod(num, 62)
        out.append(B62[r])
    return "".join(reversed(out)).rjust(8, "0")


def decode_code(code):
    if not code or not all(c in B62_MAP for c in code):
        return None
    num = 0
    for c in code:
        num = num * 62 + B62_MAP[c]
    tag18 = num & 0x3FFFF
    obf = num >> 18
    secret = ST.cfg["link_secret"].encode()
    mask29 = int.from_bytes(hmac.new(secret, b"mask29", "sha256").digest()[:4], "big") & 0x1FFFFFFF
    mid = obf ^ mask29
    if mid <= 0:
        return None
    expected = int.from_bytes(hmac.new(secret, f"id:{mid}".encode(), "sha256").digest()[:3], "big") & 0x3FFFF
    return mid if hmac.compare_digest(f"{tag18:05x}", f"{expected:05x}") else None


def make_links(request, code, name, unique=False):
    encoded = quote(name or "file", safe=".-_()~")
    path = f"/f/{code}/{encoded}" if unique else f"/f/{encoded}"
    local_view = path
    local_dl = f"{path}?dl=1"
    urls = ST.core.get("public_urls") or []
    if urls:
        all_links = [
            {
                "domain": urlparse(u).netloc,
                "link": f"{u.rstrip('/')}{path}",
                "download_link": f"{u.rstrip('/')}{path}?dl=1",
            }
            for u in urls
        ]
    else:
        bu = base_url(request)
        all_links = [
            {
                "domain": urlparse(bu).netloc if bu else "",
                "link": f"{bu}{path}",
                "download_link": f"{bu}{path}?dl=1",
            }
        ]
    return all_links[0]["link"], all_links[0]["download_link"], local_view, local_dl, all_links


def pw_hash(pw, salt=None, iters=150000):
    salt = salt or secrets.token_hex(8)
    return f"{salt}${hashlib.pbkdf2_hmac('sha256', pw.encode(), salt.encode(), iters).hex()}"


def pw_configured():
    return bool(ST.core.get("pw") or os.getenv("ADMIN_PASSWORD"))


def pw_check(pw):
    env = os.getenv("ADMIN_PASSWORD")
    if env and hmac.compare_digest(pw.encode(), env.encode()):
        return True
    stored = ST.core.get("pw")
    if stored and "$" in stored:
        salt, _ = stored.split("$", 1)
        return any(hmac.compare_digest(pw_hash(pw, salt, it), stored) for it in (150000, 60000))
    return False


def skey():
    return hashlib.sha256(
        (ST.core.get("sess_key", "") + "|" + (ST.core.get("pw") or "") + "|" + (os.getenv("ADMIN_PASSWORD") or "")).encode()
    ).digest()


def make_session():
    exp = str(int(time.time()) + int(ST.cfg.get("session_days", 7)) * 86400)
    return f"{exp}.{hmac.new(skey(), exp.encode(), 'sha256').hexdigest()}"


def authed(request):
    v = request.cookies.get("ay_sess", "")
    try:
        exp, sig = v.split(".", 1)
        return int(exp) > time.time() and hmac.compare_digest(sig, hmac.new(skey(), exp.encode(), "sha256").hexdigest())
    except Exception:
        return False


def req_key(request):
    k = request.headers.get("X-API-Key", "")
    if not k:
        auth = request.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            k = auth[7:].strip()
    return k or request.query.get("key", "")


def find_key(k):
    if not k:
        return None
    ks = str(k)
    for item in ST.cfg.get("api_keys") or []:
        if item.get("key") and hmac.compare_digest(ks, item["key"]):
            return item
    return None


def validate_key_obj(item):
    if not item:
        return "অনুমতি নেই (সঠিক API Key দিন)", 401
    if not item.get("enabled", True):
        return "এই API Key নিষ্ক্রিয় আছে", 403
    exp = int(item.get("expires_at") or 0)
    if exp > 0 and time.time() > exp:
        return "এই API Key-এর মেয়াদ শেষ", 403
    return "", 200


def check_key_limits(item, size):
    if not item:
        return "", 200
    mf = int(item.get("max_file_mb") or 0)
    if mf > 0 and size > mf * 1048576:
        return f"এই Key-এ ফাইল সর্বোচ্চ {mf} MB হতে হবে", 413
    qm = int(item.get("quota_mb") or 0)
    if qm > 0:
        used = int(item.get("used_bytes") or 0)
        if used + size > qm * 1048576:
            rem = max(0, qm * 1048576 - used)
            return f"এই Key-এর কোটা শেষ (বাকি {human(rem)})", 413
    return "", 200


async def record_key_usage(key_id, size):
    if not key_id:
        return
    for item in ST.cfg.get("api_keys") or []:
        if item.get("id") == key_id:
            item["used_bytes"] = int(item.get("used_bytes") or 0) + int(size)
            item["uploads"] = int(item.get("uploads") or 0) + 1
            state_write()
            try:
                await save_config()
            except Exception:
                pass
            break


def auth_api_or_session(request):
    k = req_key(request)
    if k:
        item = find_key(k)
        err, status = validate_key_obj(item)
        if err:
            return None, None, err, status
        return "key", item, "", 200
    if authed(request):
        return "session", None, "", 200
    return None, None, "অনুমতি নেই", 401


def set_cookie(resp, request):
    resp.set_cookie(
        "ay_sess", make_session(),
        max_age=int(ST.cfg.get("session_days", 7)) * 86400,
        httponly=True, samesite="Lax", secure=(req_scheme(request) == "https"), path="/",
    )


async def resolve_group(c, gid):
    gid_int = int(gid)
    if -1000000000000 < gid_int < 0:
        return types.InputPeerChat(-gid_int)
    try:
        return await c.get_input_entity(gid_int)
    except ValueError:
        pass
    cid = int(str(gid_int)[4:]) if str(gid_int).startswith("-100") else abs(gid_int)
    r = await c(functions.channels.GetChannelsRequest([types.InputChannel(cid, 0)]))
    ch = r.chats[0]
    return types.InputPeerChannel(ch.id, ch.access_hash)


async def tg_disconnect():
    for b in ST.bots:
        if b.get("client"):
            try:
                await b["client"].disconnect()
            except Exception:
                pass
    ST.bots = []
    ST.group_titles.clear()
    ST.meta_cache.clear()
    ST.name_idx.clear()
    ST.media_cache.clear()


async def find_cfg_msg(client, ent):
    pinned = None
    try:
        if isinstance(ent, types.InputPeerChannel):
            full = await client(functions.channels.GetFullChannelRequest(ent))
            pinned = full.full_chat.pinned_msg_id
        elif isinstance(ent, types.InputPeerChat):
            full = await client(functions.messages.GetFullChatRequest(ent.chat_id))
            pinned = full.full_chat.pinned_msg_id
    except Exception as e:
        log.warning("pinned lookup failed: %s", e)
    if pinned:
        m = await client.get_messages(ent, ids=pinned)
        if m and m.message and m.message.startswith(MARK):
            return m
    return None


def _decrypt_cfg_text(text):
    body = text.split("\n", 1)[1].strip() if "\n" in text else ""
    if not body:
        return None, False
    if body.startswith("{"):
        try:
            wrap = json.loads(body)
            enc_map = wrap.get("keys") or {}
            for tok in ST.core.get("bots") or []:
                ct = enc_map.get(token_tag(tok))
                if ct:
                    try:
                        return json.loads(_fernet("tok:" + tok).decrypt(ct.encode())), False
                    except (InvalidToken, ValueError):
                        pass
            for ct in enc_map.values():
                for f in fernets():
                    try:
                        return json.loads(f.decrypt(ct.encode())), True
                    except (InvalidToken, ValueError):
                        pass
        except ValueError:
            pass
    for f in fernets():
        try:
            return json.loads(f.decrypt(body.encode())), True
        except (InvalidToken, ValueError):
            continue
    return None, False


def _encrypt_cfg_text():
    payload = {
        "v": 3,
        "cfg": dict(ST.cfg),
        "bots": list(ST.core.get("bots") or []),
        "groups": list(ST.core.get("groups") or []),
        "public_urls": list(ST.core.get("public_urls") or []),
        "pw": ST.core.get("pw", ""),
    }
    raw = json.dumps(payload, ensure_ascii=False).encode()
    enc_map = {token_tag(tok): _fernet("tok:" + tok).encrypt(raw).decode() for tok in ST.core.get("bots") or []}
    return MARK + "\n" + json.dumps({"v": 3, "keys": enc_map})


async def load_config(recover_topology=False):
    ST.cfg_mids.clear()
    resave = False
    recovered_extra = False
    b0 = primary_bot()
    if not b0:
        return False

    remote = None
    for gid in ST.core.get("groups") or []:
        ent = b0["entities"].get(gid)
        if not ent:
            continue
        m = await find_cfg_msg(b0["client"], ent)
        if m:
            ST.cfg_mids[gid] = m.id
            if remote is None:
                remote, need_resave = _decrypt_cfg_text(m.message)
                resave = resave or need_resave
        else:
            resave = True

    if isinstance(remote, dict):
        cfg_in = remote.get("cfg") if "cfg" in remote else remote
        if isinstance(cfg_in, dict):
            ST.cfg = {**DEFAULTS, **{k: v for k, v in cfg_in.items() if k in DEFAULTS}}
            if cfg_in.get("api_key") and not ST.cfg.get("api_keys"):
                ST.cfg["api_keys"] = [{"id": "default", "name": "Default Key", "key": cfg_in["api_key"], "created": int(time.time())}]
            ST.cfg["api_keys"] = _normalize_all_keys(ST.cfg.get("api_keys"))
        if remote.get("pw") and not ST.core.get("pw"):
            ST.core["pw"] = remote["pw"]
            await core_save()
        if remote.get("public_urls") and not ST.core.get("public_urls"):
            ST.core["public_urls"] = parse_urls(remote["public_urls"])
        if recover_topology:
            for tok in remote.get("bots") or []:
                if tok not in ST.core["bots"]:
                    ST.core["bots"].append(tok)
                    recovered_extra = True
            for gid in remote.get("groups") or []:
                ng = norm_gid(gid)
                if ng and ng not in ST.core["groups"]:
                    ST.core["groups"].append(ng)
                    recovered_extra = True

    if ensure_secrets() or resave or len(ST.cfg_mids) < len([g for g in ST.core.get("groups", []) if g in b0["entities"]]):
        await save_config()
    state_write()
    return recovered_extra


async def save_config():
    b0 = primary_bot()
    if not b0:
        return False
    text = _encrypt_cfg_text()
    ok_any = False
    for gid in ST.core.get("groups") or []:
        bot = b0 if gid in b0["entities"] else next((b for b in active_bots() if gid in b["entities"]), None)
        if not bot:
            continue
        ent = bot["entities"][gid]
        mid = ST.cfg_mids.get(gid)
        if mid:
            try:
                await bot["client"].edit_message(ent, mid, text)
                ok_any = True
                continue
            except errors.MessageNotModifiedError:
                ok_any = True
                continue
            except Exception:
                pass
        try:
            m = await bot["client"].send_message(ent, text)
            try:
                await bot["client"].pin_message(ent, m.id, notify=False)
            except Exception:
                pass
            ST.cfg_mids[gid] = m.id
            ok_any = True
        except Exception as e:
            log.warning("config send failed in %s: %s", gid, e)
    return ok_any


async def persist_cfg():
    state_write()
    return await save_config()


async def _start_one_bot(idx, tok, api_id, api_hash, groups):
    slot = {"idx": idx, "token": tok, "client": None, "username": "", "me": None, "entities": {}, "error": ""}
    try:
        c = TelegramClient(StringSession(), api_id, api_hash, connection_retries=5, retry_delay=2, flood_sleep_threshold=120)
        await c.start(bot_token=tok)
        me = await c.get_me()
        slot["client"] = c
        slot["me"] = me
        slot["username"] = me.username or ""
        for gid in groups:
            try:
                ent = await resolve_group(c, gid)
                slot["entities"][gid] = ent
                if gid not in ST.group_titles:
                    try:
                        full_ent = await c.get_entity(ent)
                        ST.group_titles[gid] = getattr(full_ent, "title", "") or ""
                    except Exception:
                        pass
            except Exception as ge:
                slot["error"] = f"গ্রুপ {gid} অ্যাক্সেস ব্যর্থ: {ge}"
    except errors.FloodWaitError as e:
        slot["error"] = f"লগইন সীমা: {e.seconds} সেকেন্ড পর চেষ্টা করুন"
    except errors.ApiIdInvalidError:
        slot["error"] = "API ID / API Hash ভুল"
    except Exception as e:
        slot["error"] = f"বট লগইন ব্যর্থ: {e}"
    return slot


def _attach_bot_commands(bot_slot):
    c = bot_slot["client"]

    @c.on(events.NewMessage(pattern=r"^/link(?:@\w+)?(?:\s|$)"))
    async def on_link_cmd(event):
        gid = str(event.chat_id)
        if gid not in set(ST.core.get("groups") or []):
            return
        dedup = (gid, event.id)
        if dedup in ST.cmd_seen:
            return
        ST.cmd_seen.append(dedup)
        pb = primary_bot()
        if not pb or pb["token"] != bot_slot["token"]:
            return
        await handle_link_command(event, gid, bot_slot)


async def connect(recover_topology=False):
    async with ST.lock:
        await tg_disconnect()
        ST.error = ""
        try:
            api_id = int(cget("api_id", "0"))
        except ValueError:
            api_id = 0
        api_hash = cget("api_hash")
        bots = ST.core.get("bots") or []
        groups = ST.core.get("groups") or []

        if not (api_id and api_hash):
            ST.error = "API ID / API Hash সেট নেই"
            return
        if not bots:
            ST.error = "বট টোকেন সেট নেই"
            return
        if not groups:
            ST.error = "গ্রুপ আইডি সেট নেই"
            return

        ST.bots = list(await asyncio.gather(*[_start_one_bot(i, tok, api_id, api_hash, groups) for i, tok in enumerate(bots)]))
        if not active_bots():
            errs = [s["error"] for s in ST.bots if s.get("error")]
            ST.error = errs[0] if errs else "বট গ্রুপে কানেক্ট করতে পারেনি"
            return

        _attach_bot_commands(primary_bot())

        fresh_server = not bool(ST.cfg.get("link_secret"))
        if await load_config(recover_topology=(recover_topology or fresh_server)):
            await tg_disconnect()
            ST.bots = list(await asyncio.gather(*[
                _start_one_bot(i, tok, api_id, api_hash, ST.core["groups"]) for i, tok in enumerate(ST.core["bots"])
            ]))
            if active_bots():
                _attach_bot_commands(primary_bot())
            await save_config()
            state_write()

        for g, mid in ST.cfg_mids.items():
            ST.top[g] = max(ST.top.get(g, 0), mid or 0)
        ST.sem = asyncio.Semaphore(int(ST.cfg.get("concurrency", 3)))


async def boot():
    for _ in range(6):
        await connect(recover_topology=True)
        if ready() or not (cget("api_id") and cget("api_hash") and ST.core.get("bots") and ST.core.get("groups")):
            return
        await asyncio.sleep(15)


async def keepalive():
    while True:
        await asyncio.sleep(600)
        if not ST.cfg.get("keepalive", True):
            continue
        urls = ST.core.get("public_urls") or []
        target = (
            os.getenv("RENDER_EXTERNAL_URL")
            or (urls[0] if urls else "")
            or ST.cfg.get("last_base_url")
            or f"http://127.0.0.1:{PORT}"
        ).rstrip("/")
        try:
            async with aiohttp.ClientSession() as s:
                await s.get(target + "/healthz", timeout=aiohttp.ClientTimeout(total=15))
        except Exception:
            pass


async def _check_bot_group_perms(bot, gid):
    ent = bot["entities"][gid]
    client = bot["client"]
    me = bot.get("me") or await client.get_me()
    try:
        perms = await client.get_permissions(ent, me)
    except Exception as e:
        return f"{gid} ({str(e)[:45]})"

    if perms.is_creator:
        return ""
    if not perms.is_admin:
        return f"{gid} (অ্যাডমিন নয়)"

    is_broadcast = False
    if isinstance(ent, types.InputPeerChannel):
        try:
            ch = await client.get_entity(ent)
            is_broadcast = bool(getattr(ch, "broadcast", False))
        except Exception:
            pass

    miss = []
    if is_broadcast and not perms.post_messages:
        miss.append("Post")
    if not perms.delete_messages:
        miss.append("Delete")
    if not perms.pin_messages:
        miss.append("Pin")
    return f"{gid} ({'/'.join(miss)} নেই)" if miss else ""


async def diagnose():
    out = []
    add = lambda name, ok, detail="": out.append({"name": name, "ok": ok, "detail": detail})

    add("API ID / Hash", bool(cget("api_id") and cget("api_hash")),
        "সেট আছে" if cget("api_id") and cget("api_hash") else "সেট নেই")
    add("টেলিগ্রাম বট", bool(ST.core.get("bots")),
        f"{len(active_bots())}/{len(ST.core.get('bots') or [])}টি অনলাইন")
    add("টেলিগ্রাম গ্রুপ", bool(ST.core.get("groups")),
        f"{len(ST.core.get('groups') or [])}টি গ্রুপ")

    for i, b in enumerate(ST.bots):
        uname = ("@" + b["username"]) if b.get("username") else f"Bot #{i + 1}"
        if not b.get("client"):
            add(f"বট {uname}", False, b.get("error") or "লগইন ব্যর্থ")
            continue
        missing = [g for g in ST.core.get("groups", []) if g not in b["entities"]]
        if missing:
            add(f"বট {uname}", False, f"গ্রুপে অ্যাক্সেস নেই: {', '.join(missing)}")
            continue
        warns = [w for w in await asyncio.gather(*[_check_bot_group_perms(b, g) for g in ST.core.get("groups", [])]) if w]
        add(f"বট {uname}", not warns, "সব গ্রুপে অনুমতি ঠিক আছে" if not warns else "সমস্যা: " + ", ".join(warns))

    add("পিন করা সেটিংস", bool(ST.cfg_mids),
        f"{len(ST.cfg_mids)}টি গ্রুপে পিন আছে" if ST.cfg_mids else "নেই")
    return out


def build_caption(name, size, view_link, dl_link):
    return f"📁 {name} ({human(size)})\n🔗 {view_link}\n📥 {dl_link}"


def build_manifest_payload(name, size, mime, parts):
    compact = [[int(p["s"]), {str(k): int(v) for k, v in p["g"].items()}] for p in parts]
    raw = json.dumps({"v": 1, "n": name, "s": int(size), "m": mime, "p": compact},
                     separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(zlib.compress(raw, 9)).decode()


async def parse_manifest_msg(m, bot_client=None):
    if not m:
        return None
    txt = m.message or ""
    if MANIFEST_MARK not in txt:
        return None
    b64 = ""
    for line in txt.splitlines():
        if line.startswith(MANIFEST_MARK + ":"):
            b64 = line[len(MANIFEST_MARK) + 1:].strip()
            break
    if not b64 and m.file and bot_client:
        try:
            buf = io.BytesIO()
            await bot_client.download_media(m, file=buf)
            b64 = buf.getvalue().decode("utf-8", "ignore").strip()
        except Exception:
            return None
    if not b64:
        return None
    try:
        raw = zlib.decompress(base64.urlsafe_b64decode(b64.encode()))
        data = json.loads(raw)
        parts = [{"s": int(p[0]), "g": {str(k): int(v) for k, v in p[1].items()}} for p in data["p"]]
        mime = data.get("m") or "application/octet-stream"
        name = safe_name(data["n"], mime)
        if mime == "application/octet-stream":
            mime = guess_mime(name, mime)
        return {"name": name, "size": int(data["s"]), "mime": mime, "parts": parts}
    except Exception:
        return None


def is_ignored_msg(m):
    if not m or m.id in ST.cfg_mids.values():
        return True
    txt = m.message or ""
    return txt.startswith((MARK, BACKUP_MARK, CHUNK_MARK)) or ("\n" + CHUNK_MARK) in txt


def _index_record(rec, gid):
    if not rec:
        return
    if not rec.get("unique_link"):
        ST.name_idx[rec["name"]] = (gid, rec["id"])
        ST.name_idx[rec["name"].lower()] = (gid, rec["id"])
    else:
        ST.name_idx.setdefault(rec["name"], (gid, rec["id"]))
        ST.name_idx.setdefault(rec["name"].lower(), (gid, rec["id"]))
    ST.fallback_idx[rec["code"]] = (gid, rec["id"])
    ST.replicas.setdefault(rec["id"], {})[gid] = rec["id"]


async def msg_to_record(m, gid, bot_client=None):
    if is_ignored_msg(m):
        return None
    txt = m.message or ""
    um = UNIQUE_LINK_RE.search(txt)
    lm = LINK_CODE_RE.search(txt)

    if MANIFEST_MARK in txt:
        mf = await parse_manifest_msg(m, bot_client)
        if not mf:
            return None
        code = um.group(1) if um else (lm.group(1) if lm else encode_code(m.id))
        rec = {
            "id": m.id, "code": code, "name": mf["name"], "size": mf["size"], "mime": mf["mime"],
            "chunked": True, "parts": mf["parts"], "gmap": {gid: m.id},
            "is_photo": False, "unique_link": bool(um), "date": m.date.isoformat() if m.date else "",
        }
        _index_record(rec, gid)
        return rec

    if m.media and getattr(m, "file", None):
        f = m.file
        mime = f.mime_type or "application/octet-stream"
        is_photo = isinstance(m.media, types.MessageMediaPhoto)
        raw_name = f.name or (f"photo_{m.id}.jpg" if is_photo else f"file_{m.id}")
        name = safe_name(raw_name, mime)
        if mime == "application/octet-stream":
            mime = guess_mime(name, mime)
        code = um.group(1) if um else (lm.group(1) if lm else encode_code(m.id))
        rec = {
            "id": m.id, "code": code, "name": name, "size": f.size or 0, "mime": mime,
            "chunked": False, "parts": [{"s": f.size or 0, "g": {gid: m.id}}], "gmap": {gid: m.id},
            "is_photo": is_photo, "unique_link": bool(um), "date": m.date.isoformat() if m.date else "",
        }
        _index_record(rec, gid)
        return rec
    return None


def kind_of(mime, name=""):
    ext = os.path.splitext(name or "")[1].lower()
    if ext in APP_EXTS or mime in (
        "application/vnd.android.package-archive",
        "application/x-msdownload",
        "application/x-apple-diskimage",
        "application/vnd.debian.binary-package",
    ):
        return "app"
    for k in ("image", "video", "audio"):
        if mime.startswith(k + "/"):
            return k
    return "file"


async def find_top(client, ent, gid):
    top = max(ST.top.get(gid, 0), ST.cfg_mids.get(gid) or 0)
    cur, empty = top, 0
    while empty < 3:
        ms = await client.get_messages(ent, ids=list(range(cur + 1, cur + 101)))
        got = [m.id for m in ms if m]
        if got:
            top = max(got)
            cur, empty = top, 0
        else:
            cur += 100
            empty += 1
    ST.top[gid] = top
    return top


async def scan_group_messages(gid, limit=30, before=0, scan_cap=500, search="", kind=""):
    b0 = primary_bot()
    if not b0 or gid not in b0["entities"]:
        return [], 0
    ent = b0["entities"][gid]
    out = []
    try:
        scanned = 0
        kw = {"offset_id": before or 0}
        if search:
            kw["search"] = search
        async for m in b0["client"].iter_messages(ent, **kw):
            scanned += 1
            rec = await msg_to_record(m, gid, b0["client"])
            if rec:
                if search and search.lower() not in rec["name"].lower():
                    continue
                if kind and kind_of(rec["mime"], rec["name"]) != kind:
                    continue
                out.append(rec)
            if len(out) >= limit or scanned >= scan_cap:
                return out, m.id
        return out, 0
    except Exception:
        pass

    if search:
        return [], 0

    out, scanned = [], 0
    cur = (before - 1) if before else await find_top(b0["client"], ent, gid)
    while cur > 0 and len(out) < limit and scanned < scan_cap:
        ids = list(range(cur, max(cur - 100, 0), -1))
        for m in await b0["client"].get_messages(ent, ids=ids):
            rec = await msg_to_record(m, gid, b0["client"])
            if rec and (not kind or kind_of(rec["mime"], rec["name"]) == kind):
                out.append(rec)
        cur -= 100
        scanned += 100
    out.sort(key=lambda r: -r["id"])
    if len(out) > limit:
        out = out[:limit]
        return out, out[-1]["id"]
    return out, (cur + 1 if cur > 0 else 0)


async def rebuild_fallback_index(scan_cap=1200):
    now = time.time()
    if now - ST.fallback_at < 20:
        return
    ST.fallback_at = now
    for gid in ST.core.get("groups") or []:
        await scan_group_messages(gid, limit=300, before=0, scan_cap=scan_cap)


async def _fetch_by_gid_mid(gid, mid):
    for b in active_bots():
        if gid in b["entities"]:
            m = await b["client"].get_messages(b["entities"][gid], ids=mid)
            rec = await msg_to_record(m, gid, b["client"])
            if rec:
                return rec
    return None


async def resolve_by_code(code):
    now = time.time()
    cached = ST.meta_cache.get("c:" + code)
    if cached and now - cached[0] < 30:
        return cached[1]

    b0 = primary_bot()
    pg = primary_group()
    if not b0 or not pg:
        return None

    rec = None
    mid = decode_code(code)
    if mid:
        m = await b0["client"].get_messages(b0["entities"][pg], ids=mid)
        rec = await msg_to_record(m, pg, b0["client"])

    if not rec:
        hit = ST.fallback_idx.get(code)
        if not hit:
            await rebuild_fallback_index()
            hit = ST.fallback_idx.get(code)
        if hit:
            rec = await _fetch_by_gid_mid(hit[0], hit[1])

    if rec:
        if len(ST.meta_cache) > 800:
            ST.meta_cache.clear()
        ST.meta_cache["c:" + code] = (now, rec)
    return rec


async def resolve_by_name(filename, use_cache=True):
    now = time.time()
    filename = filename.strip()
    if not filename:
        return None

    if use_cache:
        for key in ("n:" + filename, "n:" + filename.lower()):
            cached = ST.meta_cache.get(key)
            if cached and now - cached[0] < 30:
                return cached[1]

    hit = ST.name_idx.get(filename) or ST.name_idx.get(filename.lower())
    if hit:
        rec = await _fetch_by_gid_mid(hit[0], hit[1])
        if rec and rec["name"].lower() == filename.lower():
            ST.meta_cache["n:" + filename] = (now, rec)
            return rec
        ST.name_idx.pop(filename, None)
        ST.name_idx.pop(filename.lower(), None)

    b0 = primary_bot()
    pg = primary_group()
    if not b0 or not pg:
        return None

    await scan_group_messages(pg, limit=80, before=0, scan_cap=120)
    hit = ST.name_idx.get(filename) or ST.name_idx.get(filename.lower())
    if hit:
        rec = await _fetch_by_gid_mid(hit[0], hit[1])
        if rec and rec["name"].lower() == filename.lower():
            ST.meta_cache["n:" + filename] = (now, rec)
            return rec

    stem = os.path.splitext(filename)[0]
    for gid in ST.core.get("groups") or []:
        if gid not in b0["entities"]:
            continue
        for q in dict.fromkeys([filename, stem]):
            if not q:
                continue
            try:
                matches = []
                async for m in b0["client"].iter_messages(b0["entities"][gid], search=q, limit=25):
                    rec = await msg_to_record(m, gid, b0["client"])
                    if rec and rec["name"].lower() == filename.lower():
                        matches.append(rec)
                if matches:
                    chosen = next((r for r in reversed(matches) if not r.get("unique_link")), matches[-1])
                    ST.meta_cache["n:" + filename] = (now, chosen)
                    return chosen
            except Exception:
                pass

    await rebuild_fallback_index(scan_cap=1500)
    hit = ST.name_idx.get(filename) or ST.name_idx.get(filename.lower())
    if hit:
        rec = await _fetch_by_gid_mid(hit[0], hit[1])
        if rec:
            ST.meta_cache["n:" + filename] = (now, rec)
            return rec
    return None


async def is_duplicate_name(name):
    existing = await resolve_by_name(name, use_cache=False)
    return existing is not None


async def resolve_target(target, msg_id=None):
    target = unquote((target or "").strip("/"))
    if msg_id and str(msg_id).isdigit():
        pg = primary_group()
        if pg:
            rec = await _fetch_by_gid_mid(pg, int(msg_id))
            if rec:
                return rec

    if "/" in target:
        first, rest = target.split("/", 1)
        if CODE_RE.fullmatch(first) and decode_code(first.split(".")[0]):
            rec = await resolve_by_code(first.split(".")[0])
            if rec:
                return rec
        return await resolve_by_name(os.path.basename(rest))

    m = CODE_RE.fullmatch(target)
    if m and decode_code(m[1]):
        rec = await resolve_by_code(m[1])
        if rec:
            return rec

    return await resolve_by_name(target)


class BodyReader:
    def __init__(self, content, size, name):
        self.content, self.left, self.name = content, size, name

    async def read(self, n=-1):
        n = self.left if n is None or n < 0 else min(n, self.left)
        if n <= 0:
            return b""
        try:
            data = await self.content.readexactly(n)
        except asyncio.IncompleteReadError as e:
            data = e.partial
        self.left -= len(data)
        return data


def next_bot(gid=None):
    ab = active_bots()
    if not ab:
        return None
    groups = ST.core.get("groups") or []
    full = [b for b in ab if all(g in b["entities"] for g in groups)]
    pool = full if full else ([b for b in ab if gid in b["entities"]] if gid else ab)
    if not pool:
        pool = ab
    ST.bot_rr = (ST.bot_rr + 1) % len(pool)
    return pool[ST.bot_rr]


def _input_media_from_msg(msg):
    if getattr(msg, "document", None):
        d = msg.document
        return types.InputMediaDocument(id=types.InputDocument(
            id=d.id, access_hash=d.access_hash, file_reference=d.file_reference))
    if getattr(msg, "photo", None):
        p = msg.photo
        return types.InputMediaPhoto(id=types.InputPhoto(
            id=p.id, access_hash=p.access_hash, file_reference=p.file_reference))
    return None


async def _replicate_to_other_groups(bot, src_gid, src_msg, caption):
    gmap = {src_gid: src_msg.id}
    im = _input_media_from_msg(src_msg)
    for gid in ST.core.get("groups") or []:
        if gid == src_gid:
            continue
        if gid in bot["entities"]:
            try:
                if im:
                    r = await bot["client"](functions.messages.SendMediaRequest(
                        peer=bot["entities"][gid], media=im, message=caption,
                        random_id=random.randrange(-2 ** 63, 2 ** 63)))
                    for u in getattr(r, "updates", []):
                        if isinstance(u, (types.UpdateNewMessage, types.UpdateNewChannelMessage)) and getattr(u.message, "media", None):
                            gmap[gid] = u.message.id
                            break
                else:
                    sent = await bot["client"].send_file(bot["entities"][gid], src_msg.media, caption=caption)
                    gmap[gid] = sent.id
                continue
            except Exception as e:
                log.warning("replication to %s failed: %s", gid, e)

        alt_bot = next((b for b in active_bots() if gid in b["entities"] and b is not bot), None)
        if alt_bot:
            try:
                buf = io.BytesIO()
                await bot["client"].download_media(src_msg, file=buf)
                buf.seek(0)
                buf.name = getattr(getattr(src_msg, "file", None), "name", None) or "file"
                sent = await alt_bot["client"].send_file(alt_bot["entities"][gid], buf, caption=caption, force_document=True)
                gmap[gid] = sent.id
            except Exception as e:
                log.warning("cross-bot replication to %s failed: %s", gid, e)
    return gmap


async def _send_uploaded_doc(bot, gid, handle, name, mime, caption):
    media = types.InputMediaUploadedDocument(
        file=handle, mime_type=mime, force_file=True,
        attributes=[types.DocumentAttributeFilename(name)])
    r = await bot["client"](functions.messages.SendMediaRequest(
        peer=bot["entities"][gid], media=media, message=caption,
        random_id=random.randrange(-2 ** 63, 2 ** 63)))
    for u in getattr(r, "updates", []):
        if isinstance(u, (types.UpdateNewMessage, types.UpdateNewChannelMessage)) and getattr(u.message, "media", None):
            return u.message
    raise RuntimeError("টেলিগ্রাম থেকে মেসেজ আইডি পাওয়া যায়নি")


async def _upload_single_to_groups(request, src, size, name, mime):
    pg = primary_group()
    bot = next_bot(pg)
    if not bot or pg not in bot["entities"]:
        bot = primary_bot()
    is_dup = await is_duplicate_name(name)
    async with ST.sem:
        handle = await bot["client"].upload_file(src, file_size=size, file_name=name, part_size_kb=512)
        msg = await _send_uploaded_doc(bot, pg, handle, name, mime, f"📁 {name} ({human(size)})")
    code = encode_code(msg.id)
    view_link, dl_link, local_view, local_dl, all_links = make_links(request, code, name, unique=is_dup)
    caption = build_caption(name, size, view_link, dl_link) if ST.cfg.get("caption", True) else f"🔗 {view_link}\n📥 {dl_link}"
    try:
        await bot["client"].edit_message(bot["entities"][pg], msg.id, caption, link_preview=False)
    except Exception:
        pass
    gmap = await _replicate_to_other_groups(bot, pg, msg, caption)
    ST.top[pg] = max(ST.top.get(pg, 0), msg.id)
    if not is_dup:
        ST.name_idx[name] = (pg, msg.id)
        ST.name_idx[name.lower()] = (pg, msg.id)
    else:
        ST.name_idx.setdefault(name, (pg, msg.id))
        ST.name_idx.setdefault(name.lower(), (pg, msg.id))
    ST.fallback_idx[code] = (pg, msg.id)
    ST.replicas[msg.id] = gmap
    ST.meta_cache.pop("n:" + name, None)
    ST.meta_cache.pop("n:" + name.lower(), None)
    ST.stats = (0, None)
    ST.counters["uploads"] += 1
    ST.counters["upload_bytes"] += size
    return {
        "ok": True, "id": msg.id, "code": code, "name": name, "size": size, "mime": mime,
        "chunks": 1, "groups": len(gmap), "unique_link": is_dup,
        "link": view_link, "download_link": dl_link,
        "local_link": local_view, "local_download_link": local_dl,
        "links": all_links, "status": 200,
    }


async def _upload_part_to_groups(src, size, orig_name, part_idx, total_parts_hint=0):
    pg = primary_group()
    bot = next_bot(pg)
    if not bot or pg not in bot["entities"]:
        bot = primary_bot()
    part_name = f"{orig_name}.part{part_idx + 1:03d}"
    label = f"{part_idx + 1}/{total_parts_hint}" if total_parts_hint else f"#{part_idx + 1}"
    caption = f"📦 {orig_name} [{label}]\n{CHUNK_MARK}"
    async with ST.sem:
        handle = await bot["client"].upload_file(src, file_size=size, file_name=part_name, part_size_kb=512)
        msg = await _send_uploaded_doc(bot, pg, handle, part_name, "application/octet-stream", caption)
    gmap = await _replicate_to_other_groups(bot, pg, msg, caption)
    ST.top[pg] = max(ST.top.get(pg, 0), msg.id)
    return {"s": size, "g": gmap}


async def _finalize_manifest(request, name, size, mime, parts):
    bot = primary_bot()
    pg = primary_group()
    is_dup = await is_duplicate_name(name)
    payload = build_manifest_payload(name, size, mime, parts)
    m = await bot["client"].send_message(bot["entities"][pg], f"📁 {name} ({human(size)})\n{MANIFEST_MARK}")
    code = encode_code(m.id)
    view_link, dl_link, local_view, local_dl, all_links = make_links(request, code, name, unique=is_dup)
    header = build_caption(name, size, view_link, dl_link)
    full_txt = f"{header}\n{MANIFEST_MARK}:{payload}"

    attached_doc = False
    if len(full_txt) <= 3950:
        try:
            await bot["client"].edit_message(bot["entities"][pg], m.id, full_txt, link_preview=False)
        except Exception:
            pass
    else:
        try:
            await bot["client"].delete_messages(bot["entities"][pg], [m.id])
        except Exception:
            pass
        bio = io.BytesIO(payload.encode("utf-8"))
        bio.name = f"{name}.aym"
        m = await bot["client"].send_file(bot["entities"][pg], bio, force_document=True, caption=f"{header}\n{MANIFEST_MARK}")
        code = encode_code(m.id)
        view_link, dl_link, local_view, local_dl, all_links = make_links(request, code, name, unique=is_dup)
        header = build_caption(name, size, view_link, dl_link)
        await bot["client"].edit_message(bot["entities"][pg], m.id, f"{header}\n{MANIFEST_MARK}", link_preview=False)
        attached_doc = True

    rep_map = {pg: m.id}
    for gid in ST.core.get("groups") or []:
        if gid == pg:
            continue
        rbot = bot if gid in bot["entities"] else next((b for b in active_bots() if gid in b["entities"]), None)
        if not rbot:
            continue
        try:
            if attached_doc:
                bio_r = io.BytesIO(payload.encode("utf-8"))
                bio_r.name = f"{name}.aym"
                rm = await rbot["client"].send_file(rbot["entities"][gid], bio_r, caption=f"{header}\n{MANIFEST_MARK}", force_document=True)
            else:
                rm = await rbot["client"].send_message(rbot["entities"][gid], full_txt, link_preview=False)
            rep_map[gid] = rm.id
        except Exception as e:
            log.warning("manifest replicate failed: %s", e)

    ST.top[pg] = max(ST.top.get(pg, 0), m.id)
    if not is_dup:
        ST.name_idx[name] = (pg, m.id)
        ST.name_idx[name.lower()] = (pg, m.id)
    else:
        ST.name_idx.setdefault(name, (pg, m.id))
        ST.name_idx.setdefault(name.lower(), (pg, m.id))
    ST.fallback_idx[code] = (pg, m.id)
    ST.replicas[m.id] = rep_map
    ST.meta_cache.pop("n:" + name, None)
    ST.meta_cache.pop("n:" + name.lower(), None)
    ST.stats = (0, None)
    ST.counters["uploads"] += 1
    ST.counters["upload_bytes"] += size
    return {
        "ok": True, "id": m.id, "code": code, "name": name, "size": size, "mime": mime,
        "chunks": len(parts), "groups": len(rep_map), "unique_link": is_dup,
        "link": view_link, "download_link": dl_link,
        "local_link": local_view, "local_download_link": local_dl,
        "links": all_links, "status": 200,
    }


def blocked(name):
    ext = os.path.splitext(name)[1].lower().lstrip(".")
    return ext in {e for e in ST.cfg.get("blocked_ext", "").split(",") if e}


def err_item(name, error, status):
    return {"ok": False, "name": name, "error": error, "status": status}


def _clean_mime(name0, ctype):
    if ctype in ("", "application/x-www-form-urlencoded", "multipart/form-data", "application/octet-stream"):
        return guess_mime(name0)
    return guess_mime(name0, ctype)


def upload_reply(request, results):
    good = [r for r in results if r.get("ok")]
    if request.query.get("format") == "text":
        key = "download_link" if request.query.get("dl") in ("1", "true") else "link"
        return web.Response(
            text="\n".join(r[key] for r in good) + ("\n" if good else ""),
            status=200 if good else (results[0].get("status", 400) if results else 400),
            content_type="text/plain", charset="utf-8",
        )
    items = [{k: v for k, v in r.items() if k != "status"} for r in results]
    body = {"ok": bool(good) and len(good) == len(results), "count": len(good), "files": items}
    if len(items) == 1:
        body.update(items[0])
    status = 200 if (len(good) == len(results) and good) else (207 if good else (results[0].get("status", 400) if results else 400))
    if not good:
        body["error"] = items[0].get("error", "ফাইল পাওয়া যায়নি") if items else "কোনো ফাইল পাঠানো হয়নি"
    return jr(body, status)


async def upload_raw(request, key_obj=None):
    size = request.content_length
    if not size:
        return jr({"ok": False, "error": "Content-Length লাগবে"}, 411)
    if size > max_bytes():
        return jr({"ok": False, "error": f"সর্বোচ্চ {ST.cfg['max_size_mb']} MB"}, 413)
    kerr, kst = check_key_limits(key_obj, size)
    if kerr:
        return jr({"ok": False, "error": kerr}, kst)
    raw = request.headers.get("X-Filename") or request.query.get("name") or "file"
    name0 = unquote(raw)
    mime = _clean_mime(name0, request.headers.get("X-Mime") or request.content_type or "")
    name = safe_name(name0, mime)
    if blocked(name):
        return upload_reply(request, [err_item(name, "এই ধরনের ফাইল নিষিদ্ধ", 415)])

    csize = chunk_bytes_limit()
    try:
        if size <= csize:
            res = await _upload_single_to_groups(request, BodyReader(request.content, size, name), size, name, mime)
        else:
            total_parts = (size + csize - 1) // csize
            parts, rem, idx = [], size, 0
            while rem > 0:
                ps = min(csize, rem)
                parts.append(await _upload_part_to_groups(BodyReader(request.content, ps, f"{name}.p{idx}"), ps, name, idx, total_parts))
                rem -= ps
                idx += 1
            res = await _finalize_manifest(request, name, size, mime, parts)
        if res.get("ok") and key_obj:
            await record_key_usage(key_obj["id"], size)
        return upload_reply(request, [res])
    except errors.FloodWaitError as e:
        return upload_reply(request, [err_item(name, f"টেলিগ্রাম লিমিট: {e.seconds} সেকেন্ড পর চেষ্টা করুন", 429)])
    except Exception as e:
        log.exception("raw upload failed")
        return upload_reply(request, [err_item(name, f"আপলোড ব্যর্থ: {e}", 502)])


async def upload_multipart(request, who, key_obj=None):
    results, authorised = [], bool(who)
    reader = await request.multipart()
    limit, csize = max_bytes(), chunk_bytes_limit()

    while True:
        part = await reader.next()
        if part is None:
            break
        if part.filename is None:
            if part.name == "key":
                kval = (await part.read(decode=True)).decode("utf-8", "ignore").strip()
                kfound = find_key(kval)
                kerr, kst = validate_key_obj(kfound)
                if not kerr:
                    authorised = True
                    key_obj = kfound
                elif not authorised:
                    await part.release()
                    return jr({"ok": False, "error": kerr}, kst)
            else:
                await part.release()
            continue
        if not authorised:
            await part.release()
            return jr({"ok": False, "error": "অনুমতি নেই (সঠিক API Key দিন)"}, 401)
        if key_obj and not ST.cfg.get("api_upload", True):
            await part.release()
            return jr({"ok": False, "error": "API আপলোড বন্ধ আছে"}, 403)

        name0 = part.filename or unquote(request.headers.get("X-Filename") or "") or "file"
        mime = _clean_mime(name0, part.headers.get("Content-Type", ""))
        name = safe_name(name0, mime)
        if blocked(name):
            await part.release()
            results.append(err_item(name, "এই ধরনের ফাইল নিষিদ্ধ", 415))
            continue

        total_size, too_big, key_err_msg, key_err_st, chunks = 0, False, "", 413, []
        cur_fd, cur_tmp = tempfile.mkstemp(prefix="ayup_")
        cur_f = os.fdopen(cur_fd, "wb")
        cur_len = 0
        try:
            while True:
                data = await part.read_chunk(1024 * 1024)
                if not data:
                    break
                mv, pos = memoryview(data), 0
                while pos < len(mv):
                    take = min(csize - cur_len, len(mv) - pos)
                    cur_f.write(mv[pos:pos + take])
                    cur_len += take
                    total_size += take
                    pos += take
                    if total_size > limit:
                        too_big = True
                        break
                    kerr, kst = check_key_limits(key_obj, total_size)
                    if kerr:
                        key_err_msg, key_err_st = kerr, kst
                        break
                    if cur_len == csize:
                        cur_f.close()
                        chunks.append(await _upload_part_to_groups(cur_tmp, cur_len, name, len(chunks)))
                        os.remove(cur_tmp)
                        cur_fd, cur_tmp = tempfile.mkstemp(prefix="ayup_")
                        cur_f = os.fdopen(cur_fd, "wb")
                        cur_len = 0
                if too_big or key_err_msg:
                    break

            cur_f.close()
            if too_big:
                results.append(err_item(name, f"সর্বোচ্চ {ST.cfg['max_size_mb']} MB", 413))
                break
            if key_err_msg:
                results.append(err_item(name, key_err_msg, key_err_st))
                break
            if total_size == 0:
                results.append(err_item(name, "ফাইল খালি", 400))
                continue
            if not chunks:
                res = await _upload_single_to_groups(request, cur_tmp, cur_len, name, mime)
            else:
                if cur_len > 0:
                    chunks.append(await _upload_part_to_groups(cur_tmp, cur_len, name, len(chunks)))
                res = await _finalize_manifest(request, name, total_size, mime, chunks)
            if res.get("ok") and key_obj:
                await record_key_usage(key_obj["id"], total_size)
            results.append(res)
        except errors.FloodWaitError as e:
            results.append(err_item(name, f"টেলিগ্রাম লিমিট: {e.seconds} সেকেন্ড পর চেষ্টা করুন", 429))
        except Exception as e:
            log.exception("multipart upload failed")
            results.append(err_item(name, f"আপলোড ব্যর্থ: {e}", 502))
        finally:
            try:
                if not cur_f.closed:
                    cur_f.close()
            except Exception:
                pass
            try:
                os.remove(cur_tmp)
            except OSError:
                pass

    if not authorised:
        return jr({"ok": False, "error": "অনুমতি নেই (সঠিক API Key দিন)"}, 401)
    return upload_reply(request, results)


async def h_upload(request):
    who, key_obj, aerr, ast = auth_api_or_session(request)
    multipart = request.content_type.startswith("multipart/")
    if not who and not multipart:
        return jr({"ok": False, "error": aerr}, ast)
    if who == "key" and not ST.cfg.get("api_upload", True):
        return jr({"ok": False, "error": "API আপলোড বন্ধ আছে"}, 403)
    if not ready():
        return jr({"ok": False, "error": ST.error or "সার্ভার প্রস্তুত নয়"}, 503)
    if multipart:
        if not who and not ST.cfg.get("api_upload", True):
            return jr({"ok": False, "error": "API আপলোড বন্ধ আছে"}, 403)
        return await upload_multipart(request, who, key_obj)
    return await upload_raw(request, key_obj)


def _sign_receipt(upload_id, part_idx, part_dict):
    raw = json.dumps({"u": upload_id, "i": part_idx, "s": part_dict["s"], "g": part_dict["g"]}, separators=(",", ":")).encode()
    b64 = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    sig = hmac.new(ST.cfg["link_secret"].encode(), b64.encode(), "sha256").hexdigest()[:16]
    return f"{b64}.{sig}"


def _verify_receipt(upload_id, part_idx, token):
    try:
        b64, sig = str(token).split(".", 1)
        exp = hmac.new(ST.cfg["link_secret"].encode(), b64.encode(), "sha256").hexdigest()[:16]
        if not hmac.compare_digest(sig, exp):
            return None
        d = json.loads(base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4)))
        if d.get("u") != upload_id or int(d.get("i", -1)) != part_idx:
            return None
        return {"s": int(d["s"]), "g": {str(k): int(v) for k, v in d["g"].items()}}
    except Exception:
        return None


def _save_upload_session(up):
    try:
        os.makedirs(UPLOAD_DIR, exist_ok=True)
        with open(os.path.join(UPLOAD_DIR, up["id"] + ".json"), "w", encoding="utf-8") as f:
            json.dump(up, f)
    except Exception:
        pass


def _load_upload_session(uid):
    if not re.fullmatch(r"up_[0-9a-f]{16,32}", uid or ""):
        return None
    if uid in ST.uploads:
        return ST.uploads[uid]
    p = os.path.join(UPLOAD_DIR, uid + ".json")
    if os.path.isfile(p):
        try:
            with open(p, encoding="utf-8") as f:
                up = json.load(f)
            ST.uploads[uid] = up
            return up
        except Exception:
            pass
    return None


def _del_upload_session(uid):
    ST.uploads.pop(uid, None)
    try:
        os.remove(os.path.join(UPLOAD_DIR, uid + ".json"))
    except OSError:
        pass


async def h_upload_init(request):
    who, key_obj, aerr, ast = auth_api_or_session(request)
    if not who:
        return jr({"ok": False, "error": aerr}, ast)
    if who == "key" and not ST.cfg.get("api_upload", True):
        return jr({"ok": False, "error": "API আপলোড বন্ধ আছে"}, 403)
    if not ready():
        return jr({"ok": False, "error": ST.error or "সার্ভার প্রস্তুত নয়"}, 503)

    d = await request.json()
    name0 = str(d.get("name") or "file")
    size = int(d.get("size") or 0)
    if size <= 0:
        return jr({"ok": False, "error": "ফাইল সাইজ সঠিক নয়"}, 400)
    if size > max_bytes():
        return jr({"ok": False, "error": f"সর্বোচ্চ {ST.cfg['max_size_mb']} MB"}, 413)
    kerr, kst = check_key_limits(key_obj, size)
    if kerr:
        return jr({"ok": False, "error": kerr}, kst)
    mime = _clean_mime(name0, str(d.get("mime") or ""))
    name = safe_name(name0, mime)
    if blocked(name):
        return jr({"ok": False, "error": "এই ধরনের ফাইল নিষিদ্ধ"}, 415)

    csize = chunk_bytes_limit()
    req_csize = int(d.get("chunk_size") or 0)
    if 5 * 1024 * 1024 <= req_csize <= 500 * 1024 * 1024:
        csize = req_csize
    total_parts = (size + csize - 1) // csize
    uid = "up_" + secrets.token_hex(12)
    up = {
        "id": uid, "name": name, "size": size, "mime": mime, "chunk_size": csize,
        "total_parts": total_parts, "parts": {}, "created": int(time.time()),
        "key_id": key_obj["id"] if key_obj else "",
    }
    ST.uploads[uid] = up
    _save_upload_session(up)
    return jr({
        "ok": True, "upload_id": uid, "name": name, "chunk_size": csize,
        "total_parts": total_parts, "uploaded_parts": [],
    })


async def h_upload_status(request):
    who, _, aerr, ast = auth_api_or_session(request)
    if not who:
        return jr({"ok": False, "error": aerr}, ast)
    uid = request.query.get("id", "")
    up = _load_upload_session(uid)
    if not up:
        return jr({"ok": False, "error": "আপলোড সেশন পাওয়া যায়নি"}, 404)
    return jr({
        "ok": True, "upload_id": uid, "total_parts": up["total_parts"],
        "chunk_size": up["chunk_size"], "uploaded_parts": sorted(int(k) for k in up["parts"]),
    })


async def h_upload_chunk(request):
    who, _, aerr, ast = auth_api_or_session(request)
    if not who:
        return jr({"ok": False, "error": aerr}, ast)
    if who == "key" and not ST.cfg.get("api_upload", True):
        return jr({"ok": False, "error": "API আপলোড বন্ধ আছে"}, 403)
    if not ready():
        return jr({"ok": False, "error": ST.error or "সার্ভার প্রস্তুত নয়"}, 503)

    uid = request.query.get("id") or request.headers.get("X-Upload-Id", "")
    try:
        pidx = int(request.query.get("part") or request.headers.get("X-Part-Index", "-1"))
    except ValueError:
        pidx = -1
    if pidx < 0 or not re.fullmatch(r"up_[0-9a-f]{16,32}", uid):
        return jr({"ok": False, "error": "ভুল upload_id বা part index"}, 400)

    psize = request.content_length
    if not psize or psize <= 0:
        return jr({"ok": False, "error": "Content-Length লাগবে"}, 411)

    up = _load_upload_session(uid)
    name = up["name"] if up else safe_name(unquote(request.headers.get("X-Filename") or "file"))
    total_parts = up["total_parts"] if up else int(request.headers.get("X-Total-Parts", "0") or 0)

    if up and str(pidx) in up["parts"]:
        return jr({"ok": True, "part": pidx, "receipt": _sign_receipt(uid, pidx, up["parts"][str(pidx)]), "cached": True})

    try:
        part_info = await _upload_part_to_groups(BodyReader(request.content, psize, f"{name}.p{pidx}"), psize, name, pidx, total_parts)
    except errors.FloodWaitError as e:
        return jr({"ok": False, "error": f"টেলিগ্রাম লিমিট: {e.seconds} সেকেন্ড পর চেষ্টা করুন"}, 429)
    except Exception as e:
        return jr({"ok": False, "error": f"অংশ আপলোড ব্যর্থ: {e}"}, 502)

    if up:
        up["parts"][str(pidx)] = part_info
        _save_upload_session(up)
    return jr({"ok": True, "part": pidx, "receipt": _sign_receipt(uid, pidx, part_info)})


async def h_upload_complete(request):
    who, key_obj, aerr, ast = auth_api_or_session(request)
    if not who:
        return jr({"ok": False, "error": aerr}, ast)
    if who == "key" and not ST.cfg.get("api_upload", True):
        return jr({"ok": False, "error": "API আপলোড বন্ধ আছে"}, 403)
    if not ready():
        return jr({"ok": False, "error": ST.error or "সার্ভার প্রস্তুত নয়"}, 503)

    d = await request.json()
    uid = str(d.get("upload_id") or "")
    up = _load_upload_session(uid)
    receipts = d.get("parts") or []

    if up:
        name, size, mime, total_parts = up["name"], up["size"], up["mime"], up["total_parts"]
        parts_map = dict(up["parts"])
        key_id = (key_obj["id"] if key_obj else "") or up.get("key_id", "")
    else:
        name = safe_name(str(d.get("name") or "file"), str(d.get("mime") or ""))
        size = int(d.get("size") or 0)
        mime = _clean_mime(name, str(d.get("mime") or ""))
        total_parts = len(receipts)
        parts_map = {}
        key_id = key_obj["id"] if key_obj else ""

    if total_parts <= 0:
        return jr({"ok": False, "error": "কোনো অংশ পাওয়া যায়নি"}, 400)

    for idx, tok in enumerate(receipts):
        if str(idx) not in parts_map and tok:
            v = _verify_receipt(uid, idx, tok)
            if v:
                parts_map[str(idx)] = v

    if len(parts_map) != total_parts:
        missing = [i for i in range(total_parts) if str(i) not in parts_map]
        return jr({"ok": False, "error": f"সব অংশ আপলোড হয়নি (বাকি: {len(missing)}টি)", "missing": missing[:20]}, 400)

    try:
        res = await _finalize_manifest(request, name, size, mime, [parts_map[str(i)] for i in range(total_parts)])
    except Exception as e:
        return jr({"ok": False, "error": f"ফাইনাল সেভ ব্যর্থ: {e}"}, 502)

    if res.get("ok") and key_id:
        await record_key_usage(key_id, size)
    _del_upload_session(uid)
    return upload_reply(request, [res])


async def h_upload_info(request):
    u = base_url(request)
    return jr({
        "ok": True,
        "service": "Ay Storage Server",
        "version": VERSION,
        "ready": ready(),
        "bots": len(active_bots()),
        "groups": len(ST.core.get("groups") or []),
        "max_size_mb": ST.cfg.get("max_size_mb"),
        "chunk_size_mb": ST.cfg.get("chunk_size_mb"),
        "key_required": True,
        "endpoints": {
            "upload": f"{u}/upload",
            "resumable_init": f"{u}/upload/init",
            "resumable_chunk": f"{u}/upload/chunk?id=<id>&part=<0..>",
            "resumable_complete": f"{u}/upload/complete",
            "list": f"{u}/list?limit=30&before=0",
            "delete": f"{u}/delete/<id>",
        },
        "link_formats": {"view_or_stream": f"{u}/f/<filename>", "direct_download": f"{u}/f/<filename>?dl=1"},
    })


async def handle_link_command(event, gid, bot_slot):
    if not event.is_reply:
        await event.reply("ℹ️ যেকোনো ফাইলে রিপ্লাই দিয়ে `/link` লিখুন।", parse_mode="md")
        return
    replied = await event.get_reply_message()
    if not replied:
        await event.reply("❌ মূল মেসেজ পাওয়া যায়নি।")
        return
    txt = replied.message or ""
    if CHUNK_MARK in txt:
        await event.reply("ℹ️ এটি ফাইলের অংশ। সম্পূর্ণ ফাইলের ম্যানিফেস্ট মেসেজে `/link` দিন।")
        return
    if not (replied.media and getattr(replied, "file", None)):
        await event.reply("❌ এটি কোনো ফাইল বা মিডিয়া নয়।")
        return

    f = replied.file
    mime = f.mime_type or "application/octet-stream"
    is_photo = isinstance(replied.media, types.MessageMediaPhoto)
    name = safe_name(f.name or (f"photo_{replied.id}.jpg" if is_photo else f"file_{replied.id}"), mime)
    size = f.size or 0
    pg = primary_group()
    if not pg:
        await event.reply("❌ প্রাইমারি গ্রুপ পাওয়া যায়নি।")
        return

    existing = await resolve_by_name(name, use_cache=False)
    is_dup = bool(existing and existing["id"] != replied.id)

    if gid == pg:
        mid_primary = replied.id
        code = encode_code(mid_primary)
        vl, dl, _, _, _ = make_links(None, code, name, unique=is_dup)
        gmap = await _replicate_to_other_groups(bot_slot, pg, replied, build_caption(name, size, vl, dl))
    else:
        try:
            im = _input_media_from_msg(replied)
            if im:
                r = await bot_slot["client"](functions.messages.SendMediaRequest(
                    peer=bot_slot["entities"][pg], media=im, message=f"📁 {name} ({human(size)})",
                    random_id=random.randrange(-2 ** 63, 2 ** 63)))
                pm = next(u.message for u in getattr(r, "updates", [])
                          if isinstance(u, (types.UpdateNewMessage, types.UpdateNewChannelMessage)) and getattr(u.message, "media", None))
            else:
                pm = await bot_slot["client"].send_file(bot_slot["entities"][pg], replied.media, caption=f"📁 {name} ({human(size)})")
            mid_primary = pm.id
            code = encode_code(mid_primary)
            vl, dl, _, _, _ = make_links(None, code, name, unique=is_dup)
            cap = build_caption(name, size, vl, dl)
            try:
                await bot_slot["client"].edit_message(bot_slot["entities"][pg], pm.id, cap, link_preview=False)
            except Exception:
                pass
            gmap = await _replicate_to_other_groups(bot_slot, pg, pm, cap)
        except Exception as e:
            await event.reply(f"❌ লিংক তৈরি ব্যর্থ: {e}")
            return

    if not is_dup:
        ST.name_idx[name] = (pg, mid_primary)
        ST.name_idx[name.lower()] = (pg, mid_primary)
    ST.fallback_idx[code] = (pg, mid_primary)
    ST.replicas[mid_primary] = gmap
    ST.stats = (0, None)
    await event.reply(f"📁 {name} ({human(size)})\n🔗 {vl}\n📥 {dl}", link_preview=False)


def parse_range(h, size):
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", h.strip())
    if not m or (m[1] == "" and m[2] == ""):
        return None
    if m[1] == "":
        start, end = max(size - int(m[2]), 0), size - 1
    else:
        start, end = int(m[1]), min(int(m[2]) if m[2] else size - 1, size - 1)
    if start > end or start >= size:
        raise ValueError
    return start, end


def not_found(msg="ফাইল পাওয়া যায়নি", status=404):
    return web.Response(
        status=status, content_type="text/html",
        text=f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
             f"<title>{status}</title><body style='font-family:system-ui,sans-serif;background:#0d0f14;color:#e8eaf0;"
             f"display:grid;place-items:center;height:100vh;margin:0'><div style='text-align:center;padding:20px'>"
             f"<h1 style='font-size:64px;margin:0;color:#4f8cff'>{status}</h1>"
             f"<p style='color:#8b93a5'>{html.escape(msg)}</p></div>",
    )


async def _get_bot_media(bot, gmap, force_refresh=False):
    now = time.time()
    for gid, mid in gmap.items():
        if gid not in bot["entities"]:
            continue
        ck = (bot["idx"], gid, mid)
        if not force_refresh:
            c = ST.media_cache.get(ck)
            if c and now - c[0] < 120:
                return gid, c[1], c[2]
        try:
            m = await bot["client"].get_messages(bot["entities"][gid], ids=mid)
            if m and m.media and getattr(m, "file", None):
                if len(ST.media_cache) > 1500:
                    ST.media_cache.clear()
                ST.media_cache[ck] = (now, m.media, m.file.size or 0)
                return gid, m.media, m.file.size or 0
        except Exception:
            continue
    return None, None, 0


async def _download_small_media(gmap):
    for bot in active_bots():
        for refresh in (False, True):
            gid, media, _ = await _get_bot_media(bot, gmap, force_refresh=refresh)
            if not media:
                break
            try:
                buf = io.BytesIO()
                await bot["client"].download_media(media, file=buf)
                return buf.getvalue()
            except errors.FileReferenceExpiredError:
                ST.media_cache.pop((bot["idx"], gid, gmap[gid]), None)
                continue
            except Exception:
                break
    return b""


async def _fetch_segment(seg, pref_bot_idx):
    ab = active_bots()
    n = len(ab)
    ordered = [ab[(pref_bot_idx + k) % n] for k in range(n)]
    last_err = None
    for attempt in range(2):
        for bot in ordered:
            gid, media, doc_size = await _get_bot_media(bot, seg["g"], force_refresh=(attempt > 0))
            if not media:
                continue
            try:
                buf = bytearray()
                async for ch in bot["client"].iter_download(
                    media, offset=seg["aligned"], limit=seg["num_chunks"], request_size=TG_CHUNK, file_size=doc_size
                ):
                    buf.extend(ch)
                start_cut, end_cut = seg["skip"], seg["skip"] + seg["need"]
                if len(buf) < end_cut:
                    raise EOFError("অসম্পূর্ণ সেগমেন্ট")
                return bytes(buf[start_cut:end_cut])
            except errors.FileReferenceExpiredError as e:
                ST.media_cache.pop((bot["idx"], gid, seg["g"][gid]), None)
                last_err = e
            except Exception as e:
                last_err = e
    raise last_err or RuntimeError("ডাউনলোড ব্যর্থ")


def _build_part_slices(parts, start, end):
    slices, pos = [], 0
    for p in parts:
        psize = p["s"]
        if pos + psize - 1 >= start and pos <= end:
            slices.append({"s": psize, "g": p["g"], "lstart": max(0, start - pos), "lend": min(psize - 1, end - pos)})
        pos += psize
        if pos > end:
            break
    return slices


def _build_segments(slices):
    segs = []
    for sl in slices:
        cur, end = sl["lstart"], sl["lend"]
        while cur <= end:
            aligned = cur - (cur % TG_CHUNK)
            skip = cur - aligned
            seg_end = min(end, aligned + SEG_SIZE - 1)
            need = seg_end - cur + 1
            num_chunks = ((seg_end - aligned + 1) + TG_CHUNK - 1) // TG_CHUNK
            segs.append({"g": sl["g"], "doc_size": sl["s"], "aligned": aligned, "num_chunks": num_chunks, "skip": skip, "need": need})
            cur = seg_end + 1
    return segs


async def _stream_single_bot(resp, slices):
    b0 = primary_bot()
    for sl in slices:
        sent, total = 0, sl["lend"] - sl["lstart"] + 1
        for bot in [b0] + [b for b in active_bots() if b is not b0]:
            for refresh in (False, True):
                gid, media, doc_size = await _get_bot_media(bot, sl["g"], force_refresh=refresh)
                if not media:
                    break
                cur_pos = sl["lstart"] + sent
                aligned = cur_pos - (cur_pos % TG_CHUNK)
                skip, remaining = cur_pos - aligned, total - sent
                try:
                    async for chunk in bot["client"].iter_download(media, offset=aligned, request_size=TG_CHUNK, file_size=doc_size):
                        if skip:
                            chunk, skip = chunk[skip:], 0
                        if len(chunk) > remaining:
                            chunk = chunk[:remaining]
                        await resp.write(chunk)
                        n = len(chunk)
                        remaining -= n
                        sent += n
                        ST.counters["download_bytes"] += n
                        if remaining <= 0:
                            break
                    if sent >= total:
                        break
                except errors.FileReferenceExpiredError:
                    ST.media_cache.pop((bot["idx"], gid, sl["g"][gid]), None)
                    continue
                except (ConnectionResetError, asyncio.CancelledError, aiohttp.ClientConnectionError):
                    raise
                except Exception as e:
                    log.warning("bot stream fallback: %s", e)
                    break
            if sent >= total:
                break
        if sent < total:
            raise RuntimeError("সকল বট থেকে স্ট্রিম ব্যর্থ")


async def _stream_parallel_bots(resp, slices):
    segs = _build_segments(slices)
    ab = active_bots()
    window = min(len(ab), 4)
    tasks = {}
    spawn = lambda i: tasks.__setitem__(i, asyncio.create_task(_fetch_segment(segs[i], i % len(ab)))) if i < len(segs) else None
    try:
        for i in range(min(window, len(segs))):
            spawn(i)
        for i in range(len(segs)):
            data = await tasks.pop(i)
            spawn(i + window)
            await resp.write(data)
            ST.counters["download_bytes"] += len(data)
    finally:
        for t in tasks.values():
            t.cancel()


async def h_file(request):
    if not ready():
        return not_found("সার্ভার প্রস্তুত নয়", 503)

    target = request.match_info.get("target") or request.match_info.get("tok") or ""
    msg_id = request.query.get("id")
    try:
        rec = await resolve_target(target, msg_id=msg_id)
    except Exception as e:
        log.warning("resolve error: %s", e)
        return not_found("টেলিগ্রাম থেকে তথ্য আনা যায়নি", 502)
    if not rec:
        return not_found()

    name = rec["name"]
    mime = rec["mime"] if rec["mime"] and rec["mime"] != "application/octet-stream" else guess_mime(name)
    size = rec["size"]
    inline = mime.startswith(("image/", "video/", "audio/", "text/")) or mime in ("application/pdf", "application/json")
    if request.query.get("dl") in ("1", "true", "yes"):
        inline = False

    ascii_name = re.sub(r"[^\x20-\x7e]", "_", name).replace('"', "_")
    ttl = int(ST.cfg.get("cache_seconds", 300))
    headers = {
        "Content-Type": mime + ("; charset=utf-8" if mime.startswith("text/") else ""),
        "Accept-Ranges": "bytes",
        "Content-Disposition": f"{'inline' if inline else 'attachment'}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}",
        "Cache-Control": f"public, max-age={ttl}" if ttl else "no-store",
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Expose-Headers": "Content-Length, Content-Range, Accept-Ranges",
        "Cross-Origin-Resource-Policy": "cross-origin",
        "X-Content-Type-Options": "nosniff",
    }
    if mime in ("text/html", "image/svg+xml", "application/xhtml+xml") and ST.cfg.get("html_sandbox", True):
        headers["Content-Security-Policy"] = "sandbox allow-scripts allow-forms allow-popups allow-modals allow-downloads"

    if not rec["chunked"] and (rec.get("is_photo") or not size):
        if request.method == "HEAD" and size:
            headers["Content-Length"] = str(size)
            return web.Response(status=200, headers=headers)
        data = await _download_small_media(rec["parts"][0]["g"])
        if not data:
            return not_found("মিডিয়া ডাউনলোড করা যায়নি", 502)
        if request.method == "HEAD":
            headers["Content-Length"] = str(len(data))
            return web.Response(status=200, headers=headers)
        rng = request.headers.get("Range")
        if rng:
            try:
                r = parse_range(rng, len(data))
                if r:
                    s0, e0 = r
                    headers["Content-Length"] = str(e0 - s0 + 1)
                    headers["Content-Range"] = f"bytes {s0}-{e0}/{len(data)}"
                    ST.counters["downloads"] += 1
                    ST.counters["download_bytes"] += (e0 - s0 + 1)
                    return web.Response(body=data[s0:e0 + 1], status=206, headers=headers)
            except ValueError:
                return web.Response(status=416, headers={"Content-Range": f"bytes */{len(data)}"})
        ST.counters["downloads"] += 1
        ST.counters["download_bytes"] += len(data)
        headers["Content-Length"] = str(len(data))
        return web.Response(body=data, status=200, headers=headers)

    start, end, status = 0, max(size - 1, 0), 200
    rng = request.headers.get("Range")
    if rng and size:
        try:
            r = parse_range(rng, size)
            if r:
                start, end = r
                status = 206
        except ValueError:
            return web.Response(status=416, headers={"Content-Range": f"bytes */{size}"})

    headers["Content-Length"] = str(end - start + 1) if size else "0"
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    resp = web.StreamResponse(status=status, headers=headers)
    await resp.prepare(request)
    if request.method == "HEAD" or not size:
        return resp

    ST.counters["downloads"] += 1
    slices = _build_part_slices(rec["parts"], start, end)
    try:
        if len(active_bots()) >= 2 and (end - start + 1) > SEG_SIZE:
            await _stream_parallel_bots(resp, slices)
        else:
            await _stream_single_bot(resp, slices)
        await resp.write_eof()
    except (ConnectionResetError, asyncio.CancelledError, aiohttp.ClientConnectionError):
        pass
    except Exception as e:
        log.warning("stream error: %s", e)
    return resp


def render_page(name, **extra):
    t = PAGES[name]
    for k, v in extra.items():
        t = t.replace("{{" + k + "}}", v)
    return t


async def h_index(request):
    base_url(request)
    mode = "setup" if not pw_configured() else ("panel" if authed(request) else "login")
    return web.Response(
        text=render_page("index.html", MODE=mode),
        content_type="text/html",
        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"},
    )


async def h_health(request):
    return web.Response(text="ok")


async def h_login(request):
    try:
        d = await request.json()
    except Exception:
        d = {}
    if await asyncio.to_thread(pw_check, str(d.get("password", ""))):
        resp = jr({"ok": True})
        set_cookie(resp, request)
        return resp
    return jr({"ok": False, "error": "পাসওয়ার্ড ভুল"}, 401)


async def h_setup(request):
    if pw_configured():
        return jr({"ok": False, "error": "পাসওয়ার্ড আগেই সেট করা আছে"}, 403)
    d = await request.json()
    pw = str(d.get("password", ""))
    if len(pw) < 6:
        return jr({"ok": False, "error": "পাসওয়ার্ড কমপক্ষে ৬ অক্ষর"}, 400)
    ST.core["pw"] = await asyncio.to_thread(pw_hash, pw)
    await core_save()
    resp = jr({"ok": True})
    set_cookie(resp, request)
    return resp


async def h_logout(request):
    resp = jr({"ok": True})
    resp.del_cookie("ay_sess", path="/")
    return resp


def need_auth(fn):
    async def w(request):
        return await fn(request) if authed(request) else jr({"ok": False, "error": "লগইন করুন"}, 401)
    return w


def need_api(fn):
    async def w(request):
        who, _, err, st = auth_api_or_session(request)
        return await fn(request) if who else jr({"ok": False, "error": err}, st)
    return w


CORS_PATHS = ("/upload", "/list", "/delete", "/api/upload", "/api/files", "/f/")
CORS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
    "Access-Control-Allow-Headers": "X-API-Key, X-Filename, X-Mime, X-Upload-Id, X-Part-Index, X-Total-Parts, Content-Type, Authorization",
    "Access-Control-Max-Age": "86400",
}


@web.middleware
async def guard(request, handler):
    cors = request.path.startswith(CORS_PATHS)
    if request.method == "OPTIONS":
        return web.Response(status=204, headers=CORS if cors else {})
    if request.method not in ("GET", "HEAD") and request.path.startswith("/api/"):
        origin = request.headers.get("Origin")
        has_key = request.headers.get("X-API-Key") or request.headers.get("Authorization") or request.query.get("key")
        if origin and not has_key:
            o_host = urlparse(origin).netloc.lower()
            allowed = {request.host.lower(), req_host(request).lower()}
            for pu in ST.core.get("public_urls") or []:
                netloc = urlparse(pu).netloc.lower()
                if netloc:
                    allowed.add(netloc)
            if o_host not in allowed:
                return jr({"ok": False, "error": "অননুমোদিত অরিজিন"}, 403)
    try:
        resp = await handler(request)
    except web.HTTPException:
        raise
    except json.JSONDecodeError:
        resp = jr({"ok": False, "error": "ভুল JSON"}, 400)
    except Exception as e:
        log.exception("handler error")
        resp = jr({"ok": False, "error": f"সার্ভার ত্রুটি: {e}"}, 500)
    if cors:
        resp.headers.update(CORS)
    return resp


@need_auth
async def h_status(request):
    api_id = cget("api_id")
    bots_info = []
    for i, tok in enumerate(ST.core.get("bots") or []):
        slot = next((b for b in ST.bots if b["token"] == tok), None)
        bots_info.append({
            "idx": i, "masked": mask(tok, 6),
            "username": slot["username"] if slot else "",
            "online": bool(slot and slot.get("client") and slot.get("entities")),
            "error": slot.get("error", "") if slot else "সংযুক্ত নয়",
        })
    groups_info = [{"id": gid, "title": ST.group_titles.get(gid, "")} for gid in ST.core.get("groups") or []]
    return jr({
        "ok": True, "version": VERSION, "connected": ready(), "error": ST.error,
        "bots": bots_info, "groups": groups_info,
        "online_bots": len(active_bots()), "total_bots": len(ST.core.get("bots") or []),
        "api_id": api_id, "api_hash": mask(cget("api_hash")), "has_api": bool(api_id and cget("api_hash")),
        "cfg": {k: ST.cfg.get(k, v) for k, v in DEFAULTS.items() if k in SCHEMA},
        "api_keys": ST.cfg.get("api_keys") or [],
        "public_urls": ST.core.get("public_urls") or [],
        "auto_url": cget("_auto_url"), "base_url": base_url(request),
        "render_key": mask(cget("render_key")), "render_service": cget("render_service"),
        "persist": persistence(), "counters": ST.counters, "uptime": int(time.time() - STARTED),
        "python": sys.version.split()[0],
    })


@need_api
async def h_files(request):
    if not ready():
        return jr({"ok": False, "error": ST.error or "প্রস্তুত নয়"}, 503)
    limit = max(1, min(int(request.query.get("limit", 30)), 100))
    before = int(request.query.get("before", 0) or 0)
    search = str(request.query.get("q", "") or "").strip()
    kind = str(request.query.get("kind", "") or "").strip()
    cap = 1200 if (search or kind) else 500
    try:
        recs, nxt = await scan_group_messages(primary_group(), limit, before, scan_cap=cap, search=search, kind=kind)
    except Exception as e:
        return jr({"ok": False, "error": str(e)}, 502)
    items = []
    for r in recs:
        vl, dl, lv, ld, links = make_links(request, r["code"], r["name"], unique=r.get("unique_link", False))
        items.append({
            "id": r["id"], "code": r["code"], "name": r["name"], "size": r["size"],
            "mime": r["mime"], "kind": kind_of(r["mime"], r["name"]), "date": r["date"],
            "chunked": r["chunked"], "chunks": len(r["parts"]),
            "link": vl, "download_link": dl,
            "local_link": lv, "local_download_link": ld, "links": links,
        })
    return jr({"ok": True, "items": items, "next": nxt})


@need_auth
async def h_stats(request):
    if not ready():
        return jr({"ok": False}, 503)
    ts, val = ST.stats
    if val is None or time.time() - ts > 60:
        recs, nxt = await scan_group_messages(primary_group(), 100000, 0, scan_cap=1500)
        val = {"count": len(recs), "size": sum(r["size"] for r in recs), "partial": bool(nxt)}
        ST.stats = (time.time(), val)
    return jr({"ok": True, **val, "size_h": human(val["size"])})


async def _delete_in_group(gid, mids):
    last_err = None
    for bot in active_bots():
        if gid not in bot["entities"]:
            continue
        try:
            for i in range(0, len(mids), 100):
                await bot["client"].delete_messages(bot["entities"][gid], mids[i:i + 100], revoke=True)
            return True, None
        except Exception as e:
            last_err = e
            continue
    return False, last_err


@need_api
async def h_delete(request):
    if not ready():
        return jr({"ok": False, "error": "সার্ভার প্রস্তুত নয়"}, 503)

    mid = int(request.match_info["mid"])
    if mid in ST.cfg_mids.values():
        return jr({"ok": False, "error": "কনফিগ মেসেজ ডিলিট করা যাবে না"}, 400)

    pg = primary_group()
    b0 = primary_bot()
    rec = None
    try:
        m = await b0["client"].get_messages(b0["entities"][pg], ids=mid)
        if m:
            rec = await msg_to_record(m, pg, b0["client"])
    except Exception:
        pass

    by_group = collections.defaultdict(list)
    by_group[pg].append(mid)

    for rg, rmid in (ST.replicas.pop(mid, {}) or {}).items():
        if rmid not in by_group[rg]:
            by_group[rg].append(rmid)

    if rec:
        if rec["chunked"]:
            for p in rec["parts"]:
                for g, cmid in p["g"].items():
                    if cmid not in by_group[g]:
                        by_group[g].append(cmid)
        for gid in ST.core.get("groups") or []:
            if gid != pg and gid not in by_group and gid in b0["entities"]:
                try:
                    async for gm in b0["client"].iter_messages(b0["entities"][gid], search=rec["name"], limit=10):
                        grec = await msg_to_record(gm, gid, b0["client"])
                        if grec and grec["name"] == rec["name"] and grec["size"] == rec["size"]:
                            by_group[gid].append(gm.id)
                            break
                except Exception:
                    pass

    errs = []
    for g, mids in by_group.items():
        ok, err = await _delete_in_group(g, mids)
        if not ok and err:
            errs.append(f"{g}: {err}")

    if errs and len(errs) == len(by_group):
        return jr({"ok": False, "error": f"ডিলিট ব্যর্থ: {errs[0]}"}, 502)

    if rec:
        ST.meta_cache.pop("c:" + rec["code"], None)
        ST.meta_cache.pop("n:" + rec["name"], None)
        ST.meta_cache.pop("n:" + rec["name"].lower(), None)
        ST.fallback_idx.pop(rec["code"], None)
        for k in (rec["name"], rec["name"].lower()):
            if ST.name_idx.get(k) == (pg, mid):
                ST.name_idx.pop(k, None)
    for k in [ck for ck in ST.media_cache if ck[2] == mid]:
        ST.media_cache.pop(k, None)
    ST.stats = (0, None)
    return jr({"ok": True})


def validate(d):
    clean, errs = {}, {}
    for k, v in d.items():
        spec = SCHEMA.get(k)
        if not spec:
            continue
        t = spec[0]
        try:
            if t == "int":
                n = int(v)
                if not (spec[1] <= n <= spec[2]):
                    raise ValueError(f"{spec[1]} থেকে {spec[2]}-এর মধ্যে হতে হবে")
                clean[k] = n
            elif t == "bool":
                clean[k] = bool(v)
            elif t == "exts":
                parts = [p.strip().lower().lstrip(".") for p in re.split(r"[,\s]+", str(v)) if p.strip()]
                if any(not re.fullmatch(r"[a-z0-9]{1,10}", p) for p in parts):
                    raise ValueError("শুধু এক্সটেনশন দিন (যেমন exe,bat)")
                clean[k] = ",".join(sorted(set(parts)))
        except (ValueError, TypeError) as e:
            errs[k] = str(e) if isinstance(e, ValueError) and str(e) and not str(e).startswith("invalid literal") else "ভুল মান"
    return clean, errs


@need_auth
async def h_set_general(request):
    d = await request.json()
    clean, errs = validate(d)
    if errs:
        return jr({"ok": False, "error": "; ".join(f"{k}: {v}" for k, v in errs.items()), "fields": errs}, 400)
    ST.cfg.update(clean)
    if "concurrency" in clean:
        ST.sem = asyncio.Semaphore(clean["concurrency"])
    return jr({"ok": True, "saved_to_group": bool(await persist_cfg())})


@need_auth
async def h_apikey_create(request):
    d = await request.json()
    name = str(d.get("name") or "").strip()[:40] or f"Key #{len(ST.cfg.get('api_keys') or []) + 1}"
    custom_key = str(d.get("key") or "").strip()
    if custom_key:
        if not re.fullmatch(r"[A-Za-z0-9._-]{4,128}", custom_key):
            return jr({"ok": False, "error": "Key ৪–১২৮ অক্ষরের (A-Z, 0-9, ., _, -) হতে হবে"}, 400)
        if find_key(custom_key):
            return jr({"ok": False, "error": "এই Key আগেই তৈরি করা আছে"}, 400)
        key_val = custom_key
    else:
        key_val = "ays_" + secrets.token_urlsafe(22)

    expire_days = max(0, int(d.get("expire_days") or 0))
    max_file_mb = max(0, int(d.get("max_file_mb") or 0))
    quota_mb = max(0, int(d.get("quota_mb") or 0))
    now = int(time.time())
    expires_at = (now + expire_days * 86400) if expire_days > 0 else 0

    item = _normalize_key_item({
        "id": secrets.token_hex(6),
        "name": name,
        "key": key_val,
        "created": now,
        "expire_days": expire_days,
        "expires_at": expires_at,
        "max_file_mb": max_file_mb,
        "quota_mb": quota_mb,
        "used_bytes": 0,
        "uploads": 0,
        "enabled": True,
    })
    ST.cfg.setdefault("api_keys", []).append(item)
    await persist_cfg()
    return jr({"ok": True, "item": item})


@need_auth
async def h_apikey_update(request):
    kid = request.match_info["kid"]
    d = await request.json()
    target = next((k for k in (ST.cfg.get("api_keys") or []) if k.get("id") == kid), None)
    if not target:
        return jr({"ok": False, "error": "Key পাওয়া যায়নি"}, 404)
    if "enabled" in d:
        target["enabled"] = bool(d["enabled"])
    if "name" in d and str(d["name"]).strip():
        target["name"] = str(d["name"]).strip()[:40]
    if "expire_days" in d:
        ed = max(0, int(d["expire_days"] or 0))
        target["expire_days"] = ed
        target["expires_at"] = (int(time.time()) + ed * 86400) if ed > 0 else 0
    if "max_file_mb" in d:
        target["max_file_mb"] = max(0, int(d["max_file_mb"] or 0))
    if "quota_mb" in d:
        target["quota_mb"] = max(0, int(d["quota_mb"] or 0))
    if d.get("reset_usage"):
        target["used_bytes"] = 0
        target["uploads"] = 0
    await persist_cfg()
    return jr({"ok": True, "item": target})


@need_auth
async def h_apikey_delete(request):
    kid = request.match_info["kid"]
    keys = ST.cfg.get("api_keys") or []
    new_keys = [k for k in keys if k.get("id") != kid]
    if len(new_keys) == len(keys):
        return jr({"ok": False, "error": "Key পাওয়া যায়নি"}, 404)
    ST.cfg["api_keys"] = new_keys
    await persist_cfg()
    return jr({"ok": True})


@need_auth
async def h_set_password(request):
    d = await request.json()
    if not await asyncio.to_thread(pw_check, str(d.get("current", ""))):
        return jr({"ok": False, "error": "বর্তমান পাসওয়ার্ড ভুল"}, 403)
    new = str(d.get("new", ""))
    if len(new) < 6:
        return jr({"ok": False, "error": "নতুন পাসওয়ার্ড কমপক্ষে ৬ অক্ষর"}, 400)
    ST.core["pw"] = await asyncio.to_thread(pw_hash, new)
    res = await core_save()
    resp = jr({"ok": True, **res})
    set_cookie(resp, request)
    return resp


@need_auth
async def h_regen_secret(request):
    if not ready():
        return jr({"ok": False, "error": "আগে কানেক্ট করুন"}, 503)
    ST.cfg["link_secret"] = secrets.token_hex(16)
    ST.meta_cache.clear()
    ST.fallback_idx.clear()
    await persist_cfg()
    return jr({"ok": True})


@need_auth
async def h_logout_all(request):
    ST.core["sess_key"] = secrets.token_hex(24)
    state_write()
    resp = jr({"ok": True})
    resp.del_cookie("ay_sess", path="/")
    return resp


@need_auth
async def h_set_telegram(request):
    d = await request.json()
    old_core = {
        **ST.core,
        "bots": list(ST.core.get("bots") or []),
        "groups": list(ST.core.get("groups") or []),
        "public_urls": list(ST.core.get("public_urls") or []),
    }
    old_cfg = dict(ST.cfg)

    api_id = str(d.get("api_id", "")).strip()
    api_hash = str(d.get("api_hash", "")).strip()
    add_bot = str(d.get("add_bot", "")).strip()
    remove_bot_idx = d.get("remove_bot_idx")
    add_group = str(d.get("add_group", "")).strip()
    remove_group = str(d.get("remove_group", "")).strip()

    changed = False
    if api_id:
        if not re.fullmatch(r"\d{3,12}", api_id):
            return jr({"ok": False, "error": "API ID শুধু সংখ্যা দিন"}, 400)
        ST.core["api_id"] = api_id
        changed = True
    if api_hash:
        if not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
            return jr({"ok": False, "error": "API Hash ৩২ অক্ষরের হেক্স কোড"}, 400)
        ST.core["api_hash"] = api_hash.lower()
        changed = True

    bots = list(ST.core.get("bots") or [])
    if add_bot:
        if not re.fullmatch(r"\d{5,}:[\w-]{30,}", add_bot):
            return jr({"ok": False, "error": "বট টোকেন ফরম্যাট ভুল"}, 400)
        if add_bot not in bots:
            bots.append(add_bot)
            changed = True
    if remove_bot_idx is not None:
        try:
            idx = int(remove_bot_idx)
            if 0 <= idx < len(bots):
                bots.pop(idx)
                changed = True
        except (ValueError, TypeError):
            pass

    groups = list(ST.core.get("groups") or [])
    if add_group:
        ng = norm_gid(add_group)
        if not ng:
            return jr({"ok": False, "error": "গ্রুপ আইডি সঠিক নয়"}, 400)
        if ng not in groups:
            groups.append(ng)
            changed = True
    if remove_group and remove_group in groups:
        groups.remove(remove_group)
        changed = True

    if not changed:
        return jr({"ok": False, "error": "কিছু পরিবর্তন করা হয়নি"}, 400)

    ST.core["bots"], ST.core["groups"] = bots, groups
    await connect()
    if ST.core.get("api_id") and ST.core.get("api_hash") and bots and groups and not ready():
        err = ST.error
        ST.core, ST.cfg = old_core, old_cfg
        await connect()
        return jr({"ok": False, "error": err or "কানেক্ট করা যায়নি"}, 400)

    if ready():
        await save_config()
    res = await core_save()
    resp = jr({
        "ok": True, "online_bots": len(active_bots()), "total_bots": len(bots),
        "groups": len(groups), **res, "sync_msg": ST.sync_msg,
    })
    set_cookie(resp, request)
    return resp


@need_auth
async def h_set_server(request):
    d = await request.json()
    urls = list(ST.core.get("public_urls") or [])

    if "add_url" in d:
        u = str(d["add_url"]).strip().rstrip("/")
        if not re.fullmatch(r"https?://[^\s/]+(/[^\s]*)?", u):
            return jr({"ok": False, "error": "URL ঠিক নয় (https:// দিয়ে শুরু করুন)"}, 400)
        if u not in urls:
            urls.append(u)
        ST.core["public_urls"] = urls
    elif "remove_url" in d:
        ru = str(d["remove_url"]).strip().rstrip("/")
        ST.core["public_urls"] = [x for x in urls if x != ru]
    elif "primary_url" in d:
        pu = str(d["primary_url"]).strip().rstrip("/")
        if pu in urls:
            urls.remove(pu)
            urls.insert(0, pu)
            ST.core["public_urls"] = urls
    elif "public_urls" in d:
        ST.core["public_urls"] = parse_urls(d["public_urls"])
    elif "public_url" in d:
        ST.core["public_urls"] = parse_urls(d["public_url"])

    if str(d.get("render_key", "")).strip():
        ST.core["render_key"] = str(d["render_key"]).strip()
    if "render_service" in d and str(d["render_service"]).strip():
        sid = str(d["render_service"]).strip()
        if not re.fullmatch(r"srv-[\w]+", sid):
            return jr({"ok": False, "error": "Render Service ID srv-… দিয়ে শুরু হয়"}, 400)
        ST.core["render_service"] = sid
    if not ST.core.get("render_service") and os.getenv("RENDER_SERVICE_ID"):
        ST.core["render_service"] = os.getenv("RENDER_SERVICE_ID")

    _sync_core_env_strings()
    ST.meta_cache.clear()
    if ready():
        await save_config()
    res = await core_save()
    return jr({"ok": True, **res, "sync_msg": ST.sync_msg})


@need_auth
async def h_render_sync(request):
    ok = await render_sync(force=True)
    return jr({"ok": ok, "sync_msg": ST.sync_msg}, 200 if ok else 400)


@need_auth
async def h_reconnect(request):
    await connect()
    return jr({"ok": ready(), "error": ST.error})


@need_auth
async def h_diagnose(request):
    return jr({"ok": True, "checks": await diagnose()})


@need_auth
async def h_logs(request):
    return jr({"ok": True, "logs": list(LOGS)[-150:]})


@need_auth
async def h_logs_clear(request):
    LOGS.clear()
    return jr({"ok": True, "logs": []})


@need_auth
async def h_restart(request):
    log.info("restart requested from panel")
    asyncio.get_running_loop().call_later(0.7, os._exit, 0)
    return jr({"ok": True})


def _bk_key(passphrase, salt):
    return base64.urlsafe_b64encode(hashlib.pbkdf2_hmac("sha256", passphrase.encode(), salt, 200000))


def backup_encode(passphrase):
    core_out = {
        "api_id": cget("api_id"), "api_hash": cget("api_hash"),
        "bots": list(ST.core.get("bots") or []), "groups": list(ST.core.get("groups") or []),
        "public_urls": list(ST.core.get("public_urls") or []),
        "pw": cget("pw"), "render_key": cget("render_key"), "render_service": cget("render_service"),
    }
    payload = {"v": 3, "t": int(time.time()), "app": VERSION, "core": core_out, "cfg": dict(ST.cfg)}
    salt = secrets.token_bytes(16)
    tok = Fernet(_bk_key(passphrase, salt)).encrypt(json.dumps(payload, ensure_ascii=False).encode()).decode()
    return BACKUP_PREFIX + base64.urlsafe_b64encode(salt).decode().rstrip("=") + "." + tok


def backup_decode(text, passphrase):
    m = BACKUP_RE.search(text or "")
    if not m:
        raise ValueError("এটি ব্যাকআপ কোড নয়")
    raw_code = m.group(0)
    try:
        salt_b64, tok = raw_code[5:].split(".", 1)
        salt = base64.urlsafe_b64decode(salt_b64 + "=" * (-len(salt_b64) % 4))
        data = json.loads(Fernet(_bk_key(passphrase, salt)).decrypt(tok.encode()))
    except (InvalidToken, ValueError, TypeError):
        raise ValueError("পাসফ্রেজ ভুল অথবা কোড নষ্ট")
    if not isinstance(data, dict) or not isinstance(data.get("core"), dict):
        raise ValueError("ব্যাকআপ কোডের তথ্য নষ্ট")
    return data


@need_auth
async def h_backup_create(request):
    d = await request.json()
    pp = str(d.get("passphrase", ""))
    if len(pp) < 6:
        return jr({"ok": False, "error": "পাসফ্রেজ কমপক্ষে ৬ অক্ষর দিন"}, 400)
    if not (ST.core.get("bots") or cget("api_id")):
        return jr({"ok": False, "error": "ব্যাকআপ নেওয়ার মতো কিছু সেট নেই"}, 400)
    code = await asyncio.to_thread(backup_encode, pp)
    sent, send_err = False, ""
    if d.get("send"):
        if not ready():
            send_err = "টেলিগ্রামে কানেক্ট নেই"
        else:
            b0 = primary_bot()
            sent_count = 0
            for gid in ST.core.get("groups") or []:
                bot = b0 if gid in b0["entities"] else next((b for b in active_bots() if gid in b["entities"]), None)
                if not bot:
                    continue
                try:
                    bio = io.BytesIO((f"Ay Storage Server backup — {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}\n\n{code}\n").encode("utf-8"))
                    bio.name = "aystorage-backup.txt"
                    await bot["client"].send_file(bot["entities"][gid], bio, force_document=True, caption=f"{BACKUP_MARK}\n🔐 ব্যাকআপ কোড")
                    sent_count += 1
                except Exception as e:
                    send_err = f"গ্রুপে পাঠানো যায়নি: {e}"
            sent = sent_count > 0
    return jr({"ok": True, "code": code, "sent": sent, "send_error": send_err, "length": len(code)})


async def h_backup_restore(request):
    if pw_configured() and not authed(request):
        return jr({"ok": False, "error": "আগে লগইন করুন"}, 401)
    d = await request.json()
    try:
        data = await asyncio.to_thread(backup_decode, str(d.get("code", "")), str(d.get("passphrase", "")))
    except ValueError as e:
        await asyncio.sleep(0.5)
        return jr({"ok": False, "error": str(e)}, 400)

    old_core = {
        **ST.core,
        "bots": list(ST.core.get("bots") or []),
        "groups": list(ST.core.get("groups") or []),
        "public_urls": list(ST.core.get("public_urls") or []),
    }
    old_cfg = dict(ST.cfg)

    ci = data["core"]
    for k in ("api_id", "api_hash", "pw", "render_key", "render_service"):
        if ci.get(k):
            ST.core[k] = str(ci[k])
    if ci.get("public_urls"):
        ST.core["public_urls"] = parse_urls(ci["public_urls"])
    elif ci.get("public_url"):
        ST.core["public_urls"] = parse_urls(ci["public_url"])
    bots = parse_list(ci.get("bots") or ci.get("token") or "")
    groups = [g for g in (norm_gid(x) for x in parse_list(ci.get("groups") or ci.get("group_id") or "")) if g]
    if bots:
        ST.core["bots"] = bots
    if groups:
        ST.core["groups"] = groups

    cfg_in = {k: v for k, v in (data.get("cfg") or {}).items() if k in DEFAULTS}
    if (data.get("cfg") or {}).get("api_key") and not cfg_in.get("api_keys"):
        cfg_in["api_keys"] = [{"id": "default", "name": "Restored Key", "key": data["cfg"]["api_key"], "created": int(time.time())}]
    ST.cfg = {**DEFAULTS, **cfg_in}
    ST.cfg["api_keys"] = _normalize_all_keys(ST.cfg.get("api_keys"))
    ST.cfg_mids.clear()

    await connect()
    if not ready():
        err = ST.error
        ST.core, ST.cfg = old_core, old_cfg
        await connect()
        return jr({"ok": False, "error": "কানেক্ট ব্যর্থ: " + (err or "অজানা ত্রুটি")}, 400)

    ST.cfg = {**DEFAULTS, **cfg_in}
    ST.cfg["api_keys"] = _normalize_all_keys(ST.cfg.get("api_keys"))
    ensure_secrets()
    ST.meta_cache.clear()
    ST.name_idx.clear()
    ST.fallback_idx.clear()
    await save_config()
    res = await core_save()
    resp = jr({
        "ok": True, "bots": len(active_bots()), "groups": len(ST.core["groups"]),
        "has_password": bool(ST.core.get("pw")), "backup_time": data.get("t"), **res, "sync_msg": ST.sync_msg,
    })
    if ST.core.get("pw") or os.getenv("ADMIN_PASSWORD"):
        set_cookie(resp, request)
    return resp


async def cleanup_old_uploads():
    while True:
        await asyncio.sleep(3600)
        try:
            cutoff = time.time() - 86400
            for uid, u in list(ST.uploads.items()):
                if u.get("created", 0) < cutoff:
                    _del_upload_session(uid)
            if os.path.isdir(UPLOAD_DIR):
                for fn in os.listdir(UPLOAD_DIR):
                    p = os.path.join(UPLOAD_DIR, fn)
                    if os.path.getmtime(p) < cutoff:
                        os.remove(p)
        except Exception:
            pass


async def on_startup(app):
    ST.lock = asyncio.Lock()
    core_load()
    ST.sem = asyncio.Semaphore(int(ST.cfg.get("concurrency", 3)))
    if not ST.core.get("render_service") and os.getenv("RENDER_SERVICE_ID"):
        ST.core["render_service"] = os.getenv("RENDER_SERVICE_ID")
    p = os.path.join(BASE_DIR, "index.html")
    if not os.path.isfile(p):
        p = os.path.join(BASE_DIR, "static", "index.html")
    with open(p, encoding="utf-8") as f:
        PAGES["index.html"] = f.read()
    app["tasks"] = [
        asyncio.create_task(boot()),
        asyncio.create_task(keepalive()),
        asyncio.create_task(cleanup_old_uploads()),
    ]


async def on_cleanup(app):
    for t in app["tasks"]:
        t.cancel()
    await tg_disconnect()


def build_app():
    app = web.Application(client_max_size=1024 ** 2, middlewares=[guard])
    r = app.router
    r.add_get("/", h_index)
    r.add_get("/healthz", h_health)
    r.add_route("GET", "/f/{target:.+}", h_file)
    r.add_route("HEAD", "/f/{target:.+}", h_file)

    r.add_post("/api/login", h_login)
    r.add_post("/api/setup", h_setup)
    r.add_post("/api/logout", h_logout)
    r.add_post("/api/logout-all", h_logout_all)
    r.add_get("/api/status", h_status)
    r.add_get("/api/files", h_files)
    r.add_get("/api/stats", h_stats)
    r.add_get("/api/logs", h_logs)
    r.add_post("/api/logs/clear", h_logs_clear)
    r.add_delete("/api/logs", h_logs_clear)
    r.add_get("/api/diagnose", h_diagnose)
    r.add_delete("/api/files/{mid:\\d+}", h_delete)

    for prefix in ("/api/upload", "/upload"):
        r.add_route("POST", prefix, h_upload)
        r.add_route("PUT", prefix, h_upload)
        r.add_post(prefix + "/init", h_upload_init)
        r.add_get(prefix + "/status", h_upload_status)
        r.add_route("PUT", prefix + "/chunk", h_upload_chunk)
        r.add_route("POST", prefix + "/chunk", h_upload_chunk)
        r.add_post(prefix + "/complete", h_upload_complete)

    r.add_get("/upload", h_upload_info)
    r.add_get("/list", h_files)
    r.add_route("DELETE", "/delete/{mid:\\d+}", h_delete)
    r.add_route("POST", "/delete/{mid:\\d+}", h_delete)

    r.add_post("/api/keys", h_apikey_create)
    r.add_patch("/api/keys/{kid}", h_apikey_update)
    r.add_delete("/api/keys/{kid}", h_apikey_delete)
    r.add_post("/api/backup/create", h_backup_create)
    r.add_post("/api/backup/restore", h_backup_restore)
    r.add_post("/api/settings/general", h_set_general)
    r.add_post("/api/settings/password", h_set_password)
    r.add_post("/api/settings/telegram", h_set_telegram)
    r.add_post("/api/settings/server", h_set_server)
    r.add_post("/api/settings/regen-link-secret", h_regen_secret)
    r.add_post("/api/render-sync", h_render_sync)
    r.add_post("/api/reconnect", h_reconnect)
    r.add_post("/api/restart", h_restart)

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


if __name__ == "__main__":
    web.run_app(build_app(), host="0.0.0.0", port=PORT, access_log=None)
