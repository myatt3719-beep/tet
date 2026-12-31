# language: Python 3.11, file: bot.py
# v26: L80-only test. No L1..79 loop. No bands.
#      /play → win L80 → add_score(60,000,000) → post-sync lastLevel=80 → report.
#      /total <n> changes score. /diag /turns /list /menu /help unchanged.
#      No inline keyboards. Per-stage commands. flush=True logs.

import asyncio
import base64
import gzip
import hashlib
import hmac
import json
import os
import re
import secrets as _secrets
import socket
import string
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import aiohttp
import httpx
import requests
from telegram import Update, BotCommand, BotCommandScopeChat
from telegram.ext import (Application, CommandHandler, MessageHandler,
                          ContextTypes, filters)

BOT_VERSION = "v26"
API_BASE = "https://game-marble-api.jarvis.com.vn"
GATEWAY = "https://game-marble-gateway.jarvis.com.vn"
GAME_HOST = "https://game-marble.jarvis.com.vn"
BUILD_DIR = f"{GAME_HOST}/Build"
BUILD_VER = "2026122401"

BOT_TOKEN = (os.environ.get("TG_BOT_TOKEN") or "").strip() or "9275816935:AAGC9AlwOfSG9kbeIfuCqtZTgbO2xGsFIqc"
PHONE_DEFAULT = (os.environ.get("MJ_PHONE") or "").strip() or "09666666666"
USERNAME_DEFAULT = (os.environ.get("MJ_USERNAME") or "").strip() or "Mîñ Khâñt"
DEFAULT_TOTAL = int((os.environ.get("MJ_TOTAL") or "").strip() or "60000000")

MAX_LEVEL = 80
SCORE_LEVEL = 80
DEFAULT_EVENT_ID = 121
SECRET_OFFSET = 29008093
SECRET_LEN = 78
CACHE_FILE = Path.home() / ".marble_secret.json"
ACCOUNT_MAP_FILE = Path.home() / ".marble_account_map.json"
SECRET: str | None = None
TIMEOUT = aiohttp.ClientTimeout(total=60, connect=15, sock_read=45)
user_state: dict[int, dict] = {}

LEVEL_TIMEOUT = 60.0       # L80 gets a longer window than normal levels
MAX_WIN_RETRIES = 20
L80_COOLDOWN = 2.0         # gap before L80 win (your 2s pause)
L80_RETRY_BACKOFF = 1.5
L80_RETRY_MAX = 5.0
POST_L80_PAUSE = 1.0       # small gap between win 200 and add_score


def log(msg: str):
    print(msg, flush=True)


def _parse_wait_seconds(msg: str) -> float | None:
    if not msg:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:s|sec|second|seconds|m|min|minute|minutes)\b",
                  msg.lower())
    if not m:
        return None
    try:
        val = float(m.group(1))
        tail = msg.lower()[m.end():m.end() + 8]
        if tail.startswith("m") and not tail.startswith("ms"):
            val *= 60
        return val
    except Exception:
        return None


# ================= Stage command sets =================

CMDS_INPUT = [
    BotCommand("start", "Start"),
    BotCommand("menu", "Menu"),
    BotCommand("turns", "Turns"),
    BotCommand("list", "Accounts"),
    BotCommand("howurl", "How to get URL"),
    BotCommand("diag", "Diagnostics"),
    BotCommand("total", "Set score total"),
    BotCommand("help", "Help"),
]
CMDS_RESOLVING = [BotCommand("menu", "Menu")]
CMDS_READY = [
    BotCommand("play", "▶ L80 win + score"),
    BotCommand("turns", "Turns"),
    BotCommand("total", "Set score total"),
    BotCommand("list", "Accounts"),
    BotCommand("menu", "Menu"),
    BotCommand("help", "Help"),
]
CMDS_PHONE = [
    BotCommand("cancel", "Cancel phone prompt"),
    BotCommand("menu", "Menu"),
]


def cmds_for_stage(stage: str):
    if stage == "ready": return CMDS_READY
    if stage == "need_phone": return CMDS_PHONE
    if stage == "resolving": return CMDS_RESOLVING
    return CMDS_INPUT


async def _apply_stage_commands(bot, uid: int, stage: str):
    try:
        await bot.set_my_commands(cmds_for_stage(stage),
                                  scope=BotCommandScopeChat(chat_id=uid))
    except Exception as e:
        log(f"[!] set_my_commands({uid},{stage}): {type(e).__name__}: {e}")


def get_state(uid: int) -> dict:
    return user_state.setdefault(uid, {
        "stage": "need_input", "token": None, "sub": None,
        "username_raw": None, "username_mojibake": None,
        "phone": None, "input_type": None,
        "jwt": None, "user_id": None, "username": None,
        "game_phone": None,
        "access_token": None, "msisdn": None, "lang": "en",
        "game_url": None, "turns": None,
        "phone_attempts": 0,
        "total": DEFAULT_TOTAL,
    })


# ================= Progress =================

class Progress:
    def __init__(self, msg):
        self.msg = msg
        self.last_pct = -100
        self.last_text = ""
        self.last_send_time = 0.0

    async def cb(self, pct: int, text: str):
        now = time.time()
        should = (
            pct - self.last_pct >= 3
            or pct == 100
            or (text != self.last_text and pct % 5 == 0)
        )
        if should and (now - self.last_send_time) >= 1.5:
            self.last_pct = pct
            self.last_text = text
            self.last_send_time = now
            try:
                await self.msg.edit_text(f"[{pct}%] {text}")
            except Exception as e:
                if "not modified" not in str(e).lower():
                    log(f"[!] progress edit failed: {type(e).__name__}: {e}")


# ================= Account map =================

def load_account_map() -> dict:
    if ACCOUNT_MAP_FILE.exists():
        try:
            return json.loads(ACCOUNT_MAP_FILE.read_text())
        except Exception:
            return {}
    return {}


def save_account_map(m: dict):
    try:
        ACCOUNT_MAP_FILE.write_text(json.dumps(m, indent=2))
    except Exception as e:
        log(f"[!] save: {e}")


# ================= Token helpers =================

def _jwt_claims(token: str) -> dict | None:
    try:
        parts = token.split(".")
        if len(parts) != 3: return None
        p = parts[1]; p += "=" * (-len(p) % 4)
        return json.loads(base64.urlsafe_b64decode(p))
    except Exception:
        return None


def _is_jwt(text: str) -> bool:
    parts = text.split(".")
    return len(parts) == 3 and all(len(p) > 0 for p in parts)


def _is_game_jwt(token: str) -> bool:
    claims = _jwt_claims(token) or {}
    return "user_id" in claims and "azp" not in claims


def to_mojibake(s: str) -> str:
    if not s: return ""
    try: return s.encode("utf-8").decode("latin-1")
    except Exception: return s


def _clean_input(text: str) -> str:
    for ch in ("\u200b", "\u200c", "\u200d", "\ufeff", "\u2060", "\xa0"):
        text = text.replace(ch, "")
    return text.strip()


def parse_game_url(text: str) -> dict | None:
    if not text or not isinstance(text, str): return None
    if "game-marble.jarvis.com.vn/myid" not in text: return None
    parsed = urlparse(text.strip())
    qs = parse_qs(parsed.query)
    if "access_token" not in qs: return None
    return {
        "msisdn": qs.get("msisdn", [PHONE_DEFAULT])[0],
        "access_token": qs["access_token"][0],
        "username": qs.get("username", [USERNAME_DEFAULT])[0],
        "lang": qs.get("lang", ["en"])[0],
        "game_url": text.strip(),
    }


# ================= Secret extraction =================

def _is_valid_secret(s: str) -> bool:
    return isinstance(s, str) and len(s) == SECRET_LEN and re.fullmatch(r"[a-z0-9]{78}", s) is not None


async def _download_one_file(url: str, dest: Path, label: str,
                              pct_start: int, pct_end: int,
                              progress_cb=None, max_retries: int = 4) -> bool:
    last_err = None
    for attempt in range(max_retries):
        try:
            existing = dest.stat().st_size if dest.exists() else 0
            hdrs = {}
            if existing > 0:
                hdrs["Range"] = f"bytes={existing}-"
            timeout = httpx.Timeout(connect=20, read=120, write=30, pool=20)
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
                async with client.stream("GET", url, headers=hdrs) as r:
                    if r.status_code not in (200, 206):
                        raise RuntimeError(f"HTTP {r.status_code}")
                    cl = int(r.headers.get("content-length", 0) or 0)
                    total = (cl + existing) if r.status_code == 206 else cl
                    mode = "ab" if r.status_code == 206 else "wb"
                    downloaded = existing
                    last_sent = -1
                    with open(dest, mode) as f:
                        async for chunk in r.aiter_bytes(chunk_size=131072):
                            if not chunk: continue
                            f.write(chunk)
                            downloaded += len(chunk)
                            if total and progress_cb:
                                dl_pct = min(1.0, downloaded / total)
                                cur = pct_start + int((pct_end - pct_start) * dl_pct)
                                if cur - last_sent >= 2:
                                    last_sent = cur
                                    try:
                                        await progress_cb(cur, f"download {label} {int(dl_pct*100)}%")
                                    except Exception:
                                        pass
                    if total and downloaded < total:
                        log(f"[!] {label}: {downloaded}/{total} — retry {attempt+1}/{max_retries}")
                        await asyncio.sleep(2)
                        continue
                    if progress_cb:
                        try: await progress_cb(pct_end, f"download {label} 100%")
                        except Exception: pass
                    return True
        except httpx.TimeoutException as e:
            last_err = e
            log(f"[!] {label} timeout attempt {attempt+1}: {e}")
            if attempt < max_retries - 1: await asyncio.sleep(2)
        except Exception as e:
            last_err = e
            log(f"[!] {label} attempt {attempt+1}: {type(e).__name__}: {e}")
            if attempt < max_retries - 1: await asyncio.sleep(2)
    log(f"[!] {label} final error: {last_err}")
    return False


async def _download_build_files_async(progress_cb=None):
    tmp = Path(tempfile.mkdtemp(prefix="mj_build_"))
    paths = {}
    files = [("BuildFolder.data.gz", "data", 5, 22),
             ("BuildFolder.wasm.gz", "wasm", 22, 40)]
    for name, label, pct_start, pct_end in files:
        url = f"{BUILD_DIR}/{name}?v={BUILD_VER}"
        dest = tmp / name
        if progress_cb:
            try: await progress_cb(pct_start, f"download {label} (start)")
            except Exception: pass
        ok = await _download_one_file(url, dest, label, pct_start, pct_end,
                                       progress_cb, max_retries=4)
        if not ok:
            raise RuntimeError(f"{label} download failed after retries")
        raw = dest.read_bytes()
        try: raw = gzip.decompress(raw)
        except gzip.BadGzipFile: pass
        out = tmp / name.replace(".gz", "")
        out.write_bytes(raw)
        paths[name] = out
    return paths["BuildFolder.data.gz"], paths["BuildFolder.wasm.gz"]


def _extract_secret_candidates(data_path, wasm_path):
    raw = data_path.read_bytes()
    cands = []
    if len(raw) > SECRET_OFFSET + SECRET_LEN:
        chunk = raw[SECRET_OFFSET:SECRET_OFFSET + SECRET_LEN]
        if re.fullmatch(rb"[a-z0-9]{78}", chunk):
            cands.append(chunk.decode())
    for m in re.finditer(rb"(?<![A-Za-z0-9])[a-z0-9]{78}(?![A-Za-z0-9])", raw):
        s = m.group(0).decode()
        if s not in cands: cands.append(s)
    wraw = wasm_path.read_bytes()
    for m in re.finditer(rb"(?<![A-Za-z0-9])[A-Za-z0-9]{78}(?![A-Za-z0-9])", wraw):
        s = m.group(0).decode()
        if s not in cands: cands.append(s)
    return cands


def _fresh_nonce():
    return "".join(_secrets.choice(string.ascii_letters + string.digits) for _ in range(100))


def _sign_payload(secret, payload):
    payload["timestamp"] = int(time.time())
    payload["nonce"] = _fresh_nonce()
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    sig = hmac.new(secret.strip().encode("utf-8"), body, hashlib.sha256).hexdigest()
    return body, sig


# ================= Gateway =================

async def gateway_call(myid_token: str, phone: str, username_moji: str) -> dict:
    result = {"status": None, "location": "", "body_preview": "",
              "game_url": None, "game_access_token": None,
              "error": None, "method": None, "timing_ms": None}
    headers = {
        "Host": "game-marble-gateway.jarvis.com.vn",
        "User-Agent": ("Mozilla/5.0 (Linux; Android 11; TECNO KG5k Build/RP1A.201005.001; wv) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/159.0.8154.107 "
                       "Mobile Safari/537.36"),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "phone-number": phone, "access-token": myid_token,
        "avatar": "", "lang": "en", "username": username_moji,
        "x-requested-with": "com.mytel.myid",
        "sec-fetch-site": "none", "sec-fetch-mode": "navigate",
        "sec-fetch-user": "?1", "sec-fetch-dest": "document",
        "accept-language": "en,en-US;q=0.9,my-MM;q=0.8,my;q=0.7",
    }
    url = (f"{GATEWAY}/mytel/auto-login?uuid=9a8f559f0e6ca3eb401f5737600650ef"
           f"&mcuid=a898093191f4dbeb8231ad4130265c9e&mcapp=myid")
    t0 = time.time()
    try:
        def _do_req():
            return requests.Session().get(url, headers=headers,
                                          allow_redirects=False, timeout=15)
        resp = await asyncio.to_thread(_do_req)
        result["method"] = "requests-session"
        result["timing_ms"] = int((time.time() - t0) * 1000)
        result["status"] = resp.status_code
        result["location"] = resp.headers.get("Location", "")
        result["body_preview"] = resp.text[:500]
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"
        result["timing_ms"] = int((time.time() - t0) * 1000)
        return result
    for cand in (result["location"], result["body_preview"]):
        if not cand or "access_token=" not in cand: continue
        if "game-marble.jarvis.com.vn/myid" in cand:
            result["game_url"] = cand
            parsed = parse_qs(urlparse(cand).query)
            if "access_token" in parsed:
                result["game_access_token"] = parsed["access_token"][0]
            break
        q = urlparse(cand).query if "?" in cand else cand.split("?", 1)[-1]
        parsed = parse_qs(q)
        if "access_token" in parsed:
            result["game_access_token"] = parsed["access_token"][0]
            result["game_url"] = (f"{GAME_HOST}/myid?msisdn={phone}"
                                  f"&access_token={result['game_access_token']}"
                                  f"&avatar=&username=&lang=en")
            break
    return result


# ================= API =================

async def login_zero_sig(session, access_token, msisdn, username, lang):
    payload = {"msisdn": msisdn, "username": username, "fromMps": True,
               "accessToken": access_token, "avatarUrl": "", "lang": lang}
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "X-Signature": "0" * 64}
    async with session.post(API_BASE + "/api/auth/login", data=body, headers=headers) as r:
        data = await r.json()
    res = data.get("result") or {}
    jwt = res.get("token")
    if not jwt: raise RuntimeError(f"Login failed: {data.get('message', '?')}")
    return jwt, res.get("userId"), res.get("username") or msisdn, res


async def get_wallet(session, jwt, user_id, username):
    url = f"{API_BASE}/api/user/get-all-data?userId={user_id}&username={username}"
    headers = {"Authorization": f"Bearer {jwt}", "Content-Type": "application/json"}
    async with session.get(url, headers=headers) as r:
        data = await r.json()
    res = data.get("result") or {}
    return {
        "currentEventId": res.get("currentEventId", DEFAULT_EVENT_ID),
        "lastLevel": res.get("lastLevel", 1),
        "turnBuy": res.get("turnBuy", 0), "turnFree": res.get("turnFree", 0),
        "booster1": res.get("booster1", 0), "booster2": res.get("booster2", 0),
        "booster3": res.get("booster3", 0), "booster4": res.get("booster4", 0),
        "booster5": res.get("booster5", 0), "ruby": res.get("ruby", 0),
    }


async def get_active_events(session, jwt, user_id, username) -> list:
    url = f"{API_BASE}/api/config-event/get-active-events?userId={user_id}&username={username}"
    headers = {"Authorization": f"Bearer {jwt}", "Content-Type": "application/json"}
    async with session.get(url, headers=headers) as r:
        try: data = await r.json()
        except Exception: return []
    res = data.get("result")
    if isinstance(res, list): return res
    if isinstance(res, dict):
        for key in ("events", "data", "items", "list"):
            v = res.get(key)
            if isinstance(v, list): return v
    return []


def pick_event_id(wallet, active_events):
    eid = wallet.get("currentEventId")
    if isinstance(eid, int) and eid > 0: return eid
    for ev in active_events:
        if isinstance(ev, dict) and (ev.get("active") is True or ev.get("status") == "ACTIVE"):
            v = ev.get("eventId") or ev.get("id")
            if isinstance(v, int): return v
    return DEFAULT_EVENT_ID


async def get_leaderboard(session, jwt, user_id, event_id):
    url = (f"{API_BASE}/api/event/get_leaderboard"
           f"?userId={user_id}&eventId={event_id}&page=0&size=100")
    headers = {"Authorization": f"Bearer {jwt}", "Content-Type": "application/json"}
    async with session.get(url, headers=headers) as r:
        try: return await r.json()
        except Exception: return {}


def parse_leaderboard_my_score(lb_data: dict, user_id: int):
    res = lb_data.get("result")
    if not isinstance(res, dict): return None, None
    my_score = res.get("myScore") or res.get("score") or res.get("totalScore")
    my_rank = res.get("myRank") or res.get("rank")
    if my_score is not None: return my_score, my_rank
    items = None
    for key in ("list", "items", "data", "records", "leaderboard"):
        v = res.get(key)
        if isinstance(v, list): items = v; break
    if isinstance(res, list): items = res
    if items:
        for it in items:
            if not isinstance(it, dict): continue
            if it.get("userId") == user_id or it.get("user_id") == user_id:
                return (it.get("score") or it.get("totalScore") or it.get("myScore"),
                        it.get("rank") or it.get("myRank"))
    return None, None


async def _probe_sync(session, secret, jwt, user_id, username, wallet):
    if not _is_valid_secret(secret): return False
    payload = {"userId": user_id, "username": username,
               "eventId": wallet["currentEventId"], "lastLevel": wallet["lastLevel"],
               "turnBuy": wallet["turnBuy"], "turnFree": wallet["turnFree"],
               "booster1": wallet["booster1"], "booster2": wallet["booster2"],
               "booster3": wallet["booster3"], "booster4": wallet["booster4"],
               "booster5": wallet["booster5"], "ruby": wallet["ruby"]}
    body, sig = _sign_payload(secret.strip(), payload)
    headers = {"Authorization": f"Bearer {jwt}", "Content-Type": "application/json",
               "X-Signature": sig}
    async with session.post(API_BASE + "/api/user/sync-data", data=body, headers=headers) as r:
        return r.status == 200


async def post_signed(session, path, jwt, payload):
    assert SECRET and _is_valid_secret(SECRET)
    body, sig = _sign_payload(SECRET, payload)
    headers = {"Authorization": f"Bearer {jwt}", "Content-Type": "application/json",
               "X-Signature": sig}
    async with session.post(API_BASE + path, data=body, headers=headers) as r:
        text = await r.text()
        try: return {"status": r.status, "json": json.loads(text)}
        except json.JSONDecodeError: return {"status": r.status, "text": text}


# ================= L80-only win (v26) =================

async def win_l80(session, jwt, user_id, level: int = 80) -> dict:
    """
    Win one level (default 80) with retry on 400 'wait a moment'.
    2s initial gap (L80_COOLDOWN), backoff ×1.5 on wait, cap 5s, hard cap 60s.
    """
    win_status = None
    win_msg = ""
    server_sec = None
    attempts = 0
    start_ts = time.time()
    timed_out = False
    last_ts = 0.0
    backoff = L80_COOLDOWN

    log(f"[*] win_l80 start: level={level} backoff={backoff:.2f}s")

    for attempt in range(MAX_WIN_RETRIES):
        attempts = attempt + 1
        elapsed = time.time() - start_ts
        if elapsed > LEVEL_TIMEOUT:
            timed_out = True
            log(f"[L{level}] TIMEOUT after {attempts-1} tries, {elapsed:.1f}s")
            break

        now = time.time()
        gap = backoff - (now - last_ts)
        if gap > 0:
            await asyncio.sleep(gap)

        try:
            r = await post_signed(session, "/api/holiday/level-win", jwt,
                                  {"userId": user_id, "level": level})
        except Exception as e:
            log(f"[L{level}] req exception try {attempts}: {type(e).__name__}: {e}")
            win_status = None
            win_msg = str(e)
            if attempt < 3:
                await asyncio.sleep(0.5 * (attempt + 1))
            continue

        win_status = r.get("status")
        win_msg = (r.get("json") or {}).get("message", "") or ""
        last_ts = time.time()

        if win_status == 200:
            log(f"[L{level}] win OK tries={attempts}")
            return {"ok": True, "status": 200, "attempts": attempts,
                    "server_sec": server_sec, "msg": win_msg}

        if win_status == 400 and "wait" in win_msg.lower():
            server_sec = _parse_wait_seconds(win_msg)
            old = backoff
            if server_sec is not None:
                backoff = min(L80_RETRY_MAX, max(backoff * 1.5, server_sec + 0.2))
            else:
                backoff = min(L80_RETRY_MAX, backoff * 1.5)
            log(f"[L{level}] wait try {attempts}/{MAX_WIN_RETRIES} "
                f"backoff {old:.2f}→{backoff:.2f} msg={win_msg[:50]}")
            continue

        log(f"[L{level}] err {win_status} try {attempts} msg={win_msg[:60]}")
        if attempt < 3:
            await asyncio.sleep(min(1.5, 0.5 * (attempt + 1)))
            continue
        break

    return {"ok": False, "status": win_status, "attempts": attempts,
            "server_sec": server_sec, "msg": win_msg,
            "reason": "timeout" if timed_out else "exhausted"}


# ================= Resolve =================

async def do_resolve(uid: int, phone_hint: str | None = None,
                     progress_cb=None) -> dict:
    global SECRET
    st = get_state(uid)
    SECRET = None

    async def cb(pct, text):
        if progress_cb: await progress_cb(pct, text)

    input_type = st.get("input_type")

    if input_type == "game_url":
        parsed = parse_game_url(st.get("input") or "")
        if not parsed: raise RuntimeError("invalid game URL")
        await cb(5, "game URL parse")
        st["access_token"] = parsed["access_token"]
        st["msisdn"] = parsed["msisdn"]
        st["lang"] = parsed["lang"]
        st["username_mojibake"] = parsed["username"]
        st["game_url"] = parsed["game_url"]
    elif input_type == "myid_jwt":
        token = st.get("token")
        if not token: raise RuntimeError("no token")
        sub = st.get("sub")
        display_moji = st.get("username_mojibake") or USERNAME_DEFAULT
        await cb(5, "download build files")
        data_p, wasm_p = await _download_build_files_async(cb)
        await cb(40, "extract secret candidates")
        cands = await asyncio.to_thread(_extract_secret_candidates, data_p, wasm_p)
        cands = [c.strip() for c in cands if _is_valid_secret(c.strip())]
        if not cands: raise RuntimeError("no 78-char candidate")
        log(f"[*] {len(cands)} candidate(s)")
        await cb(45, f"{len(cands)} candidate(s)")

        account_map = load_account_map()
        attempts = []
        if phone_hint: attempts.append(("hint", phone_hint))
        if sub and sub in account_map and account_map[sub].get("phone"):
            attempts.append(("saved", account_map[sub]["phone"]))
        attempts.append(("env", PHONE_DEFAULT))
        attempts.append(("empty", ""))

        gw = None; phone_used = None
        for idx, (source, phone) in enumerate(attempts):
            await cb(45 + idx * 3, f"gateway ({source})")
            g = await gateway_call(token, phone, display_moji)
            if g.get("status") in (301, 302, 303, 307, 308) and g.get("game_url"):
                gw = g; phone_used = phone; break
            gw = g
        if not gw or not gw.get("game_url"):
            return {"need_phone": True}

        parsed = parse_game_url(gw.get("game_url") or "")
        if not parsed: raise RuntimeError("gateway URL parse failed")
        st["access_token"] = parsed["access_token"]
        st["msisdn"] = parsed["msisdn"]
        st["lang"] = parsed["lang"]
        st["game_url"] = gw["game_url"]
        st["phone"] = phone_used

        if sub:
            account_map[sub] = {
                "phone": phone_used,
                "username_raw": st.get("username_raw", ""),
                "username_mojibake": display_moji,
                "last_ok": int(time.time()),
            }
            save_account_map(account_map)
        await cb(58, f"game URL ✓ ({phone_used})")
    else:
        raise RuntimeError("unknown input_type")

    await cb(60, "login → JWT")
    async with aiohttp.ClientSession(timeout=TIMEOUT) as session:
        jwt, user_id, server_username, login_result = await login_zero_sig(
            session, st["access_token"], st["msisdn"],
            st.get("username_mojibake") or USERNAME_DEFAULT, st["lang"])
        st["jwt"] = jwt; st["user_id"] = user_id; st["username"] = server_username
        game_phone = login_result.get("phoneNumber") or server_username
        st["game_phone"] = game_phone

        await cb(65, "wallet")
        wallet = await get_wallet(session, jwt, user_id, server_username)

        if input_type == "myid_jwt":
            await cb(68, f"probe secret 0/{len(cands)}")
            found = False
            for i, secret in enumerate(cands):
                pct = 68 + int((i + 1) / len(cands) * 22)
                await cb(pct, f"probe secret {i+1}/{len(cands)}")
                if await _probe_sync(session, secret, jwt, user_id, server_username, wallet):
                    SECRET = secret
                    CACHE_FILE.write_text(json.dumps({"secret": SECRET}))
                    found = True
                    log(f"[+] secret: {SECRET[:12]}...")
                    break
                await asyncio.sleep(0.1)
            if not found: raise RuntimeError("all candidates 401")
        else:
            if CACHE_FILE.exists():
                try:
                    cached = json.loads(CACHE_FILE.read_text()).get("secret")
                    if cached and _is_valid_secret(cached):
                        if await _probe_sync(session, cached, jwt, user_id, server_username, wallet):
                            SECRET = cached
                            log(f"[+] secret (cached): {SECRET[:12]}...")
                except Exception:
                    pass
            if not SECRET:
                await cb(70, "download build files")
                data_p, wasm_p = await _download_build_files_async(cb)
                cands = await asyncio.to_thread(_extract_secret_candidates, data_p, wasm_p)
                cands = [c.strip() for c in cands if _is_valid_secret(c.strip())]
                found = False
                for i, secret in enumerate(cands):
                    await cb(80 + int((i + 1) / max(1, len(cands)) * 15),
                             f"probe secret {i+1}/{len(cands)}")
                    if await _probe_sync(session, secret, jwt, user_id, server_username, wallet):
                        SECRET = secret
                        CACHE_FILE.write_text(json.dumps({"secret": SECRET}))
                        found = True; break
                    await asyncio.sleep(0.1)
                if not found: raise RuntimeError("all candidates 401")

        await cb(92, "turns")
        turns = {"turnBuy": wallet["turnBuy"], "turnFree": wallet["turnFree"],
                 "available": wallet["turnBuy"] + wallet["turnFree"],
                 "lastLevel": wallet["lastLevel"]}
        st["turns"] = turns

        if sub:
            account_map = load_account_map()
            if sub in account_map:
                account_map[sub]["user_id"] = user_id
                account_map[sub]["turns"] = turns
                account_map[sub]["game_phone"] = game_phone
                save_account_map(account_map)
        await cb(98, "saving")

    st["stage"] = "ready"
    st["phone_attempts"] = 0
    await cb(100, "ready")
    return {"need_phone": False}


# ================= L80-only stage (v26) =================

async def stage_l80_only(uid: int, progress_cb=None) -> str:
    global SECRET
    st = get_state(uid)
    if st["stage"] != "ready": raise RuntimeError("not ready")
    if not SECRET or not _is_valid_secret(SECRET): raise RuntimeError("secret invalid")

    total_score = int(st["total"])

    async with aiohttp.ClientSession(timeout=TIMEOUT) as session:
        jwt = st["jwt"]; user_id = st["user_id"]; username = st["username"]
        wallet_before = await get_wallet(session, jwt, user_id, username)
        active_events = await get_active_events(session, jwt, user_id, username)
        event_id = pick_event_id(wallet_before, active_events)

        lb_b = await get_leaderboard(session, jwt, user_id, event_id)
        before_score, before_rank = parse_leaderboard_my_score(lb_b, user_id)
        if before_score is None: before_score = 0

        log(f"[*] stage_l80_only start: user_id={user_id} "
            f"lastLevel={wallet_before.get('lastLevel')} "
            f"turns={wallet_before['turnBuy']+wallet_before['turnFree']} "
            f"score={total_score:,}")

        if progress_cb:
            await progress_cb(10, f"L80 pause {L80_COOLDOWN:.1f}s")
        await asyncio.sleep(L80_COOLDOWN)

        if progress_cb:
            await progress_cb(30, "L80 win...")
        rwin = await win_l80(session, jwt, user_id, SCORE_LEVEL)
        if not rwin["ok"]:
            return (f"v26 | L80 ONLY\n"
                    f"Win L80: ✗ {rwin.get('reason')} status={rwin.get('status')} "
                    f"tries={rwin.get('attempts')}\n"
                    f"msg: {(rwin.get('msg') or '')[:120]}\n"
                    f"add_score: skipped\n"
                    f"→ /play to retry, /menu")

        if progress_cb:
            await progress_cb(60, f"L80 win ✓ → pause {POST_L80_PAUSE:.1f}s")
        await asyncio.sleep(POST_L80_PAUSE)

        if progress_cb:
            await progress_cb(70, f"add_score {total_score:,}")
        rs = await post_signed(session, "/api/event/add_score", jwt, {
            "userId": user_id, "username": username,
            "eventId": event_id, "level": SCORE_LEVEL, "score": total_score})

        score_ok = (rs.get("status") == 200)
        score_msg = (rs.get("json") or {}).get("message", "") if isinstance(rs.get("json"), dict) else ""
        if score_ok:
            log(f"[+] add_score OK: {total_score:,}")
        else:
            log(f"[!] add_score FAIL: status={rs.get('status')} msg={score_msg[:80]}")

        if progress_cb:
            await progress_cb(85, "post-sync lastLevel=80")
        r = await post_signed(session, "/api/user/sync-data", jwt, {
            "userId": user_id, "username": username, "eventId": event_id,
            "lastLevel": MAX_LEVEL,
            "turnBuy": wallet_before["turnBuy"],
            "turnFree": wallet_before["turnFree"],
            "booster1": wallet_before["booster1"],
            "booster2": wallet_before["booster2"],
            "booster3": wallet_before["booster3"],
            "booster4": wallet_before["booster4"],
            "booster5": wallet_before["booster5"],
            "ruby": wallet_before["ruby"]})
        sync_ok = (r.get("status") == 200)

        try:
            wallet_after = await get_wallet(session, jwt, user_id, username)
        except Exception:
            wallet_after = wallet_before

        lb_a = await get_leaderboard(session, jwt, user_id, event_id)
        after_score, after_rank = parse_leaderboard_my_score(lb_a, user_id)
        if after_score is None: after_score = before_score

        new_turns = {"turnBuy": wallet_after["turnBuy"],
                     "turnFree": wallet_after["turnFree"],
                     "available": wallet_after["turnBuy"] + wallet_after["turnFree"],
                     "lastLevel": wallet_after["lastLevel"]}
        st["turns"] = new_turns
        sub = st.get("sub")
        if sub:
            account_map = load_account_map()
            if sub in account_map:
                account_map[sub]["turns"] = new_turns
                save_account_map(account_map)

        if progress_cb:
            await progress_cb(100, "done")

        lines = [
            f"v26 | L80 ONLY (no L1..79)",
            f"L80 win: ✓ tries={rwin['attempts']}",
            f"L80 add_score: {'✓' if score_ok else '✗'} "
            f"{total_score:,}" + ("" if score_ok else f" (status={rs.get('status')})"),
            f"Post-sync: {'✓' if sync_ok else '✗'} lastLevel={MAX_LEVEL}",
            f"Wallet after: lastLevel={wallet_after['lastLevel']} "
            f"turns={wallet_after['turnBuy']+wallet_after['turnFree']}",
            f"Score: {before_score} → {after_score} "
            f"(rank {before_rank} → {after_rank})",
            f"→ /play again | /total <n> | /menu",
        ]
        log(f"[+] stage_l80_only done: win={rwin['ok']} score={score_ok} "
            f"sync={sync_ok}")
        return "\n".join(lines)


# ================= UI =================

def menu_text(uid: int) -> str:
    st = get_state(uid)
    if st["stage"] == "need_phone":
        attempts = st.get("phone_attempts", 0)
        uname = (st.get("username_raw") or "?")[:25]
        if attempts > 0:
            return (f"📱 Phone မှားနေပါ ({attempts} attempt{'s' if attempts > 1 else ''})\n\n"
                    f"username: {uname}\n\n"
                    f"အခြား phone ကို ပို့ပါ — ဥပမာ 09660998888\n"
                    f"ပြန်စချင်ရင် /cancel")
        return (f"📱 Phone number လိုတယ်\n\n"
                f"username: {uname}\n\n"
                f"account ရဲ့ phone ကိုပို့ပါ — ဥပမာ 09666666666\n"
                f"ပြန်စချင်ရင် /cancel")
    if st["stage"] == "need_input":
        accs = load_account_map()
        return (f"Marble Jumble Bot {BOT_VERSION}\n"
                f"────────────────\n\n"
                f"MyID token (eyJ...) သို့မဟုတ် game URL ပို့ပါ\n\n"
                f"Accounts: {len(accs)}\n\n"
                f"Commands: /start /menu /list /howurl /diag /total /help")
    if st["stage"] == "ready":
        t = st.get("turns") or {}
        avail = t.get("available", 0)
        ll = t.get("lastLevel", "?")
        return (f"✓ Username: {st.get('username_raw') or '?'}\n"
                f"✓ Phone: {st.get('game_phone') or st.get('phone') or '?'}\n"
                f"✓ userId: {st.get('user_id', '?')} | lastLevel: {ll}\n"
                f"✓ Turns: {avail} | total: {st['total']:,}\n\n"
                f"▶ /play — L80 win + score {st['total']:,}\n"
                f"/total <n> — change score\n"
                f"/turns /list /help")
    return "⏳ resolving... /menu"


# ================= Handlers =================

async def cmd_start(update, ctx):
    uid = update.effective_user.id
    st = get_state(uid)
    await update.message.reply_text(menu_text(uid))
    await _apply_stage_commands(ctx.bot, uid, st["stage"])


async def cmd_menu(update, ctx):
    uid = update.effective_user.id
    st = get_state(uid)
    await update.message.reply_text(menu_text(uid))
    await _apply_stage_commands(ctx.bot, uid, st["stage"])


async def cmd_play(update, ctx):
    uid = update.effective_user.id
    st = get_state(uid)
    if st["stage"] != "ready":
        await update.message.reply_text("Play not ready — token resolve လုပ်ပြီးမှ\n\n" + menu_text(uid))
        await _apply_stage_commands(ctx.bot, uid, st["stage"])
        return
    msg = await update.message.reply_text(
        f"▶ L80 ONLY — pause {L80_COOLDOWN:.1f}s, win L80, add_score "
        f"{st['total']:,}, sync lastLevel=80")
    progress = Progress(msg)
    try:
        result = await stage_l80_only(uid, progress.cb)
        await msg.edit_text(result)
    except Exception as e:
        log(f"[!] cmd_play exception: {type(e).__name__}: {e}")
        await msg.edit_text(f"✗ {type(e).__name__}: {e}\n\n▶ /play | /menu")
    await _apply_stage_commands(ctx.bot, uid, "ready")


async def cmd_cancel(update, ctx):
    uid = update.effective_user.id
    st = get_state(uid)
    st["stage"] = "need_input"
    st["phone_attempts"] = 0
    await update.message.reply_text("Cancelled.\n\n" + menu_text(uid))
    await _apply_stage_commands(ctx.bot, uid, "need_input")


async def cmd_help(update, ctx):
    await update.message.reply_text(
        "Help\n────────────────\n"
        "Send MyID token (eyJ...) or game URL\n\n"
        "v26: L80 ONLY test.\n"
        f"/play → {L80_COOLDOWN:.1f}s pause → win L80 → add_score(total) → "
        f"sync lastLevel=80.\n"
        "No L1..79 loop. No bands.\n\n"
        "Commands: /play /turns /list /howurl /diag /total /menu /help")


async def cmd_turns(update, ctx):
    uid = update.effective_user.id
    st = get_state(uid)
    t = st.get("turns")
    if not t:
        await update.message.reply_text("Turns: (token resolve လုပ်ပြီးမှ)")
        return
    await update.message.reply_text(
        f"turnBuy: {t['turnBuy']}\n"
        f"turnFree: {t['turnFree']}\n"
        f"available: {t['available']}\n"
        f"lastLevel: {t.get('lastLevel', '?')}")


async def cmd_list(update, ctx):
    accs = load_account_map()
    if not accs:
        await update.message.reply_text("Account မရှိသေးပါ")
        return
    lines = [f"Accounts ({len(accs)}):"]
    for sub, a in accs.items():
        t = a.get("turns") or {}
        avail = t.get("available", "?")
        lines.append(f"• {a.get('phone', '?')} | {a.get('username_raw', '?')} | turns={avail}")
    await update.message.reply_text("\n".join(lines))


async def cmd_howurl(update, ctx):
    await update.message.reply_text(
        "Game URL ရနည်း:\n"
        "Termux: auto_login_marble.py → Redirect Location copy\n"
        "Laptop: F12 → Network → myid?msisdn=... URL copy")


async def cmd_diag(update, ctx):
    uid = update.effective_user.id
    st = get_state(uid)
    lines = [f"Bot {BOT_VERSION}",
             f"L80: pause={L80_COOLDOWN}s backoff={L80_RETRY_BACKOFF}→"
             f"{L80_RETRY_MAX}s timeout={LEVEL_TIMEOUT}s retries={MAX_WIN_RETRIES}",
             f"total={st.get('total', 0):,}"]
    for host in ("game-marble-gateway.jarvis.com.vn", "game-marble-api.jarvis.com.vn"):
        try:
            ip = socket.gethostbyname(host)
            lines.append(f"DNS {host.split('.')[0]}: {ip}")
        except Exception as e:
            lines.append(f"DNS FAIL: {e}")
    lines.append(f"stage={st.get('stage')} phone={st.get('phone', '?')}")
    accs = load_account_map()
    lines.append(f"accounts={len(accs)}")
    await update.message.reply_text("\n".join(lines))


async def cmd_total(update, ctx):
    uid = update.effective_user.id
    st = get_state(uid)
    if not ctx.args:
        await update.message.reply_text(f"Current: {st['total']:,}\nUsage: /total <number>")
        return
    try:
        n = int(ctx.args[0])
        if n < 0: raise ValueError
        st["total"] = n
        await update.message.reply_text(f"Total: {n:,}")
    except ValueError:
        await update.message.reply_text("number ပို့ပါ")


async def _run_resolve_with_progress(uid: int, msg, bot, phone_hint: str | None = None):
    st = get_state(uid)
    progress = Progress(msg)
    try:
        res = await do_resolve(uid, phone_hint=phone_hint, progress_cb=progress.cb)
        if res.get("need_phone"):
            st["stage"] = "need_phone"
            await msg.edit_text(menu_text(uid))
            await _apply_stage_commands(bot, uid, "need_phone")
            return
        await msg.edit_text(menu_text(uid))
        await _apply_stage_commands(bot, uid, "ready")
    except Exception as e:
        st["stage"] = "need_input"
        log(f"[!] resolve exception: {type(e).__name__}: {e}")
        await msg.edit_text(f"✗ {type(e).__name__}: {e}\n\n" + menu_text(uid))
        await _apply_stage_commands(bot, uid, "need_input")


async def handle_input(update, ctx):
    uid = update.effective_user.id
    st = get_state(uid)
    text = _clean_input(update.message.text or "")

    if st["stage"] == "need_phone":
        if not re.fullmatch(r"0\d{8,10}", text):
            await update.message.reply_text("Phone ပုံစံ မှားနေပါ\nဥပမာ — 09666666666")
            return
        st["phone_attempts"] = st.get("phone_attempts", 0) + 1
        sub = st.get("sub")
        if sub:
            account_map = load_account_map()
            account_map[sub] = {
                "phone": text,
                "username_raw": st.get("username_raw", ""),
                "username_mojibake": st.get("username_mojibake", ""),
                "last_ok": int(time.time()),
            }
            save_account_map(account_map)
        st["stage"] = "resolving"
        await _apply_stage_commands(ctx.bot, uid, "resolving")
        st["phone"] = text
        msg = await update.message.reply_text("⏳ Resolving...")
        await _run_resolve_with_progress(uid, msg, ctx.bot, phone_hint=text)
        return

    parsed = parse_game_url(text)
    if parsed:
        st["input"] = text
        st["input_type"] = "game_url"
        st["msisdn"] = parsed["msisdn"]
        st["username_mojibake"] = parsed["username"]
        st["username_raw"] = parsed["username"]
        st["phone"] = parsed["msisdn"]
        st["stage"] = "resolving"
        await _apply_stage_commands(ctx.bot, uid, "resolving")
        msg = await update.message.reply_text("⏳ Resolving game URL...")
        await _run_resolve_with_progress(uid, msg, ctx.bot)
        return

    if _is_jwt(text):
        if _is_game_jwt(text):
            await update.message.reply_text(
                "⚠ ဒါက game JWT — MyID token မဟုတ်ပါ\n"
                "MyID token (eyJ... ~1285 chars) ပို့ပါ")
            return
        claims = _jwt_claims(text) or {}
        sub = claims.get("sub")
        display_raw = claims.get("preferred_username", "") or ""
        display_moji = to_mojibake(display_raw) if display_raw else USERNAME_DEFAULT
        st["token"] = text
        st["input"] = text
        st["input_type"] = "myid_jwt"
        st["sub"] = sub
        st["username_raw"] = display_raw
        st["username_mojibake"] = display_moji
        st["stage"] = "resolving"
        st["phone_attempts"] = 0
        await _apply_stage_commands(ctx.bot, uid, "resolving")
        msg = await update.message.reply_text(
            f"✓ Username: {display_raw}\n"
            f"  (from token auto)\n\n"
            f"⏳ Resolving...")
        await _run_resolve_with_progress(uid, msg, ctx.bot)
        return

    await update.message.reply_text(
        "MyID token (eyJ...) သို့မဟုတ် game URL ပို့ပါ")


async def _post_init(app):
    try:
        await app.bot.set_my_commands(CMDS_INPUT)
    except Exception as e:
        log(f"[!] default commands: {type(e).__name__}: {e}")


def main():
    log(f"[*] Marble Jumble Bot {BOT_VERSION} — starting...")
    log(f"[*] v26: L80 ONLY. pause={L80_COOLDOWN}s, retry backoff "
        f"{L80_RETRY_BACKOFF}→{L80_RETRY_MAX}s, timeout={LEVEL_TIMEOUT}s")
    log(f"[*] DEFAULT_TOTAL={DEFAULT_TOTAL:,}")
    app = Application.builder().token(BOT_TOKEN).post_init(_post_init).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("menu", cmd_menu))
    app.add_handler(CommandHandler("play", cmd_play))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("turns", cmd_turns))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("howurl", cmd_howurl))
    app.add_handler(CommandHandler("diag", cmd_diag))
    app.add_handler(CommandHandler("total", cmd_total))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_input))
    app.run_polling()


if __name__ == "__main__":
    main()
