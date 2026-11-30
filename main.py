# Telegram deposit/withdraw bot with admin panel - Cloudflare Python Worker
# Secrets/vars:
#   BOT_TOKEN       Telegram bot token
#   ADMIN_ID        one Telegram user id, or several separated by commas (e.g. 111,222)
#   OWNER_ID        (optional) the owner's Telegram id. Defaults to the first ADMIN_ID. Only the owner
#                   can manage alt agents (Admin panel > Alt agent).
#   WEBHOOK_SECRET  random string (A-Z a-z 0-9 _ -). Telegram must send it back with every update.
#                   Open  https://<your-worker>/setup?key=<WEBHOOK_SECRET>  once to register the webhook.
# KV binding named SETTINGS (needed for settings, stats, conversation state, broadcast, saved accounts,
# request history, duplicate-receipt check, reject reasons, spam limit, one-open-request lock, bans).
# Keys: settings, stats, bans, open (index of open requests), user:<id>, state:<chat>, req:<id>,
# txn:<hash> / wc:<hash> (used receipts / codes).
import asyncio
import hashlib
import hmac
import json
import random
import re
import time
import traceback
from html import escape as esc, unescape
from urllib.parse import parse_qs, quote, urlparse

import js
from js import fetch as js_fetch
from pyodide.ffi import to_js
from workers import WorkerEntrypoint, Response

# Step markers: "<Title> · <step>". Also used to recognise replies when storage is off.
DEP1 = "Deposit · Step 1 of 3"
DEP2 = "Deposit · Step 2 of 3"
DEP3 = "Deposit · Step 3 of 3"
WIT1 = "Withdraw · Step 1 of 3"
WIT2 = "Withdraw · Step 2 of 3"
WIT3 = "Withdraw · Step 3 of 3"
SET_MARK = "Admin setting"

SUPPORT_USER = "Ethio_Agent_1xbet"  # support / admin username (without @)
MAX_SAVED = 3  # saved 1xBet IDs / withdraw accounts per user
MAX_TEXT = 1500  # max length of welcome / payment text
MAX_REQ_HOUR = 5  # requests (deposit + withdraw) one user can send per hour
HIST_MAX = 10  # requests kept in the user's record
REQ_TTL = 90 * 86400  # how long Approve / Reject buttons stay valid
TXN_TTL = 180 * 86400  # how long a used receipt / withdraw code stays blocked
PEND_TTL = 86400  # one open request per user; the lock frees itself after this long if no admin answers
BAN_SHOW = 20  # banned users listed (with Unban buttons) on the Bans screen
OPEN_SHOW = 8  # open requests listed on the admin "Open requests" screen
OPEN_MSG = "You already have a request waiting for the admin. Please wait for the reply before sending another."
BAN_MSG = "You are not allowed to use this bot."
PING_TTL = 900  # an online check stays answerable this long (seconds)
PING_STEP = 60  # Alt mode: no confirmation after this long -> the check is ALSO sent to the next agent (earlier cards stay valid)
PING_EXPIRE = 180  # an agent can confirm a check for this long after getting it, then their card expires
_PING_BUSY = set()  # online checks being moved to the next agent right now
PING_WAIT = 180  # after this long without an answer the customer is told the agent may be offline
PING_COOLDOWN = 60  # one online check per customer per minute (KV minimum TTL)
_NAMES = {}  # agent id -> display name
CACHE_TTL = 30  # seconds settings and the ban list are kept in memory
_CACHE = {}  # name -> (valid until, value)
_BUSY = set()  # request ids being approved / rejected right now (blocks double taps)
_SEEN = set()  # users this instance has already registered

# short key (used in callback_data) -> label
METHODS = {"c": "CBE", "t": "Telebirr", "b": "CBE Birr"}
LABEL_TO_KEY = {v: k for k, v in METHODS.items()}

DEFAULTS = {
    "dep_on": True,
    "wit_on": True,
    "min_dep": 50,
    "max_dep": 100000,
    "pay_info": "Ask the admin for payment details.",  # legacy free text, shown only when no payment methods are set
    "pay_methods": [],  # [{"n": "CBE", "a": "1000123456789"}, ...] shown with one-tap Copy buttons
    "welcome": "Request a deposit or withdrawal in just a few taps.",
    "support": SUPPORT_USER,
    "alt_on": False,  # Alt mode: requests go to the alt agents instead of the main admins
    "alts": [],  # Telegram ids of alt agents
    "alt_cur": "",  # the alt agent in use while Alt mode is on
    "alt_prof": {},  # alt agent id -> own settings (min_dep, max_dep, pay_info, support, dep_on, wit_on)
}
ALT_KEYS = ("min_dep", "max_dep", "pay_info", "support")  # what an alt agent can set for themself
MAX_ALTS = 5
MAX_PAY = 6  # payment methods (name + account) an admin / agent can list
PAY_NAME_MAX = 20  # max length of a payment method name (it is also the Copy button label)
STATS0 = {"dep_req": 0, "dep_ok": 0, "dep_no": 0, "dep_cl": 0,
          "wit_req": 0, "wit_ok": 0, "wit_no": 0, "wit_cl": 0}

# key -> (label, type). Type "rich" = text that keeps formatting (stored as Telegram HTML).
SETTING_INFO = {
    "min_dep": ("Minimum deposit (ETB)", "number"),
    "max_dep": ("Maximum deposit (ETB)", "number"),
    "pay_info": ("Payment details shown to depositors", "rich"),
    "welcome": ("Welcome message", "rich"),
    "support": ("Support username, without @ (send - to clear)", "text"),
}


# ---------- Formatting helpers ----------
def fmt(n):
    n = float(n)
    return f"{int(n):,}" if n == int(n) else f"{n:,.2f}"


def head(marker):
    """'Deposit · Step 1 of 3' -> bold title + plain step."""
    title, step = marker.split(" · ")
    return f"<b>{title}</b> · {step}"


def card(rows):
    """A tidy quoted block of 'Label  value' lines (values must already be HTML-safe)."""
    return "<blockquote>" + "\n".join(f"{k}  {v}" for k, v in rows) + "</blockquote>"


def err(text):
    return f"<i>{text}</i>\n\n"


def as_json(body):
    try:
        return json.loads(body)
    except Exception:
        return None


def parse_pay_name(text):
    """Payment method name, e.g. 'CBE' or 'Telebirr'. Returns None if empty or too long."""
    name = " ".join((text or "").split())
    return name if 0 < len(name) <= PAY_NAME_MAX else None


def parse_pay_acc(text):
    """Account number / phone. Spaces are removed so Copy gives a clean value. None if invalid."""
    acc = re.sub(r"\s+", "", text or "")
    return acc if re.fullmatch(r"[A-Za-z0-9+\-_.]{3,40}", acc) else None


def clean_methods(items):
    return [
        {"n": str(m["n"]), "a": str(m["a"])}
        for m in (items or [])
        if isinstance(m, dict) and m.get("n") and m.get("a")
    ][:MAX_PAY]


def pay_copy_rows(methods):
    """One 'Copy <name>' button per method (two per row). copy_text copies on tap, no server round trip."""
    btns = [{"text": f"Copy {m['n']}"[:60], "copy_text": {"text": m["a"][:256]}} for m in methods]
    return [btns[i:i + 2] for i in range(0, len(btns), 2)]


# ---------- Rich text: Telegram formatting / Markdown -> Telegram HTML ----------
FORMAT_TYPES = {
    "bold", "italic", "underline", "strikethrough", "spoiler", "code", "pre",
    "text_link", "blockquote", "expandable_blockquote",
}


def _entity_tags(e):
    t = e.get("type")
    if t == "bold":
        return "<b>", "</b>"
    if t == "italic":
        return "<i>", "</i>"
    if t == "underline":
        return "<u>", "</u>"
    if t == "strikethrough":
        return "<s>", "</s>"
    if t == "spoiler":
        return "<tg-spoiler>", "</tg-spoiler>"
    if t == "code":
        return "<code>", "</code>"
    if t == "pre":
        return "<pre>", "</pre>"
    if t == "blockquote":
        return "<blockquote>", "</blockquote>"
    if t == "expandable_blockquote":
        return "<blockquote expandable>", "</blockquote>"
    if t == "text_link":
        url = e.get("url") or ""
        if url.startswith(("http://", "https://", "tg://")):
            return f'<a href="{esc(url)}">', "</a>"
    return None


def entities_to_html(text, entities):
    """Turn a message's Telegram entities (UTF-16 offsets) into HTML."""
    data = text.encode("utf-16-le")
    n = len(data) // 2
    items = []
    for e in entities or []:
        tags = _entity_tags(e)
        if not tags:
            continue
        start = e.get("offset", 0)
        end = min(start + e.get("length", 0), n)
        if start < n and end > start:
            items.append((start, end, tags[0], tags[1]))
    items.sort(key=lambda x: (x[0], -x[1]))

    out, stack, pos = [], [], 0

    def emit(upto):
        nonlocal pos
        if upto > pos:
            out.append(esc(data[pos * 2:upto * 2].decode("utf-16-le", "replace")))
            pos = upto

    for start, end, o, c in items:
        while stack and stack[-1][0] <= start:
            emit(stack[-1][0])
            out.append(stack.pop()[1])
        emit(start)
        out.append(o)
        stack.append((end, c))
    while stack:
        emit(stack[-1][0])
        out.append(stack.pop()[1])
    emit(n)
    return "".join(out)


def markdown_to_html(text):
    """Small Markdown subset: **bold**, __underline__, *italic* / _italic_, ~~strike~~, `code`, [text](url)."""
    codes, links = [], []

    def stash_code(m):
        codes.append(m.group(1))
        return f"\x00{len(codes) - 1}\x00"

    t = re.sub(r"`([^`\n]+)`", stash_code, text)
    t = esc(t)

    def stash_link(m):
        links.append(f'<a href="{m.group(2)}">{m.group(1)}</a>')
        return f"\x01{len(links) - 1}\x01"

    t = re.sub(r"\[([^\]\n]+)\]\(((?:https?|tg)://[^\s)]+)\)", stash_link, t)
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t, flags=re.S)
    t = re.sub(r"__(.+?)__", r"<u>\1</u>", t, flags=re.S)
    t = re.sub(r"~~(.+?)~~", r"<s>\1</s>", t, flags=re.S)
    t = re.sub(r"(?<![\w*])\*(?!\s)([^*\n]+?)(?<!\s)\*(?![\w*])", r"<i>\1</i>", t)
    t = re.sub(r"(?<![\w_])_(?!\s)([^_\n]+?)(?<!\s)_(?![\w_])", r"<i>\1</i>", t)
    t = re.sub(r"\x01(\d+)\x01", lambda m: links[int(m.group(1))], t)
    t = re.sub(r"\x00(\d+)\x00", lambda m: f"<code>{esc(codes[int(m.group(1))])}</code>", t)
    return t


def html_ok(h):
    """True when every tag is closed in the right order (Telegram rejects the message otherwise)."""
    stack = []
    for m in re.finditer(r"<(/?)([a-z-]+)[^>]*>", h):
        if m.group(1):
            if not stack or stack.pop() != m.group(2):
                return False
        else:
            stack.append(m.group(2))
    return not stack


def plain(h):
    """Telegram HTML -> plain text (last-resort fallback)."""
    return unescape(re.sub(r"<[^>]+>", "", h))


def to_html(text, entities):
    """Keep whatever formatting the admin used: Telegram's own, or typed Markdown.
    If the result would be broken HTML, fall back to the plain text."""
    if any(e.get("type") in FORMAT_TYPES for e in (entities or [])):
        out = entities_to_html(text, entities)
    else:
        out = markdown_to_html(text)
    return out if html_ok(out) else esc(text)


# ---------- Parsing / validation ----------
def parse_amount(text):
    try:
        n = float(str(text or "").replace(",", "").strip())
    except ValueError:
        return None
    if n > 0 and n < 1e12:
        n = round(n, 2)
        return int(n) if n == int(n) else n
    return None


def parse_xbet_id(text):
    t = str(text or "").strip().replace(" ", "")
    return t if re.fullmatch(r"\d{5,15}", t) else None


def parse_wit_code(text):
    """Withdraw code: exactly 4 letters / digits, upper and lower case are different."""
    t = str(text or "").strip().replace(" ", "")
    return t if re.fullmatch(r"[A-Za-z0-9]{4}", t) else None


def parse_account(method, text):
    """CBE: 13-digit account. Telebirr / CBE Birr: Ethiopian phone number (09.. or 07..)."""
    t = str(text or "").strip().replace(" ", "").replace("-", "")
    if method == "c":
        return t if re.fullmatch(r"\d{13}", t) else None
    if t.startswith("+251"):
        t = "0" + t[4:]
    elif t.startswith("251") and len(t) == 12:
        t = "0" + t[3:]
    return t if re.fullmatch(r"0[79]\d{8}", t) else None


def user_label(u):
    name = " ".join(x for x in [u.get("first_name"), u.get("last_name")] if x)
    return f"{name} (@{u['username']})" if u.get("username") else name


def force_reply(placeholder):
    return {"force_reply": True, "input_field_placeholder": placeholder}


def new_rid():
    return "".join(random.choices("abcdefghijklmnopqrstuvwxyz0123456789", k=8))


def hkey(prefix, value):
    return prefix + hashlib.sha256(value.encode()).hexdigest()[:32]


def _file_id(msg, key):
    """Unique id of the photo / file. Never raises (falls back to a random id)."""
    try:
        v = msg.get(key)
        if key == "photo":
            v = list(v)[-1]  # biggest size is last
        for getter in (lambda o: o["file_unique_id"], lambda o: getattr(o, "file_unique_id")):
            try:
                got = getter(v)
                if got:
                    return str(got)
            except Exception:
                pass
    except Exception:
        print("file id error", traceback.format_exc())
    return new_rid()


def proof_ident(msg):
    """What identifies a payment proof: a photo / file id, or a normalised transaction ID.
    None means the message is not a usable proof."""
    if msg.get("photo"):
        return "p:" + _file_id(msg, "photo")
    if msg.get("document"):
        return "d:" + _file_id(msg, "document")
    t = re.sub(r"\s+", "", str(msg.get("text") or "")).upper()
    if len(t) >= 6 and re.search(r"\d", t) and not t.startswith("/"):
        return "t:" + t
    return None


class Bot:
    def __init__(self, env):
        self.token = env.BOT_TOKEN
        raw_admin = getattr(env, "ADMIN_ID", None)
        self.admins = (
            [p.strip() for p in str(raw_admin).replace(";", ",").split(",") if p.strip()]
            if raw_admin else []
        )
        self.admin_id = self.admins[0] if self.admins else None
        self.alts = []  # alt agents (loaded from storage on every update, see load_alts)
        self.alt_on = False
        self.alt_cur = None  # the alt agent in use
        raw_owner = getattr(env, "OWNER_ID", None)
        self.owner = str(raw_owner).strip() if raw_owner else self.admin_id
        if self.owner and self.owner not in self.admins:
            self.admins.insert(0, self.owner)
        self.secret = getattr(env, "WEBHOOK_SECRET", None)
        self.kv = getattr(env, "SETTINGS", None)
        self.env_ref = env
        self.pm = None  # id of the bot message currently on screen (edited in place)
        self._u = {}  # user id -> record
        self._fresh = set()  # records that were not stored yet (new user / old layout)
        self._ro = set()  # records we could not read: never written back
        self._state = {}  # chat id -> state as stored (None = known to be empty)

    # ---------- Telegram + storage helpers ----------
    async def tg(self, method, payload):
        options = to_js(
            {
                "method": "POST",
                "headers": {"Content-Type": "application/json"},
                "body": json.dumps(payload),
            },
            dict_converter=js.Object.fromEntries,
        )
        resp = await js_fetch(f"https://api.telegram.org/bot{self.token}/{method}", options)
        body = await resp.text()
        if resp.status != 200:
            print(method, resp.status, body)
        return body

    async def tg_text(self, method, payload):
        """sendMessage / editMessageText. If Telegram can't parse the HTML, retry as plain text."""
        body = await self.tg(method, payload)
        d = as_json(body)
        if d and not d.get("ok") and "parse entities" in str(d.get("description", "")).lower():
            p = {**payload, "text": plain(payload.get("text", ""))}
            p.pop("parse_mode", None)
            body = await self.tg(method, p)
        return body

    async def send(self, chat_id, text, markup=None, reply_to=None):
        payload = {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
        if markup:
            payload["reply_markup"] = markup
        if reply_to:
            payload["reply_to_message_id"] = reply_to
            payload["allow_sending_without_reply"] = True
        return await self.tg_text("sendMessage", payload)

    async def delete(self, chat_id, mid):
        if mid:
            await self.tg("deleteMessage", {"chat_id": chat_id, "message_id": mid})

    async def ui(self, chat_id, text, markup=None):
        """Show a screen by editing the message already on screen; send a new one only if needed."""
        if self.pm and not (markup and "force_reply" in markup):
            payload = {
                "chat_id": chat_id,
                "message_id": self.pm,
                "text": text,
                "parse_mode": "HTML",
                "reply_markup": markup if markup else {"inline_keyboard": []},
            }
            d = as_json(await self.tg_text("editMessageText", payload))
            if d and (d.get("ok") or "not modified" in str(d.get("description", "")).lower()):
                return
        elif self.pm:
            await self.delete(chat_id, self.pm)
        d = as_json(await self.send(chat_id, text, markup))
        self.pm = ((d or {}).get("result") or {}).get("message_id")

    async def step(self, chat_id, text, markup, st):
        """Show a screen and remember which step (and which message) we're on."""
        await self.ui(chat_id, text, markup)
        if self.pm:
            st = {**st, "pm": self.pm}
        await self.set_state(chat_id, st)

    async def answer(self, q, text=None, alert=False):
        if not q.get("id"):  # started by a /command, not a button: show the note as a normal message
            if text:
                await self.send(q["message"]["chat"]["id"], esc(text),
                                {"inline_keyboard": [[{"text": "Main menu", "callback_data": "menu"}]]})
            return None
        payload = {"callback_query_id": q["id"]}
        if text:
            payload["text"] = text
            payload["show_alert"] = alert
        return await self.tg("answerCallbackQuery", payload)

    async def kv_get(self, key, default):
        if self.kv is None:
            return default
        try:
            raw = await self.kv.get(key)
            if isinstance(raw, str):
                data = json.loads(raw)
                if isinstance(default, dict) and isinstance(data, dict):
                    return {**default, **data}
                return data
        except Exception:
            print("KV read error", traceback.format_exc())
        return default

    async def kv_exists(self, key):
        if self.kv is None:
            return False
        try:
            return isinstance(await self.kv.get(key), str)
        except Exception:
            print("KV read error", traceback.format_exc())
            return False

    async def kv_set(self, key, value, ttl=None):
        if self.kv is None:
            return False
        try:
            if ttl:
                opts = to_js({"expirationTtl": int(ttl)}, dict_converter=js.Object.fromEntries)
                await self.kv.put(key, json.dumps(value), opts)
            else:
                await self.kv.put(key, json.dumps(value))
            return True
        except Exception:
            print("KV write error", traceback.format_exc())
            return False

    async def settings(self):
        """Settings rarely change, so they are kept in memory."""
        hit = _CACHE.get("settings")
        if hit and hit[0] > time.time():
            return dict(hit[1])
        if self.kv is None:
            return dict(DEFAULTS)
        try:
            raw = await self.kv.get("settings")
            stored = json.loads(raw) if isinstance(raw, str) else {}
        except Exception:
            print("settings read error", traceback.format_exc())
            return dict(DEFAULTS)
        s = {**DEFAULTS, **stored} if isinstance(stored, dict) else dict(DEFAULTS)
        _CACHE["settings"] = (time.time() + CACHE_TTL, s)
        return dict(s)

    async def eff_settings(self):
        """What customers see: the main settings, overridden by the alt agent in use while Alt mode is on."""
        s = await self.settings()
        if not (self.alt_on and self.alt_cur):
            return s
        prof = (s.get("alt_prof") or {}).get(self.alt_cur) or {}
        for k in ALT_KEYS:
            if k in prof:
                s[k] = prof[k]
        # never show the main admin's account while an agent is in use
        s["pay_methods"] = list(prof.get("pay_methods") or [])
        # the main switches stay a master kill-switch; the agent has their own on top
        s["dep_on"] = bool(s["dep_on"]) and bool(prof.get("dep_on", True))
        s["wit_on"] = bool(s["wit_on"]) and bool(prof.get("wit_on", True))
        return s

    async def save_settings(self, s):
        ok = await self.kv_set("settings", s)
        if ok:
            _CACHE["settings"] = (time.time() + CACHE_TTL, dict(s))
        return ok

    def is_admin(self, uid):
        return str(uid) in self.admins

    def is_agent(self, uid):
        """Admins and alt agents can handle requests; only admins get the admin panel."""
        return str(uid) in self.admins or str(uid) in self.alts

    async def load_alts(self):
        s = await self.settings()
        self.alts = [str(x) for x in (s.get("alts") or []) if str(x).isdigit()]
        cur = str(s.get("alt_cur") or "")
        self.alt_cur = cur if cur in self.alts else (self.alts[0] if self.alts else None)
        self.alt_on = bool(s.get("alt_on")) and bool(self.alt_cur)

    def recipients(self):
        """Who gets new requests and online checks: the alt agent in use while Alt mode is on."""
        return [self.alt_cur] if self.alt_on and self.alt_cur else list(self.admins)

    def is_owner(self, uid):
        return bool(self.owner) and str(uid) == str(self.owner)

    async def agent_name(self, aid):
        aid = str(aid)
        if aid in _NAMES:
            return _NAMES[aid]
        name = f"Agent {aid}"
        try:
            r = (as_json(await self.tg("getChat", {"chat_id": aid})) or {}).get("result") or {}
            n = " ".join(x for x in [r.get("first_name"), r.get("last_name")] if x) or r.get("title")
            if n:
                name = f"{n} (@{r['username']})" if r.get("username") else n
        except Exception:
            print("agent name error", traceback.format_exc())
        _NAMES[aid] = name[:40]
        return _NAMES[aid]

    # ---------- Conversation state (so users can just type) ----------
    async def get_state(self, cid):
        if self.kv is None:
            return None
        k = str(cid)
        if k in self._state:
            return self._state[k]
        try:
            raw = await self.kv.get(f"state:{cid}")
            st = json.loads(raw) if isinstance(raw, str) else None
        except Exception:
            print("state read error", traceback.format_exc())
            return None
        self._state[k] = st
        return st

    async def set_state(self, cid, st):
        if self.kv is None:
            return
        k = str(cid)
        if k in self._state and self._state[k] == st:
            return
        try:
            opts = to_js({"expirationTtl": 3600}, dict_converter=js.Object.fromEntries)
            await self.kv.put(f"state:{cid}", json.dumps(st), opts)
            self._state[k] = st
        except Exception:
            print("state write error", traceback.format_exc())

    async def clear_state(self, cid, notify=True):
        """Drop the saved step. If an admin was about to give a reject reason and walks away,
        the user still gets the rejection (without a reason)."""
        if self.kv is None:
            return
        k = str(cid)
        try:
            if k in self._state:
                st = self._state[k]
                if not st:
                    return
            elif self.is_agent(cid):
                raw = await self.kv.get(f"state:{cid}")
                st = json.loads(raw) if isinstance(raw, str) else None
                if not st:
                    self._state[k] = None
                    return
            else:
                st = None
            await self.kv.delete(f"state:{cid}")
            self._state[k] = None
            if notify and st and st.get("step") == "reason":
                await self.notify_decision(st["uid"], st["kind"], st["ref"], False, None)
        except Exception:
            print("state delete error", traceback.format_exc())

    def prompt_markup(self, placeholder):
        if self.kv is not None:
            return {"inline_keyboard": [[{"text": "Cancel", "callback_data": "cancel"}]]}
        return force_reply(placeholder)

    def how_to(self):
        return "Type it below." if self.kv is not None else "Reply to this message."

    # ---------- Users (for broadcast) ----------
    async def touch(self, uid):
        uid = str(uid)
        if self.kv is None or not uid or uid in _SEEN:
            return
        await self.urec(uid)
        if uid in self._ro:
            return
        if uid in self._fresh:
            await self.usave(uid)
            if uid in self._fresh:
                return
        if len(_SEEN) > 50000:
            _SEEN.clear()
        _SEEN.add(uid)

    async def list_users(self):
        """Everyone who talked to the bot, except banned users."""
        ids = await self._list_ids("user:")
        if not ids:
            return ids
        bans = await self.bans()
        return [i for i in ids if i not in bans]

    async def _list_ids(self, prefix):
        ids, cursor = [], None
        if self.kv is None:
            return ids
        try:
            while True:
                opts = {"prefix": prefix, "limit": 1000}
                if cursor:
                    opts["cursor"] = cursor
                res = await self.kv.list(to_js(opts, dict_converter=js.Object.fromEntries))
                data = json.loads(js.JSON.stringify(res))
                ids += [k["name"][len(prefix):] for k in data.get("keys", [])]
                if data.get("list_complete") or not data.get("cursor"):
                    break
                cursor = data["cursor"]
        except Exception:
            print("list users error", traceback.format_exc())
        return ids

    # ---------- One record per user (user:<id>) ----------
    async def _saved(self, key):
        items = await self.kv_get(key, [])
        return items if isinstance(items, list) else []

    async def urec(self, uid):
        """The user's record, read once per update and kept in memory. Change it, then call usave()."""
        uid = str(uid)
        rec = self._u.get(uid)
        if rec is not None:
            return rec
        rec = {"v": 1, "x": [], "a": [], "h": []}
        self._u[uid] = rec
        if self.kv is None:
            return rec
        try:
            raw = await self.kv.get(f"user:{uid}")
            data = json.loads(raw) if isinstance(raw, str) else None
        except Exception:
            print("user read error", traceback.format_exc())
            self._ro.add(uid)
            return rec
        if isinstance(data, dict) and data.get("v") == 1:
            self._u[uid] = rec = data
            return rec
        self._fresh.add(uid)
        if data is not None:
            rec["x"], rec["a"], rec["h"] = await asyncio.gather(
                *[self._saved(f"{p}:{uid}") for p in ("xids", "accts", "hist")]
            )
        return rec

    async def usave(self, uid):
        uid = str(uid)
        if self.kv is None or uid in self._ro or uid not in self._u:
            return
        if await self.kv_set(f"user:{uid}", self._u[uid]):
            self._fresh.discard(uid)

    async def get_accounts(self, uid):
        items = (await self.urec(uid)).get("a") or []
        return [a for a in items if isinstance(a, dict) and a.get("m") in METHODS and a.get("a")][:MAX_SAVED]

    async def get_xids(self, uid):
        items = (await self.urec(uid)).get("x") or []
        return [a for a in items if isinstance(a, dict) and a.get("a")][:MAX_SAVED]

    async def get_hist(self, uid):
        items = (await self.urec(uid)).get("h")
        return items if isinstance(items, list) else []

    @staticmethod
    def _remember(items, new, same):
        """Known item -> use count +1. New item -> added, or replaces the least-used one."""
        now = int(time.time())
        for it in items:
            if same(it):
                it["n"] = int(it.get("n", 0)) + 1
                it["t"] = now
                break
        else:
            new.update({"n": 1, "t": now})
            if len(items) < MAX_SAVED:
                items.append(new)
            else:
                victim = min(range(len(items)), key=lambda i: (items[i].get("n", 0), items[i].get("t", 0)))
                items[victim] = new
        return items

    async def note_request(self, uid, rid, kind, ref, delivered, xid=None, account=None):
        """A request went to the admin. Spam counter, open-request lock, saved ID / account and history
        are all updated in the user's record and stored with ONE write."""
        rec = await self.urec(uid)
        now = int(time.time())
        if not self.is_admin(uid):
            n, t = rec.get("rl") or [0, 0]
            rec["rl"] = [1, now] if now - int(t) >= 3600 else [int(n) + 1, int(t)]
            if delivered:
                rec["p"] = [rid, now]
        if xid:
            rec["x"] = self._remember(await self.get_xids(uid), {"a": xid}, lambda a: a["a"] == xid)
        if account:
            mkey, acct = account
            rec["a"] = self._remember(
                await self.get_accounts(uid), {"m": mkey, "a": acct},
                lambda a: a["m"] == mkey and a["a"] == acct,
            )
        rec["h"] = (await self.get_hist(uid) + [{"r": rid, "k": kind, "a": ref, "s": "p", "t": now}])[-HIST_MAX:]
        await self.usave(uid)

    # ---------- Open-requests index (one small key, so listing never needs many reads) ----------
    async def open_all(self):
        idx = await self.kv_get("open", {})
        cut = int(time.time()) - REQ_TTL
        return {r: v for r, v in idx.items() if isinstance(v, dict) and int(v.get("t", 0)) > cut}

    async def open_add(self, rid, item):
        idx = await self.open_all()
        idx[rid] = item
        await self.kv_set("open", idx)

    async def open_drop(self, rid):
        idx = await self.open_all()
        if rid in idx:
            del idx[rid]
            await self.kv_set("open", idx)

    # ---------- User menu ----------
    def support_url(self, s):
        return f"https://t.me/{s.get('support') or SUPPORT_USER}"

    def menu_markup(self, s, admin=False):
        rows = [
            [
                {"text": "Deposit", "callback_data": "deposit"},
                {"text": "Withdraw", "callback_data": "withdraw"},
            ],
            [{"text": "My request", "callback_data": "hist"}, {"text": "Refer", "callback_data": "ref"}],
            [{"text": "Is agent online?", "callback_data": "ao:ask"}],
            [{"text": "Contact support", "url": self.support_url(s)}],
        ]
        if admin:
            rows.pop(2)  # admins don't need the online check
            rows.append([{"text": "Admin panel", "callback_data": "adm:home"}])
        elif self.alt_on:
            rows.pop(2)  # Alt mode: the bot checks the agent by itself when the customer taps Deposit / Withdraw
        return {"inline_keyboard": rows}

    def locked_markup(self, s, uid):
        """Keyboard for screens shown while the user's request is waiting: no Deposit / Withdraw."""
        if self.is_admin(uid):
            return self.menu_markup(s, True)
        rows = [
            [{"text": "My request", "callback_data": "hist"}, {"text": "Refer", "callback_data": "ref"}],
            [{"text": "Is agent online?", "callback_data": "ao:ask"}],
            [{"text": "Contact support", "url": self.support_url(s)}],
        ]
        if self.alt_on:
            rows.pop(1)
        return {"inline_keyboard": rows}

    def sent_markup(self, s, uid):
        """Keyboard under 'Request sent': My request for users, full menu for admins."""
        if self.is_admin(uid):
            return self.menu_markup(s, True)
        return {"inline_keyboard": [[{"text": "My request", "callback_data": "hist"}]]}

    async def user_markup(self, s, uid):
        if await self.has_open_request(uid):
            return self.locked_markup(s, uid)
        return self.menu_markup(s, self.is_admin(uid))

    def menu_view(self, s, uid):
        text = f"<b>Welcome</b>\n\n{s['welcome']}"
        markup = self.menu_markup(s, self.is_admin(uid))
        if str(uid) in self.alts and not self.is_admin(uid):
            markup["inline_keyboard"].append([{"text": "My agent settings", "callback_data": "ag:home"}])
        return text, markup

    async def menu(self, chat_id, uid=None):
        s = await self.eff_settings()
        text, markup = self.menu_view(s, uid)
        if await self.has_open_request(uid):
            text += "\n\n<i>Your request is waiting for the admin's review.</i>"
            markup = self.locked_markup(s, uid)
        await self.ui(chat_id, text, markup)

    # ---------- Admin panel ----------
    def panel_view(self, s, note=""):
        warn = "" if self.kv is not None else err("Storage not connected. Settings can't be saved.")
        if not self.secret:
            warn += err("WEBHOOK_SECRET is not set. Anyone can send fake updates to this bot.")
        support = f"@{esc(s['support'])}" if s["support"] else "not set"
        rows = [
            ("Deposits", "<b>On</b>" if s["dep_on"] else "<b>Off</b>"),
            ("Withdrawals", "<b>On</b>" if s["wit_on"] else "<b>Off</b>"),
            ("Deposit limits", f"{fmt(s['min_dep'])} – {fmt(s['max_dep'])} ETB"),
            ("Payment", esc(", ".join(m["n"] for m in clean_methods(s.get("pay_methods")))) or "<i>not set</i>"),
            ("Support", support),
            ("Alt mode", f"<b>On</b> · {len(s.get('alts') or [])} agent(s)" if s.get("alt_on") else "<b>Off</b>"),
        ]
        text = f"<b>Admin panel</b>\n\n{note}{warn}{card(rows)}\n\nTap an option to change it."
        markup = {"inline_keyboard": [
            [
                {"text": f"Deposits: {'On' if s['dep_on'] else 'Off'}", "callback_data": "adm:tdep"},
                {"text": f"Withdrawals: {'On' if s['wit_on'] else 'Off'}", "callback_data": "adm:twit"},
            ],
            [
                {"text": "Min deposit", "callback_data": "adm:set:min_dep"},
                {"text": "Max deposit", "callback_data": "adm:set:max_dep"},
            ],
            [
                {"text": "Payment methods", "callback_data": "adm:pm"},
                {"text": "Welcome text", "callback_data": "adm:set:welcome"},
            ],
            [
                {"text": "Support", "callback_data": "adm:set:support"},
                {"text": "Stats", "callback_data": "adm:stats"},
            ],
            [
                {"text": "Broadcast", "callback_data": "adm:bc"},
                {"text": "Bans", "callback_data": "adm:bans"},
            ],
            [
                {"text": "Open requests", "callback_data": "adm:reqs"},
                {"text": "Alt agent", "callback_data": "adm:alt"},
            ],
            [{"text": "Main menu", "callback_data": "menu"}],
        ]}
        return text, markup

    async def send_panel(self, chat_id):
        text, markup = self.panel_view(await self.settings())
        await self.ui(chat_id, text, markup)

    async def stats_view(self):
        st = await self.kv_get("stats", dict(STATS0))

        def block(title, p):
            pending = max(st[f"{p}_req"] - st[f"{p}_ok"] - st[f"{p}_no"] - st[f"{p}_cl"], 0)
            return (
                f"<b>{title}</b>\n"
                + card([
                    ("Requests", st[f"{p}_req"]),
                    ("Approved", st[f"{p}_ok"]),
                    ("Rejected", st[f"{p}_no"]),
                    ("Closed", st[f"{p}_cl"]),
                    ("Pending", pending),
                ])
            )

        text = f"<b>Stats</b>\n\n{block('Deposits', 'dep')}\n\n{block('Withdrawals', 'wit')}"
        if self.kv is not None:
            text += f"\n\n<b>Users</b>\n{card([('Registered', len(await self.list_users()))])}"
        else:
            text += "\n\n" + err("Storage not connected. Stats aren't being recorded.").strip()
        markup = {"inline_keyboard": [[{"text": "Back", "callback_data": "adm:home"}]]}
        return text, markup

    async def bump(self, key):
        if self.kv is None:
            return
        st = await self.kv_get("stats", dict(STATS0))
        st[key] = st.get(key, 0) + 1
        await self.kv_set("stats", st)

    async def save_setting(self, chat_id, key, text, entities=None):
        if key not in SETTING_INFO:
            return await self.send_panel(chat_id)
        label, kind = SETTING_INFO[key]
        s = await self.settings()

        if kind == "number":
            value = parse_amount(text)
            if value is None:
                return await self.ask_setting(chat_id, key, error=True)
        elif kind == "rich":
            if not text.strip() or len(text) > MAX_TEXT:
                return await self.ask_setting(chat_id, key, error=True)
            value = to_html(text.strip(), entities)
        else:
            value = text.strip()
            if key == "support":
                value = "" if value == "-" else re.sub(r"[^A-Za-z0-9_]", "", value.lstrip("@"))
            elif not value:
                return await self.ask_setting(chat_id, key, error=True)
            value = value[:500]

        s[key] = value
        saved = await self.save_settings(s)
        await self.clear_state(chat_id)
        if saved:
            note = f"<b>Saved</b> · {esc(label)}\n\n"
        else:
            note = err("Couldn't save. Connect a KV namespace named <code>SETTINGS</code> first.")
        text_out, markup = self.panel_view(s, note)
        await self.ui(chat_id, text_out, markup)

    async def ask_setting(self, chat_id, key, error=False):
        label, kind = SETTING_INFO[key]
        if error and kind == "rich":
            note = err(f"That text isn't valid. Send up to {MAX_TEXT} characters.")
        else:
            note = err("That value isn't valid. Try again.") if error else ""
        hint = "a number" if kind == "number" else "your text"
        extra = ""
        if kind == "rich":
            extra = (
                "\n<i>Formatting is kept. Use Telegram's formatting, or type "
                "**bold**, _italic_, __underline__, ~~strike~~, `code`, [text](https://link).</i>\n"
            )
        ref = "" if self.kv is not None else f"\n\n<i>ref: {key}</i>"
        text = (
            f"<b>{SET_MARK}</b>\n\n{note}"
            f"<b>{esc(label)}</b>\nSend {hint}.\n{extra}\n"
            f"{self.how_to()}{ref}"
        )
        await self.step(chat_id, text, self.prompt_markup(label[:60]), {"step": "set", "key": key})

    # ---------- Broadcast (admin) ----------
    async def ask_broadcast(self, chat_id):
        if self.kv is None:
            return await self.ui(
                chat_id,
                "Broadcast needs storage. Connect a KV namespace named <code>SETTINGS</code> first.",
                {"inline_keyboard": [[{"text": "Back", "callback_data": "adm:home"}]]},
            )
        await self.step(
            chat_id,
            "<b>Broadcast</b>\n\n"
            "Send the message everyone should receive. Text, photo, video or any file works, "
            "and your formatting is kept.\n\nType it below.",
            self.prompt_markup("Message to broadcast"),
            {"step": "bc"},
        )

    async def on_broadcast_msg(self, msg):
        chat_id = msg["chat"]["id"]
        users = await self.list_users()
        if not users:
            await self.clear_state(chat_id)
            return await self.ui(
                chat_id, "No users registered yet.",
                {"inline_keyboard": [[{"text": "Back", "callback_data": "adm:home"}]]},
            )
        await self.delete(chat_id, self.pm)
        self.pm = None
        await self.set_state(chat_id, {"step": "bc_confirm", "mid": msg["message_id"]})
        markup = {"inline_keyboard": [
            [{"text": f"Send to {len(users)} users", "callback_data": "bc:go"}],
            [{"text": "Cancel", "callback_data": "cancel"}],
        ]}
        await self.send(
            chat_id,
            f"<b>Broadcast</b>\n\nSend the message above to <b>{len(users)}</b> users?",
            markup,
            reply_to=msg["message_id"],
        )

    async def _copy_one(self, uid, from_chat, mid):
        for _ in range(2):
            body = await self.tg("copyMessage", {
                "chat_id": int(uid), "from_chat_id": from_chat, "message_id": mid,
            })
            d = as_json(body)
            if d is None:
                return "fail"
            if d.get("ok"):
                return "ok"
            code = d.get("error_code")
            if code == 429:
                wait = (d.get("parameters") or {}).get("retry_after", 1)
                await asyncio.sleep(min(int(wait), 5))
                continue
            desc = str(d.get("description", "")).lower()
            if code == 403 or "chat not found" in desc or "user is deactivated" in desc:
                _SEEN.discard(str(uid))
                try:
                    await self.kv.delete(f"user:{uid}")
                except Exception:
                    pass
                return "blocked"
            return "fail"
        return "fail"

    async def run_broadcast(self, admin_chat, mid):
        ids = await self.list_users()
        counts = {"ok": 0, "blocked": 0, "fail": 0}
        for i in range(0, len(ids), 20):
            results = await asyncio.gather(*[self._copy_one(u, admin_chat, mid) for u in ids[i:i + 20]])
            for r in results:
                counts[r] += 1
            await asyncio.sleep(0.7)
        await self.ui(
            admin_chat,
            "<b>Broadcast finished</b>\n\n"
            + card([
                ("Delivered", f"<b>{counts['ok']}</b>"),
                ("Blocked the bot", counts["blocked"]),
                ("Failed", counts["fail"]),
            ]),
            {"inline_keyboard": [[{"text": "Back to panel", "callback_data": "adm:home"}]]},
        )

    # ---------- Bans (admin) ----------
    async def bans(self, fresh=False):
        """{user id: {"n": name, "t": time}}. One KV key, kept in memory for CACHE_TTL seconds."""
        if self.kv is None:
            return {}
        hit = _CACHE.get("bans")
        now = time.time()
        if hit and hit[0] > now and not fresh:
            return hit[1]
        try:
            raw = await self.kv.get("bans")
            data = json.loads(raw) if isinstance(raw, str) else None
        except Exception:
            print("bans read error", traceback.format_exc())
            return hit[1] if hit else {}
        if not isinstance(data, dict):
            data = await self._import_old_bans()
        _CACHE["bans"] = (now + CACHE_TTL, data)
        return data

    async def _import_old_bans(self):
        out = {}
        for i in await self._list_ids("ban:"):
            old = await self.kv_get(f"ban:{i}", {})
            old = old if isinstance(old, dict) else {}
            out[i] = {"n": old.get("n") or "", "t": int(old.get("t") or 0)}
        await self.kv_set("bans", out)
        return out

    async def _save_bans(self, bans):
        if not await self.kv_set("bans", bans):
            return False
        _CACHE["bans"] = (time.time() + CACHE_TTL, bans)
        return True

    async def is_banned(self, uid):
        if self.kv is None or self.is_admin(uid):
            return False
        return str(uid) in await self.bans()

    async def ban_user(self, uid):
        """Returns 'ok', 'already', 'admin' or 'nostorage'."""
        uid = str(uid)
        if self.is_admin(uid):
            return "admin"
        if self.kv is None:
            return "nostorage"
        bans = await self.bans(fresh=True)
        if uid in bans:
            return "already"
        name = ""
        try:
            d = as_json(await self.tg("getChat", {"chat_id": int(uid)}))
            name = user_label((d or {}).get("result") or {})
        except Exception:
            print("ban name error", traceback.format_exc())
        if not await self._save_bans({**bans, uid: {"n": name[:80], "t": int(time.time())}}):
            return "nostorage"
        return "ok"

    async def unban_user(self, uid):
        if self.kv is None:
            return
        bans = await self.bans(fresh=True)
        if str(uid) in bans:
            await self._save_bans({k: v for k, v in bans.items() if k != str(uid)})

    async def list_banned(self):
        bans = await self.bans(fresh=True)
        items = sorted(bans.items(), key=lambda it: -int((it[1] or {}).get("t") or 0) if isinstance(it[1], dict) else 0)
        return len(items), [(i, (v.get("n") or "") if isinstance(v, dict) else "") for i, v in items[:BAN_SHOW]]

    async def bans_view(self, note=""):
        total, shown = await self.list_banned()
        if shown:
            body = card([(f"<code>{i}</code>", esc(n) if n else "–") for i, n in shown])
            if total > len(shown):
                body += f"\n<i>Showing {len(shown)} of {total}.</i>"
        else:
            body = "No banned users."
        rows = [[{"text": f"Unban · {n or i}"[:40], "callback_data": f"adm:unban:{i}"}] for i, n in shown]
        rows.append([{"text": "Ban a user", "callback_data": "adm:banask"}])
        rows.append([{"text": "Back", "callback_data": "adm:home"}])
        return f"<b>Banned users</b>\n\n{note}{body}", {"inline_keyboard": rows}

    async def ask_ban(self, chat_id, error=False):
        if self.kv is None:
            return await self.ui(
                chat_id,
                "Banning needs storage. Connect a KV namespace named <code>SETTINGS</code> first.",
                {"inline_keyboard": [[{"text": "Back", "callback_data": "adm:home"}]]},
            )
        note = err("That isn't a valid user ID. Send numbers only.") if error else ""
        text = (
            f"<b>Ban a user</b>\n\n{note}"
            "Send the user's Telegram ID. You can find it on any request card.\n\n"
            f"{self.how_to()}"
        )
        await self.step(chat_id, text, self.prompt_markup("User ID"), {"step": "ban"})

    async def on_ban_msg(self, chat_id, text):
        t = re.sub(r"\s+", "", text or "")
        if not re.fullmatch(r"\d{5,15}", t):
            return await self.ask_ban(chat_id, error=True)
        res = await self.ban_user(t)
        await self.clear_state(chat_id)
        notes = {
            "ok": f"<b>Banned</b> · <code>{t}</code>\n\n",
            "already": err("That user is already banned."),
            "admin": err("Admins can't be banned."),
        }
        note = notes.get(res) or err("Couldn't save. Connect a KV namespace named <code>SETTINGS</code> first.")
        text_out, markup = await self.bans_view(note)
        await self.ui(chat_id, text_out, markup)

    # ---------- Alt agent (owner only): add agents, switch Alt mode ----------
    async def alt_view(self, note=""):
        s = await self.settings()
        on = bool(s.get("alt_on"))
        alts = [str(a) for a in (s.get("alts") or [])]
        cur = str(s.get("alt_cur") or "")
        cur = cur if cur in alts else (alts[0] if alts else "")
        rows = [("Alt mode", "<b>On</b>" if on else "<b>Off</b>")]
        for n, a in enumerate(alts, 1):
            tag = " · <b>in use</b>" if a == cur else ""
            rows.append((str(n), f"{esc(await self.agent_name(a))} · <code>{a}</code>{tag}"))
        if not alts:
            rows.append(("Agents", "none yet"))
        how = ("New deposit / withdraw requests and online checks go to the <b>alt agent in use</b>, "
               "and customers see that agent's payment details and limits."
               if on else
               "Alt mode is off: requests go to the main admins. Turn it on to send them to the alt agent in use.")
        text = f"<b>Alt agent</b>\n\n{note}{card(rows)}\n\n{how}"
        btns = [[
            {"text": "Add agent", "callback_data": "adm:altadd"},
            {"text": f"Alt mode: {'On' if on else 'Off'}", "callback_data": "adm:alttog"},
        ]]
        for a in alts:
            row = [{"text": f"⚙ {await self.agent_name(a)}"[:40], "callback_data": f"adm:alta:{a}"}]
            if a != cur:
                row.append({"text": "Use", "callback_data": f"adm:altuse:{a}"})
            row.append({"text": "Remove", "callback_data": f"adm:altrm:{a}"})
            btns.append(row)
        btns.append([{"text": "Back", "callback_data": "adm:home"}])
        return text, {"inline_keyboard": btns}

    # ----- one alt agent's own settings (the owner edits any, an alt agent edits their own) -----
    def _acb(self, mine, aid, *parts):
        """Callback data for the alt agent screens: 'ag:' for the agent themself, 'adm:alt..' for the owner."""
        if mine:
            return "ag:" + ":".join(parts)
        op = {"home": "alta", "set": "alts", "t": "altt", "pm": "altp"}[parts[0]]
        return ":".join(["adm", op, str(aid), *parts[1:]]) if parts[0] != "home" else f"adm:alta:{aid}"

    async def alt_prof_view(self, aid, mine, note=""):
        s = await self.settings()
        aid = str(aid)
        prof = (s.get("alt_prof") or {}).get(aid) or {}
        in_use = bool(s.get("alt_on")) and str(s.get("alt_cur") or "") == aid

        def money(k):
            return f"{fmt(prof[k])} ETB" if k in prof else f"{fmt(s[k])} ETB <i>(main)</i>"

        if prof.get("support") is not None and "support" in prof:
            sup = f"@{esc(prof['support'])}" if prof["support"] else "none"
        else:
            sup = f"@{esc(s['support'])} <i>(main)</i>" if s["support"] else "<i>(main)</i> none"
        pms = clean_methods(prof.get("pay_methods"))
        if pms:
            pay = esc(", ".join(f"{m['n']} {m['a']}" for m in pms)[:80])
        elif prof.get("pay_info"):
            pay = esc(plain(prof["pay_info"])[:80])
        else:
            pay = "⚠️ <b>not set</b>"
        rows = [
            ("Agent", f"{esc(await self.agent_name(aid))} · <code>{aid}</code>"),
            ("Status", "<b>In use</b>" if in_use else "Not in use"),
            ("Min deposit", money("min_dep")),
            ("Max deposit", money("max_dep")),
            ("Payment methods", pay),
            ("Support", sup),
            ("Deposits", "<b>On</b>" if prof.get("dep_on", True) else "<b>Off</b>"),
            ("Withdrawals", "<b>On</b>" if prof.get("wit_on", True) else "<b>Off</b>"),
        ]
        text = f"<b>{'My agent settings' if mine else 'Alt agent settings'}</b>\n\n{note}{card(rows)}"
        text += "\n\nThese apply to customers while this agent is in use."
        cb = lambda *a: self._acb(mine, aid, *a)
        markup = {"inline_keyboard": [
            [{"text": "Min deposit", "callback_data": cb("set", "min_dep")},
             {"text": "Max deposit", "callback_data": cb("set", "max_dep")}],
            [{"text": "Payment methods", "callback_data": cb("pm")},
             {"text": "Support", "callback_data": cb("set", "support")}],
            [{"text": f"Deposits: {'On' if prof.get('dep_on', True) else 'Off'}", "callback_data": cb("t", "dep")},
             {"text": f"Withdrawals: {'On' if prof.get('wit_on', True) else 'Off'}", "callback_data": cb("t", "wit")}],
            [{"text": "Back" if not mine else "Main menu", "callback_data": "adm:alt" if not mine else "menu"}],
        ]}
        return text, markup

    async def ask_alt_setting(self, chat_id, aid, key, mine, error=False):
        if self.kv is None:
            return await self.ui(chat_id, "Alt agents need storage. Connect a KV namespace named <code>SETTINGS</code> first.",
                                 {"inline_keyboard": [[{"text": "Back", "callback_data": "menu"}]]})
        label, kind = SETTING_INFO[key]
        note = err("That value isn't valid. Try again.") if error else ""
        hint = "a number" if kind == "number" else "your text"
        extra = ""
        if kind == "rich":
            extra = ("\n<i>Formatting is kept. Use Telegram's formatting, or type "
                     "**bold**, _italic_, __underline__, ~~strike~~, `code`, [text](https://link).</i>\n")
        text = f"<b>Alt agent setting</b>\n\n{note}<b>{esc(label)}</b>\nSend {hint}.\n{extra}\n{self.how_to()}"
        await self.step(chat_id, text, self.prompt_markup(label[:60]),
                        {"step": "aset", "key": key, "aid": str(aid), "mine": bool(mine)})

    async def save_alt_setting(self, msg, state):
        chat_id = msg["chat"]["id"]
        key, aid, mine = state.get("key"), str(state.get("aid") or ""), bool(state.get("mine"))
        text = msg.get("text") or ""
        if key not in ALT_KEYS or aid not in self.alts:
            await self.clear_state(chat_id)
            return await self.menu(chat_id, msg["from"]["id"])
        label, kind = SETTING_INFO[key]
        s = await self.settings()
        profs = s.get("alt_prof") or {}
        prof = dict(profs.get(aid) or {})
        if kind == "number":
            value = parse_amount(text)
            if value is None:
                return await self.ask_alt_setting(chat_id, aid, key, mine, True)
            lo = value if key == "min_dep" else prof.get("min_dep", s["min_dep"])
            hi = value if key == "max_dep" else prof.get("max_dep", s["max_dep"])
            if lo > hi:  # min above max would block every deposit
                return await self.ask_alt_setting(chat_id, aid, key, mine, True)
        elif kind == "rich":
            if not text.strip() or len(text) > MAX_TEXT:
                return await self.ask_alt_setting(chat_id, aid, key, mine, True)
            value = to_html(text.strip(), msg.get("entities"))
        else:
            value = text.strip()
            value = "" if value == "-" else re.sub(r"[^A-Za-z0-9_]", "", value.lstrip("@"))
            value = value[:500]
        prof[key] = value
        profs[aid] = prof
        s["alt_prof"] = profs
        saved = await self.save_settings(s)
        await self.clear_state(chat_id)
        note = (f"<b>Saved</b> · {esc(label)}\n\n" if saved else
                err("Couldn't save. Connect a KV namespace named <code>SETTINGS</code> first."))
        out, markup = await self.alt_prof_view(aid, mine, note)
        await self.ui(chat_id, out, markup)

    async def alt_prof_action(self, q, chat_id, aid, parts, mine):
        """parts: ['home'] | ['set', key] | ['t', 'dep'|'wit']"""
        aid = str(aid)
        if aid not in self.alts:
            return await self.answer(q, "This agent no longer exists.", True)
        note = ""
        if parts[0] == "pm":
            return await self.pm_action(q, chat_id, aid, parts[1:], mine)
        if parts[0] == "set" and len(parts) == 2 and parts[1] in ALT_KEYS:
            await self.answer(q)
            return await self.ask_alt_setting(chat_id, aid, parts[1], mine)
        if parts[0] == "t" and len(parts) == 2 and parts[1] in ("dep", "wit"):
            s = await self.settings()
            profs = s.get("alt_prof") or {}
            prof = dict(profs.get(aid) or {})
            k = "dep_on" if parts[1] == "dep" else "wit_on"
            prof[k] = not prof.get(k, True)
            profs[aid] = prof
            s["alt_prof"] = profs
            if not await self.save_settings(s):
                return await self.answer(q, "Storage not connected: can't save.", True)
        await self.answer(q)
        out, markup = await self.alt_prof_view(aid, mine, note)
        return await self.ui(chat_id, out, markup)

    # ---------- Payment methods (name + account, shown to customers with a Copy button) ----------
    def pm_cb(self, aid, mine, *sub):
        """Callback data for the payment-methods screens: main admin, an agent themself, or the owner editing an agent."""
        if not aid:
            return ":".join(["adm", "pm", *sub])
        if mine:
            return ":".join(["ag", "pm", *sub])
        return ":".join(["adm", "altp", str(aid), *sub])

    @staticmethod
    def pm_list(s, aid):
        src = ((s.get("alt_prof") or {}).get(str(aid)) or {}) if aid else s
        return clean_methods(src.get("pay_methods"))

    @staticmethod
    def pm_put(s, aid, methods):
        if aid:
            profs = s.get("alt_prof") or {}
            prof = dict(profs.get(str(aid)) or {})
            prof["pay_methods"] = methods
            profs[str(aid)] = prof
            s["alt_prof"] = profs
        else:
            s["pay_methods"] = methods

    async def pm_view(self, aid, mine, note=""):
        s = await self.settings()
        methods = self.pm_list(s, aid)
        if methods:
            lines = "\n".join(f"{esc(m['n'])} : <code>{esc(m['a'])}</code>" for m in methods)
            body = f"<blockquote>{lines}</blockquote>"
        else:
            body = "<i>No payment methods yet.</i>"
        text = (
            f"<b>Payment methods</b>\n\n{note}{body}\n\n"
            "Customers see these on the deposit payment step, each with a <b>Copy</b> button "
            "that copies the account number."
        )
        rows = []
        if len(methods) < MAX_PAY:
            rows.append([{"text": "Add method", "callback_data": self.pm_cb(aid, mine, "add")}])
        for i, m in enumerate(methods):
            rows.append([{"text": f"Remove {m['n']}"[:40], "callback_data": self.pm_cb(aid, mine, "rm", str(i))}])
        back = "adm:home" if not aid else ("ag:home" if mine else f"adm:alta:{aid}")
        rows.append([{"text": "Back", "callback_data": back}])
        return text, {"inline_keyboard": rows}

    async def pm_action(self, q, chat_id, aid, sub, mine):
        """sub: [] | ['add'] | ['rm', index]"""
        aid = str(aid) if aid else ""
        note = ""
        if sub[:1] == ["add"]:
            if self.kv is None:
                return await self.answer(q, "Storage not connected: can't save.", True)
            s = await self.settings()
            if len(self.pm_list(s, aid)) >= MAX_PAY:
                note = err(f"You can list up to {MAX_PAY} methods. Remove one first.")
            else:
                await self.answer(q)
                return await self.ask_pm_name(chat_id, aid, mine)
        elif sub[:1] == ["rm"] and len(sub) == 2 and sub[1].isdigit():
            s = await self.settings()
            methods = self.pm_list(s, aid)
            i = int(sub[1])
            if i < len(methods):
                gone = methods.pop(i)
                self.pm_put(s, aid, methods)
                if not await self.save_settings(s):
                    return await self.answer(q, "Storage not connected: can't save.", True)
                note = f"<b>Removed</b> · {esc(gone['n'])}\n\n"
        await self.answer(q)
        out, markup = await self.pm_view(aid, mine, note)
        return await self.ui(chat_id, out, markup)

    async def ask_pm_name(self, chat_id, aid, mine, error=None):
        note = err(error) if error else ""
        text = (
            f"<b>Add payment method</b> · Step 1 of 2\n\n{note}"
            f"Send the <b>payment method name</b>, for example <code>CBE</code> or <code>Telebirr</code> "
            f"(up to {PAY_NAME_MAX} characters).\n\n{self.how_to()}"
        )
        await self.step(chat_id, text, self.prompt_markup("Payment method name"),
                        {"step": "pmn", "aid": aid, "mine": bool(mine)})

    async def ask_pm_acc(self, chat_id, aid, mine, name, error=None):
        note = err(error) if error else ""
        text = (
            f"<b>Add payment method</b> · Step 2 of 2\n\n{note}"
            f"{card([('Method', f'<b>{esc(name)}</b>')])}\n\n"
            f"Send the <b>account number</b> (or phone number) for <b>{esc(name)}</b>.\n\n{self.how_to()}"
        )
        await self.step(chat_id, text, self.prompt_markup("Account number"),
                        {"step": "pma", "aid": aid, "mine": bool(mine), "name": name})

    async def on_pm_msg(self, msg, state):
        chat_id = msg["chat"]["id"]
        aid, mine = str(state.get("aid") or ""), bool(state.get("mine"))
        text = msg.get("text") or ""
        if state.get("step") == "pmn":
            name = parse_pay_name(text)
            if not name:
                return await self.ask_pm_name(chat_id, aid, mine, f"Send a name of 1 to {PAY_NAME_MAX} characters.")
            return await self.ask_pm_acc(chat_id, aid, mine, name)
        name = state.get("name") or ""
        acc = parse_pay_acc(text)
        if not name:
            return await self.ask_pm_name(chat_id, aid, mine)
        if not acc:
            return await self.ask_pm_acc(chat_id, aid, mine, name,
                                         "Send a valid account number (3 to 40 letters, digits, + - . _).")
        s = await self.settings()
        methods = [m for m in self.pm_list(s, aid) if m["n"].lower() != name.lower()]  # same name = replace
        if len(methods) >= MAX_PAY:
            await self.clear_state(chat_id)
            out, markup = await self.pm_view(aid, mine, err(f"You can list up to {MAX_PAY} methods. Remove one first."))
            return await self.ui(chat_id, out, markup)
        methods.append({"n": name, "a": acc})
        self.pm_put(s, aid, methods)
        saved = await self.save_settings(s)
        await self.clear_state(chat_id)
        note = (f"<b>Saved</b> · {esc(name)}\n\n" if saved else
                err("Couldn't save. Connect a KV namespace named <code>SETTINGS</code> first."))
        out, markup = await self.pm_view(aid, mine, note)
        await self.ui(chat_id, out, markup)

    async def ask_alt(self, chat_id, error=None):
        if self.kv is None:
            return await self.ui(chat_id, "Alt agents need storage. Connect a KV namespace named <code>SETTINGS</code> first.",
                                 {"inline_keyboard": [[{"text": "Back", "callback_data": "adm:home"}]]})
        note = err(error) if error else ""
        text = (
            f"<b>Add alt agent</b>\n\n{note}"
            "Send the agent's Telegram ID (numbers only).\n\n"
            "The agent must open this bot and tap <b>Start</b> first, or the bot can't message them.\n\n"
            f"{self.how_to()}"
        )
        await self.step(chat_id, text, self.prompt_markup("Agent ID"), {"step": "alt"})

    async def on_alt_msg(self, chat_id, text):
        t = re.sub(r"\s+", "", text or "")
        if not re.fullmatch(r"\d{5,15}", t):
            return await self.ask_alt(chat_id, "That isn't a valid ID. Send numbers only.")
        s = await self.settings()
        alts = [str(a) for a in (s.get("alts") or [])]
        if t in self.admins:
            return await self.ask_alt(chat_id, "That person is already an admin.")
        if t in alts:
            return await self.ask_alt(chat_id, "That agent is already added.")
        if len(alts) >= MAX_ALTS:
            return await self.ask_alt(chat_id, f"You can have up to {MAX_ALTS} alt agents. Remove one first.")
        d = as_json(await self.send(
            t,
            "<b>You were added as an alt agent</b>\n\n"
            "When Alt mode is on and you are in use, deposit and withdraw requests will arrive here. "
            "Tap <b>Approve</b> or <b>Reject</b> on each card.\n\n"
            "Open the bot menu and tap <b>My agent settings</b> to set your payment info, "
            "deposit limits and support username.",
        ))
        if not (d and d.get("ok")):
            return await self.ask_alt(chat_id, "Couldn't reach that person. They must open the bot and tap Start first.")
        s["alts"] = alts + [t]
        if not s.get("alt_cur"):
            s["alt_cur"] = t
        profs = s.get("alt_prof") or {}
        profs.setdefault(t, {})
        s["alt_prof"] = profs
        await self.clear_state(chat_id)
        if not await self.save_settings(s):
            text_out, markup = await self.alt_view(err("Couldn't save. Connect a KV namespace named <code>SETTINGS</code> first."))
        else:
            self.alts = s["alts"]
            text_out, markup = await self.alt_view(f"<b>Added</b> · <code>{t}</code>\n\n")
        await self.ui(chat_id, text_out, markup)

    # ---------- Admin notification ----------
    async def send_to_admin(self, user, kind, amount, proof=None, account=None, xid=None,
                            code=None, method=None, tk=None):
        """Notify every admin. Returns (request id, whether at least one admin received the card)."""
        rid = new_rid()
        title = "New deposit request" if kind == "d" else "New withdraw request"
        rows = [
            ("User", esc(user_label(user))),
            ("User ID", f"<code>{user['id']}</code>"),
        ]
        if xid:
            rows.append(("1xBet ID", f"<code>{esc(xid)}</code>"))
        if code:
            rows.append(("Withdraw code", f"<code>{esc(code)}</code>"))
        if amount is not None:
            rows.append(("Amount", f"<b>{fmt(amount)} ETB</b>"))
        if method:
            rows.append(("Method", esc(method)))
        if account:
            rows.append(("Account", f"<code>{esc(account)}</code>"))
        ref = amount if kind == "d" else code
        card_text = f"<b>{title}</b>\n\n{card(rows)}"
        msgs = []
        for aid in self.recipients():
            markup = self.req_markup(rid, kind, user["id"], ref, aid)
            if kind == "d" and proof:
                fwd = {
                    "chat_id": aid,
                    "from_chat_id": proof["chat"]["id"],
                    "message_id": proof["message_id"],
                }
                # copyMessage sends the receipt as a fresh message: no "Forwarded from" header, so the sender is hidden
                await self.tg("copyMessage", fwd)
            d = as_json(await self.send(aid, card_text, markup))
            mid = ((d or {}).get("result") or {}).get("message_id")
            if mid:
                msgs.append([aid, mid])
        await self.kv_set(
            f"req:{rid}",
            {"k": kind, "u": user["id"], "a": ref, "m": msgs, "tk": tk, "s": "p"},
            REQ_TTL,
        )
        await self.open_add(rid, {"k": kind, "u": user["id"], "a": ref,
                                  "t": int(time.time()), "n": user_label(user)[:40]})
        return rid, bool(msgs)

    # ---------- Request card buttons ----------
    def req_markup(self, rid, kind, user_id, ref, viewer, note=None):
        rows = [[
            {"text": "Approve", "callback_data": f"ok:{kind}:{user_id}:{ref}:{rid}"},
            {"text": "Reject", "callback_data": f"no:{kind}:{user_id}:{ref}:{rid}"},
        ]]
        if note:
            rows.insert(0, [{"text": note[:60], "callback_data": "noop"}])
        if self.is_admin(viewer) and not self.is_admin(user_id):
            rows.append([{"text": "Ban user", "callback_data": f"bn:{user_id}"}])
        return {"inline_keyboard": rows}

    async def set_markup(self, chat, mid, markup):
        await self.tg("editMessageReplyMarkup", {"chat_id": chat, "message_id": mid, "reply_markup": markup})

    # ---------- "Is agent online?" (customer asks, the agent confirms) ----------
    async def online_needed(self, uid):
        """EVERY time a customer taps Deposit / Withdraw (Alt mode on or off) the bot confirms an agent is online.
        Skipped only for admins / agents using the bot themselves."""
        return not (self.kv is None or not self.recipients() or self.is_agent(uid))

    async def go_flow(self, uid, go, pre=""):
        """Move the customer on to the first deposit / withdraw screen."""
        is_dep = go == "deposit"
        s = await self.eff_settings()
        if not s["dep_on" if is_dep else "wit_on"]:
            return await self.ui(uid, "<b>Temporarily unavailable</b>\n\nPlease try again later.",
                                 await self.user_markup(s, uid))
        if await self.has_open_request(uid):
            return await self.ui(uid, OPEN_MSG, await self.user_markup(s, uid))
        if is_dep:
            return await self.ask_amount(uid, s, pre=pre)
        return await self.ask_wit_code(uid, pre=pre)

    async def online_resume(self, rec, outcome, pm=None):
        """An automatic online check (started by Deposit / Withdraw) finished: carry the customer on.
        outcome: y = agent online, n = agent unavailable, x = nobody answered."""
        go, uid = rec.get("go"), rec.get("u")
        if not go:
            return False
        st = await self.get_state(uid) or {}
        if st.get("step") != "pingwait" or st.get("pid") != rec.get("pid"):
            return True  # the customer left this screen meanwhile
        if outcome == "y":
            # A new message (not an edit) so the customer's phone notifies them, then the first step below it.
            await self.delete(uid, pm)
            self.pm = None
            await self.send(uid, "<b>Agent is online</b> ✅\n\nThe agent confirmed they are online. "
                                 "You can continue with your request now.")
            await self.go_flow(uid, go)
            return True
        self.pm = pm
        what = "deposit" if go == "deposit" else "withdrawal"
        if outcome == "n":
            text = (f"<b>Agent not available</b>\n\nThe agent can't take requests right now. "
                    f"You can still continue your {what}; it will wait for the reply.")
        else:
            text = (f"<b>No agent confirmed yet</b>\n\nNobody answered the online check. "
                    f"You can still continue your {what}; it will wait for an agent's reply.")
        await self.ui(uid, text, {"inline_keyboard": [
            [{"text": f"Continue {what}", "callback_data": f"ao:go:{go}"}],
            [{"text": "Main menu", "callback_data": "menu"}],
        ]})
        return True

    async def online_ask(self, q, go=None):
        """The customer taps Is agent online? (go=None), or Deposit / Withdraw in Alt mode (go='deposit'|'withdraw')."""
        uid = q["from"]["id"]
        chat_id = q["message"]["chat"]["id"]
        if not go:
            if self.kv is None or not self.recipients():
                return await self.answer(q, "Online check is not available right now.", True)
            if await self.kv_exists(f"pgcd:{uid}"):
                return await self.answer(q, "Please wait a minute before checking again.", True)
            await self.answer(q)
        else:
            st = await self.get_state(chat_id) or {}
            if st.get("step") == "pingwait" and st.get("pid"):  # a check is already running for this customer
                old = await self.kv_get(f"ping:{st['pid']}", None)
                if isinstance(old, dict) and old.get("s") == "p":
                    return await self.online_status(chat_id, st["pid"], uid)
        pid = new_rid()
        now = int(time.time())
        rows = [("User", esc(user_label(q["from"]))), ("User ID", f"<code>{uid}</code>")]
        if go:
            rows.append(("Wants to", "Deposit" if go == "deposit" else "Withdraw"))
            ask_line = "This customer wants to " + ("deposit" if go == "deposit" else "withdraw") + ". Tap to confirm you are online."
        else:
            ask_line = "This customer asks if you are online. Tap to let them know."
        card_text = "<b>Online check</b>\n\n" + card(rows) + "\n\n" + ask_line
        # Alt mode with more than one alt agent (or an automatic check): ask ONE agent at a time, the one in use first.
        seq = bool(go) or (self.alt_on and len(self.alts) > 1)
        if self.alt_on and self.alt_cur:
            order = [self.alt_cur] + [a for a in self.alts if a != self.alt_cur]
        else:
            order = list(self.recipients())  # Alt mode off: the main admins, one after another
        rec = {"pid": pid, "u": uid, "s": "p", "t": now, "m": [], "tx": card_text,
               "q": order, "i": 0, "ts": now, "seq": seq}
        if go:
            rec["go"] = go
            rec["cm"] = self.pm  # the customer's screen, edited in place when the check ends
        if seq:
            ok = await self.ping_deliver(rec, 0)
        else:
            for aid in order:
                d = as_json(await self.send(aid, card_text, self.ping_markup(pid)))
                mid = ((d or {}).get("result") or {}).get("message_id")
                if mid:
                    rec["m"].append([aid, mid])
            ok = bool(rec["m"])
        if not ok:
            if go:  # nobody could be reached: let the customer go on
                st = {"step": "pingwait", "pid": pid, "go": go}
                await self.set_state(chat_id, st)
                return await self.online_resume(rec, "x", self.pm)
            return await self.ui(chat_id, "<b>Online check</b>\n\n" + err("Couldn't reach the agent. Please try again later."),
                                 {"inline_keyboard": [[{"text": "Main menu", "callback_data": "menu"}]]})
        await self.kv_set(f"ping:{pid}", rec, PING_TTL)
        if seq:
            await self.ping_idx_add(pid, now)
        await self.kv_set(f"pgcd:{uid}", 1, PING_COOLDOWN)
        if go:
            await self.set_state(chat_id, {"step": "pingwait", "pid": pid, "go": go})
        await self.online_status(chat_id, pid, uid)

    def ping_markup(self, pid):
        return {"inline_keyboard": [[
            {"text": "I'm online", "callback_data": f"ap:y:{pid}"},
            {"text": "Not available", "callback_data": f"ap:n:{pid}"},
        ]]}

    def ping_due(self, rec):
        """Alt mode: true when the check should go to the next agent (1 minute passed) or a card expired (3 minutes)."""
        if not (rec.get("seq") and rec.get("s") == "p"):
            return False
        now = int(time.time())
        if int(rec.get("i", 0)) + 1 < len(rec.get("q") or []) and now - int(rec.get("ts", 0)) >= PING_STEP:
            return True
        cl = [str(a) for a in rec.get("cl") or []]
        return any(str(a) not in cl and now - int(t) >= PING_EXPIRE for a, t in (rec.get("st") or {}).items())

    async def ping_deliver(self, rec, start):
        """Send the check to the first reachable agent at or after position `start` of the queue.
        True when one agent got it. Agents removed from the alt list in the meantime are skipped."""
        q = rec["q"]
        i = int(start)
        while i < len(q):
            if str(q[i]) in self.alts or str(q[i]) in self.admins:
                d = as_json(await self.send(q[i], rec["tx"], self.ping_markup(rec["pid"])))
                mid = ((d or {}).get("result") or {}).get("message_id")
                if mid:
                    rec["i"] = i
                    rec["ts"] = int(time.time())
                    rec["m"].append([q[i], mid])
                    rec.setdefault("st", {})[str(q[i])] = rec["ts"]  # when this agent got it (their 3 minutes start here)
                    return True
            i += 1
        rec["i"] = len(q)
        return False

    async def ping_idx_add(self, pid, ts):
        idx = await self.kv_get("pingidx", {})
        cut = int(time.time()) - PING_TTL
        idx = {k: v for k, v in idx.items() if int(v) > cut}
        idx[pid] = ts
        await self.kv_set("pingidx", idx)

    async def ping_idx_drop(self, pid):
        idx = await self.kv_get("pingidx", {})
        if pid in idx:
            del idx[pid]
            await self.kv_set("pingidx", idx)

    async def ping_advance(self, pid, rec, notify=True, label="Not available", declined=None):
        """Alt mode escalation, run by the cron, by the customer's Refresh, or when an agent declines:
        - cards older than PING_EXPIRE expire (the agent can no longer confirm);
        - after PING_STEP (or at once if the agent declined) the check is ALSO sent to the next agent,
          the earlier agents' cards stay valid;
        - when everybody was asked and every card is closed, the check ends (the customer is told)."""
        if pid in _PING_BUSY:
            return rec
        _PING_BUSY.add(pid)
        try:
            fresh = await self.kv_get(f"ping:{pid}", None)  # another run may have changed it already
            if not isinstance(fresh, dict) or fresh.get("s") != "p":
                return fresh if isinstance(fresh, dict) else rec
            rec = fresh
            now = int(time.time())
            cl = [str(a) for a in rec.get("cl") or []]
            rec["cl"] = cl

            async def close_card(aid, text):
                for c, m in rec["m"]:
                    if str(c) == str(aid):
                        await self.set_markup(c, m, {"inline_keyboard": [[{"text": text[:60], "callback_data": "noop"}]]})

            if declined is not None and str(declined) not in cl:
                cl.append(str(declined))
                await close_card(declined, label)
            for a, t in list((rec.get("st") or {}).items()):
                if a not in cl and now - int(t) >= PING_EXPIRE:
                    cl.append(a)
                    await close_card(a, "Expired · not confirmed in time")
            more = int(rec.get("i", 0)) + 1 < len(rec.get("q") or [])
            if more and (declined is not None or now - int(rec.get("ts", 0)) >= PING_STEP):
                await self.ping_deliver(rec, int(rec["i"]) + 1)
            asked_all = int(rec.get("i", 0)) + 1 >= len(rec.get("q") or [])
            if asked_all and all(a in cl for a in (rec.get("st") or {})):
                rec["s"] = "x"  # everybody was asked and nobody confirmed in time
                await self.kv_set(f"ping:{pid}", rec, PING_TTL)
                await self.ping_idx_drop(pid)
                if rec.get("go"):  # automatic check from Deposit / Withdraw: offer to continue
                    await self.online_resume(rec, "x", rec.get("cm"))
                elif notify:
                    await self.send(rec["u"], self.ping_none_text(), await self.user_markup(await self.eff_settings(), rec["u"]))
                return rec
            await self.kv_set(f"ping:{pid}", rec, PING_TTL)
            await self.ping_idx_add(pid, rec.get("ts", now))
            return rec
        finally:
            _PING_BUSY.discard(pid)

    def ping_none_text(self):
        return ("<b>No agent confirmed yet</b>\n\nNobody answered the online check. You can still send your "
                "request; it will wait for an agent's reply.")

    async def ping_tick(self):
        """Run every minute by the cron trigger: move overdue online checks to the next alt agent."""
        idx = await self.kv_get("pingidx", {})
        for pid in list(idx):
            rec = await self.kv_get(f"ping:{pid}", None)
            if not isinstance(rec, dict) or rec.get("s") != "p":
                await self.ping_idx_drop(pid)
            elif self.ping_due(rec):
                await self.ping_advance(pid, rec)

    async def online_status(self, chat_id, pid, uid):
        rec = await self.kv_get(f"ping:{pid}", None)
        back = [{"text": "Main menu", "callback_data": "menu"}]
        if not isinstance(rec, dict) or str(rec.get("u")) != str(uid):
            return await self.ui(chat_id, "<b>Online check</b>\n\nThis check has expired. Tap <b>Is agent online?</b> to ask again.",
                                 {"inline_keyboard": [back]})
        if self.ping_due(rec):  # the cron may not have run yet: move on when the customer looks
            rec = await self.ping_advance(pid, rec, notify=False)
        s = rec.get("s")
        if rec.get("go") and s in ("y", "n", "x"):  # automatic check finished: carry on
            return await self.online_resume(rec, s, self.pm)
        if s == "y":
            return await self.ui(chat_id, "<b>Agent is online</b> ✅\n\nYou can send your request now.",
                                 await self.user_markup(await self.eff_settings(), uid))
        if s == "n":
            return await self.ui(chat_id, "<b>Agent not available</b>\n\nThe agent can't take requests right now. "
                                 "You can still send one; it will wait for the reply.",
                                 await self.user_markup(await self.eff_settings(), uid))
        if s == "x":
            return await self.ui(chat_id, self.ping_none_text(), await self.user_markup(await self.eff_settings(), uid))
        if rec.get("go"):
            what = "deposit" if rec["go"] == "deposit" else "withdrawal"
            text = (f"<b>Checking the agent…</b>\n\nConfirming an agent is online. Your {what} continues "
                    f"automatically as soon as one confirms.\n<i>Asked {len(rec.get('st') or {})} of {len(rec.get('q') or [])} agent(s).</i>")
        elif rec.get("seq"):
            text = (f"<b>Checking…</b>\n\nAsking agent {int(rec.get('i', 0)) + 1} of {len(rec.get('q') or [])}. "
                    "If there's no answer within 1 minute, the next agent is asked too. The answer will appear here.")
        elif int(time.time()) - int(rec.get("t", 0)) >= PING_WAIT:
            text = ("<b>No reply yet</b>\n\nThe agent may be offline. You can still send your request; "
                    "it will wait for the agent's reply.")
        else:
            text = "<b>Checking…</b>\n\nYour check was sent. The agent's answer will appear here."
        rows = [[{"text": "Refresh", "callback_data": f"ao:st:{pid}"}], back]
        await self.ui(chat_id, text, {"inline_keyboard": rows})

    async def online_answer(self, q, yes, pid):
        """An agent answered a customer's online check."""
        rec = await self.kv_get(f"ping:{pid}", None)
        if not isinstance(rec, dict):
            return await self.answer(q, "This check has expired.", True)
        uid = q["from"]["id"]
        who = (q["from"].get("first_name") or "agent")[:20]
        chat, mid = q["message"]["chat"]["id"], q["message"]["message_id"]
        if rec.get("s") != "p":
            if rec.get("s") == "y" and str(rec.get("by")) != str(uid):
                await self.answer(q, "Another agent already confirmed this customer.", True)
                return await self.set_markup(chat, mid, {"inline_keyboard": [[{"text": "Taken by another agent", "callback_data": "noop"}]]})
            if rec.get("s") == "x":
                await self.answer(q, "This check expired.", True)
                return await self.set_markup(chat, mid, {"inline_keyboard": [[{"text": "Expired", "callback_data": "noop"}]]})
            await self.answer(q, "Already answered.", True)
            done = {"y": "online", "n": "unavailable"}.get(rec.get("s"), "closed")
            return await self.set_markup(chat, mid, {"inline_keyboard": [[{"text": f"Already answered ({done})", "callback_data": "noop"}]]})
        seq = bool(rec.get("seq"))
        if seq:
            sent = (rec.get("st") or {}).get(str(uid))
            closed = [str(a) for a in rec.get("cl") or []]
            if sent is None:  # this check was never sent to this agent
                return await self.answer(q, "This check isn't for you.", True)
            if str(uid) in closed or int(time.time()) - int(sent) >= PING_EXPIRE:  # their 3 minutes are over
                await self.answer(q, "This check expired.", True)
                return await self.set_markup(chat, mid, {"inline_keyboard": [[{"text": "Expired · not confirmed in time", "callback_data": "noop"}]]})
            if not yes:
                await self.answer(q, "Okay, the next agent will be asked.")
                await self.ping_advance(pid, rec, notify=True, label=f"Not available · by {who}", declined=uid)
                return
        rec["s"] = "y" if yes else "n"
        rec["by"] = str(uid)
        await self.kv_set(f"ping:{pid}", rec, PING_TTL)
        await self.answer(q, "The customer was told you are online." if yes else "The customer was told you are not available.")
        label = f"✅ Online · confirmed by {who}" if yes else f"Not available · by {who}"
        closed = [str(a) for a in rec.get("cl") or []]
        for c, m in rec.get("m") or []:
            if yes and str(c) != str(uid):
                await self.delete(c, m)  # someone confirmed: remove the card from every other agent
                continue
            if seq and str(c) in closed:
                continue  # already shows Expired / Not available
            lab = label if (not seq or not yes or str(c) == str(uid)) else f"Taken · confirmed by {who}"
            await self.set_markup(c, m, {"inline_keyboard": [[{"text": lab[:60], "callback_data": "noop"}]]})
        if seq:
            await self.ping_idx_drop(pid)
            st = await self.settings()
            if st.get("alt_on") and str(uid) in self.alts and str(st.get("alt_cur") or "") != str(uid):
                st["alt_cur"] = str(uid)  # the agent who confirmed takes the customers' requests from now on
                await self.save_settings(st)
            if str(uid) in self.alts:
                self.alt_cur = str(uid)
        if rec.get("go"):
            return await self.online_resume(rec, "y" if yes else "n", rec.get("cm"))
        s = await self.eff_settings()
        if yes:
            text = "<b>Agent is online</b> ✅\n\nYou can send your request now."
        else:
            text = ("<b>Agent not available</b>\n\nThe agent can't take requests right now. "
                    "You can still send one; it will wait for the reply.")
        await self.send(rec["u"], text, await self.user_markup(s, rec["u"]))

    async def notify_decision(self, user_id, kind, ref, approved, reason):
        what = "Deposit" if kind == "d" else "Withdrawal"
        if approved:
            title = f"{what} approved"
            note = ("Thank you.\n\n"
                    "If you haven't received it, tap the <b>Contact support</b> button below.")
        else:
            title = f"{what} rejected"
            note = f"<b>Reason</b>\n<blockquote>{esc(reason)}</blockquote>\n\n" if reason else ""
            note += "Please contact support if you have questions."
        if kind == "d":
            info = card([("Amount", f"<b>{fmt(ref)} ETB</b>")])
        else:
            info = card([("Withdraw code", f"<code>{esc(str(ref))}</code>")])
        s = await self.eff_settings()
        markup = self.menu_markup(s, self.is_admin(user_id))
        if approved:
            markup = {"inline_keyboard": [
                [{"text": "Contact support", "url": self.support_url(s)}],
                [{"text": "Main menu", "callback_data": "menu"}],
            ]}
        d = as_json(await self.send(user_id, f"<b>{title}</b>\n\n{info}\n\n{note}", markup))
        return bool(d and d.get("ok"))

    async def notify_closed(self, uid, kind, ref):
        what = "Deposit" if kind == "d" else "Withdrawal"
        s = await self.eff_settings()
        await self.send(
            uid,
            f"<b>{what} request closed</b>\n\nThe admin closed your request. "
            "You can send a new one or contact support.",
            self.menu_markup(s, self.is_admin(uid)),
        )

    async def close_request(self, rid, by):
        """Close an open request (admin or user). Returns (result, record)."""
        rec = await self.kv_get(f"req:{rid}", None)
        if not isinstance(rec, dict):
            return "expired", None
        if rec.get("s") != "p":
            return "done", rec
        rec["s"] = "c"
        await self.kv_set(f"req:{rid}", rec, REQ_TTL)
        rows = [[{"text": f"Closed by {by}"[:60], "callback_data": "noop"}]]
        if not self.is_admin(rec["u"]):
            rows.append([{"text": "Ban user", "callback_data": f"bn:{rec['u']}"}])
        for c, m in rec.get("m") or []:
            await self.tg("editMessageReplyMarkup", {
                "chat_id": c, "message_id": m, "reply_markup": {"inline_keyboard": rows}})
        if rec.get("tk"):  # receipt / code can be used again
            try:
                await self.kv.delete(rec["tk"])
            except Exception:
                pass
        await self.open_drop(rid)
        await self.hist_update(rec["u"], rid, "c")  # also frees the user's lock
        await self.bump("dep_cl" if rec["k"] == "d" else "wit_cl")
        return "ok", rec

    async def reqs_view(self, note=""):
        idx = await self.open_all()
        items = sorted(idx.items(), key=lambda it: -int(it[1].get("t", 0)))[:OPEN_SHOW]
        rows, btns = [], []
        for n, (rid, v) in enumerate(items, 1):
            day = time.strftime("%d %b %H:%M", time.gmtime(int(v.get("t", 0)) + 3 * 3600))
            what = "Deposit" if v["k"] == "d" else "Withdraw"
            detail = f"{fmt(v['a'])} ETB" if v["k"] == "d" else f"code {esc(str(v['a']))}"
            rows.append((str(n), f"{what} {detail} · {esc(v.get('n', ''))} · {day}"))
            btns.append([{"text": f"Close #{n}", "callback_data": f"adm:close:{rid}"},
                         {"text": f"Chat #{n}", "url": f"tg://user?id={v['u']}"}])
        body = card(rows) if rows else "No open requests."
        if len(idx) > len(items):
            body += f"\n<i>Showing {len(items)} of {len(idx)}.</i>"
        btns.append([{"text": "Back", "callback_data": "adm:home"}])
        return f"<b>Open requests</b>\n\n{note}{body}", {"inline_keyboard": btns}

    async def finish_reject(self, chat_id, st, reason):
        """Admin gave a reason (or skipped): tell the user."""
        back = {"inline_keyboard": [[{"text": "Admin panel", "callback_data": "adm:home"}]]}
        if st.get("step") != "reason":
            return await self.ui(chat_id, "Nothing to send.", back)
        await self.clear_state(chat_id, notify=False)
        ok = await self.notify_decision(st["uid"], st["kind"], st["ref"], False, reason)
        if ok:
            await self.ui(chat_id, "<b>Rejected</b>\n\n✅ The user received the message.", back)
        else:
            back["inline_keyboard"].insert(0, [{"text": "Open user chat", "url": f"tg://user?id={st['uid']}"}])
            await self.ui(
                chat_id,
                "<b>Rejected</b>\n\n⚠️ <b>The user did not receive the message</b> "
                "(they may have blocked the bot). Contact them yourself.",
                back,
            )

    # ---------- Spam limit + one open request at a time ----------
    async def rate_ok(self, uid):
        if self.kv is None or self.is_admin(uid):
            return True
        n, t = (await self.urec(uid)).get("rl") or [0, 0]
        return int(time.time()) - int(t) >= 3600 or int(n) < MAX_REQ_HOUR

    async def has_open_request(self, uid):
        """True while the user's last request is still waiting. Admins are never limited."""
        if self.kv is None or self.is_admin(uid):
            return False
        p = (await self.urec(uid)).get("p")
        return bool(p) and time.time() - int(p[1]) < PEND_TTL

    # ---------- "My request" ----------
    async def hist_update(self, uid, rid, status):
        """A request was decided / closed: show it in the user's record and free the lock."""
        if self.kv is None or not rid:
            return
        rec = await self.urec(uid)
        changed = False
        for it in rec.get("h") or []:
            if isinstance(it, dict) and it.get("r") == rid and it.get("s") != status:
                it["s"] = status
                changed = True
        p = rec.get("p")
        if p and p[0] == rid:
            del rec["p"]
            changed = True
        if changed:
            await self.usave(uid)

    async def hist_view(self, uid):
        """Shows only the user's current open request (with a Close button)."""
        rec = await self.urec(uid)
        pend = [i for i in (rec.get("h") or []) if isinstance(i, dict)
                and i.get("k") in ("d", "w") and i.get("s") == "p"]
        p, it = rec.get("p"), None
        if self.is_admin(uid):
            it = pend[-1] if pend else None
        elif p and time.time() - int(p[1]) < PEND_TTL:
            it = next((i for i in pend if i.get("r") == p[0]), None)
        rows = []
        if it:
            day = time.strftime("%d %b %H:%M", time.gmtime(int(it.get("t", 0)) + 3 * 3600))
            if it["k"] == "d":
                info = [("Type", "Deposit"), ("Amount", f"<b>{fmt(it['a'])} ETB</b>")]
            else:
                info = [("Type", "Withdrawal"), ("Code", esc(str(it["a"])))]
            body = card(info + [("Sent", day), ("Status", "Waiting for admin")])
            rows.append([{"text": "Close request", "callback_data": f"uc:{it['r']}"}])
        else:
            body = "You have no open request."
        rows.append([{"text": "Main menu", "callback_data": "menu"}])
        return f"<b>My request</b>\n\n{body}", {"inline_keyboard": rows}

    async def bot_username(self):
        """The bot's @username (BOT_USERNAME var if set, otherwise getMe, kept in memory)."""
        raw = getattr(self.env_ref, "BOT_USERNAME", None) if getattr(self, "env_ref", None) else None
        if raw:
            return str(raw).lstrip("@").strip()
        hit = _CACHE.get("botname")
        if hit:
            return hit[1]
        d = as_json(await self.tg("getMe", {})) or {}
        name = (d.get("result") or {}).get("username") or ""
        if name:
            _CACHE["botname"] = (0, name)
        return name

    async def refer_view(self, uid):
        name = await self.bot_username()
        if not name:
            return ("<b>Refer</b>\n\nReferral link isn't available right now. Please try again later.",
                    {"inline_keyboard": [[{"text": "Main menu", "callback_data": "menu"}]]})
        link = f"https://t.me/{name}?start=ref_{uid}"
        share_text = "Join me on this bot for fast 1xBet deposits and withdrawals!"
        share_url = f"https://t.me/share/url?url={quote(link, safe='')}&text={quote(share_text, safe='')}"
        text = (
            "<b>Refer a friend</b>\n\n"
            "Share your personal link with friends. Tap <b>Share</b> to send it, "
            "or <b>Copy link</b> to copy it.\n\n"
            f"<blockquote>{esc(link)}</blockquote>"
        )
        markup = {"inline_keyboard": [
            [{"text": "Share", "url": share_url}],
            [{"text": "Copy link", "copy_text": {"text": link}}],
            [{"text": "Main menu", "callback_data": "menu"}],
        ]}
        return text, markup

    def help_view(self, uid):
        lines = [
            "<b>Help</b>\n",
            "<b>Deposit</b> · send the amount, your 1xBet ID, then your payment proof.",
            "<b>Withdraw</b> · send your 4-character withdraw code, then where to receive the money.",
            "<b>My request</b> · see or close your open request.",
            "<b>Refer</b> · get your personal link to share with friends.",
            ("<b>Online check</b> · when you tap Deposit or Withdraw, the bot first confirms the agent is online."
             if self.alt_on else
             "<b>Is agent online?</b> · ask the agent to confirm they are available."),
            "<b>Support</b> · contact the admin if you have a problem.\n",
            "/start · main menu",
            "/deposit · start a deposit",
            "/withdraw · start a withdrawal",
            "/refer · your referral link",
            "/online_check · ask if the agent is online",
            "/history · my request",
            "/help · this message",
        ]
        if self.is_admin(uid):
            lines.append("/admin · admin panel")
        markup = {"inline_keyboard": [[{"text": "Main menu", "callback_data": "menu"}]]}
        return "\n".join(lines), markup

    # ---------- Deposit flow: amount -> 1xBet ID (type or tap saved) -> proof ----------
    async def ask_amount(self, chat_id, s, error=False, pre=""):
        lo, hi = s["min_dep"], s["max_dep"]
        note = pre + (err(f"Enter a valid amount between {fmt(lo)} and {fmt(hi)} ETB.") if error else "")
        text = (
            f"{head(DEP1)}\n\n{note}"
            f"Enter the amount in <b>ETB</b>.\n<i>Min {fmt(lo)} · Max {fmt(hi)}</i>\n\n"
            f"{self.how_to()}"
        )
        await self.step(chat_id, text, self.prompt_markup("Amount in ETB"), {"step": "dep1"})

    async def on_amount(self, chat_id, text):
        s = await self.eff_settings()
        if not s["dep_on"]:
            await self.clear_state(chat_id)
            return await self.ui(chat_id, "Deposits are temporarily unavailable. Please try again later.")
        amount = parse_amount(text)
        if amount is None or amount < s["min_dep"] or amount > s["max_dep"]:
            return await self.ask_amount(chat_id, s, error=True)
        await self.ask_xbet(chat_id, amount)

    async def ask_xbet(self, chat_id, amount, error=False):
        saved = await self.get_xids(chat_id)
        note = err("Invalid 1xBet ID. Send numbers only.") if error else ""
        if saved:
            ask = "Tap a saved ID below, or type a new <b>1xBet ID</b>."
            rows = [
                [{"text": f"1xBet · {x['a']}", "callback_data": f"sx:{x['a']}:{amount}"}]
                for x in saved
            ]
            rows.append([{"text": "Cancel", "callback_data": "cancel"}])
            markup = {"inline_keyboard": rows}
        else:
            ask = "Send your <b>1xBet ID</b>, the account to be credited."
            markup = self.prompt_markup("Your 1xBet ID")
        text = (
            f"{head(DEP2)}\n\n{note}"
            f"{card([('Amount', f'<b>{fmt(amount)} ETB</b>')])}\n\n"
            f"{ask}\n{self.how_to()}"
        )
        await self.step(chat_id, text, markup, {"step": "dep2", "amount": str(amount)})

    async def proof_error(self, chat_id, amount, xid, s, error):
        await self.delete(chat_id, self.pm)
        self.pm = None
        await self.show_pay_step(chat_id, amount, xid, s, error=error)

    async def show_pay_step(self, chat_id, amount, xid, s, error=None):
        methods = clean_methods(s.get("pay_methods"))
        if methods:
            lines = "\n".join(f"{esc(m['n'])} : <code>{esc(m['a'])}</code>" for m in methods)
            pay_block = f"<blockquote>{lines}</blockquote>"
        else:  # legacy free-text payment info
            pay = s["pay_info"]
            pay_block = pay if "<blockquote" in pay else f"<blockquote>{pay}</blockquote>"
        note = err(error) if error else ""
        body = (
            f"{head(DEP3)}\n\n{note}"
            f"{card([('Amount', f'<b>{fmt(amount)} ETB</b>'), ('1xBet ID', f'<code>{xid}</code>')])}\n\n"
            f"<b>Pay to</b>\n{pay_block}\n\n"
            "⚠️ <b>Important:</b> send the money from the <b>same payment method</b> you pay to. "
            "If you pay to CBE, send from your CBE account; to Telebirr, send from Telebirr; "
            "to CBE Birr, send from CBE Birr. Sending from a different method can leave the money "
            "stuck in transit, and the transfer may not complete successfully.\n\n"
            "After paying, send a <b>screenshot</b> or the <b>transaction ID</b>.\n"
            f"{self.how_to()}"
        )
        markup = self.prompt_markup("Screenshot or transaction ID")
        copy_rows = pay_copy_rows(methods)
        if copy_rows and "inline_keyboard" in markup:  # Copy buttons above Cancel
            markup = {"inline_keyboard": copy_rows + markup["inline_keyboard"]}
        await self.step(
            chat_id, body, markup,
            {"step": "dep3", "amount": str(amount), "xid": xid},
        )

    async def on_xbet(self, chat_id, amount, text):
        s = await self.eff_settings()
        if not s["dep_on"]:
            await self.clear_state(chat_id)
            return await self.ui(chat_id, "Deposits are temporarily unavailable. Please try again later.")
        xid = parse_xbet_id(text)
        if not xid:
            return await self.ask_xbet(chat_id, amount, error=True)
        await self.show_pay_step(chat_id, amount, xid, s)

    async def on_proof(self, msg, amount, xid):
        chat_id = msg["chat"]["id"]
        uid = msg["from"]["id"]
        s = await self.eff_settings()
        if not s["dep_on"]:
            await self.clear_state(chat_id)
            return await self.ui(chat_id, "Deposits are temporarily unavailable. Please try again later.")
        if not self.admins:
            print("ADMIN_ID is not set")
            return await self.ui(chat_id, "Service unavailable. Please try again later.")
        if not xid:
            return await self.ask_xbet(chat_id, amount)
        if not await self.rate_ok(uid):
            await self.clear_state(chat_id)
            return await self.ui(
                chat_id, "Too many requests. Please try again later.",
                self.menu_markup(s, self.is_admin(uid)),
            )
        if await self.has_open_request(uid):
            await self.clear_state(chat_id)
            return await self.ui(chat_id, OPEN_MSG, self.locked_markup(s, uid))

        ident = proof_ident(msg)
        if not ident:
            return await self.proof_error(
                chat_id, amount, xid, s, "Send a screenshot or a valid transaction ID.",
            )
        tk = None
        if self.kv is not None and not self.is_admin(uid):
            tk = hkey("txn:", ident)
            if await self.kv_exists(tk):
                return await self.proof_error(
                    chat_id, amount, xid, s, "This receipt was already used. Send a different one.",
                )

        rid, delivered = await self.send_to_admin(msg["from"], "d", amount, proof=msg, xid=xid, tk=tk)
        if tk:
            await self.kv_set(tk, 1, TXN_TTL)
        await self.note_request(uid, rid, "d", amount, delivered, xid=xid)
        await self.bump("dep_req")
        await self.clear_state(chat_id)
        await self.delete(chat_id, self.pm)
        self.pm = None
        await self.ui(
            chat_id,
            "<b>Request sent</b>\n\n"
            f"{card([('Deposit', f'<b>{fmt(amount)} ETB</b>'), ('1xBet ID', f'<code>{esc(xid)}</code>')])}\n\n"
            "Your request has been submitted. Please wait while the admin reviews and processes it. "
            "You'll be notified here.",
            self.sent_markup(s, uid),
        )

    # ---------- Withdraw flow: code -> method / saved account -> account ----------
    async def ask_wit_code(self, chat_id, error=None, pre=""):
        note = pre + (err(error) if error else "")
        text = (
            f"{head(WIT1)}\n\n{note}"
            "Send your <b>withdraw code</b>.\n"
            "<i>4 characters, letters and numbers. Capital and small letters are different.</i>\n\n"
            f"{self.how_to()}"
        )
        await self.step(chat_id, text, self.prompt_markup("Withdraw code"), {"step": "wit1"})

    async def on_wit_code(self, chat_id, text):
        s = await self.eff_settings()
        if not s["wit_on"]:
            await self.clear_state(chat_id)
            return await self.ui(chat_id, "Withdrawals are temporarily unavailable. Please try again later.")
        code = parse_wit_code(text)
        if not code:
            return await self.ask_wit_code(chat_id, error="Invalid code. It must be exactly 4 letters or numbers.")
        if await self.kv_exists(hkey("wc:", code)):
            return await self.ask_wit_code(chat_id, error="This code is already waiting for the admin's review.")
        await self.ask_wit_method(chat_id, code)

    async def ask_wit_method(self, chat_id, code):
        saved = await self.get_accounts(chat_id)
        rows = []
        for a in saved:
            rows.append([{
                "text": f"{METHODS[a['m']]} · {a['a']}",
                "callback_data": f"sa:{a['m']}:{a['a']}:{code}",
            }])
        rows.append([
            {"text": "CBE", "callback_data": f"wm:c:{code}"},
            {"text": "Telebirr", "callback_data": f"wm:t:{code}"},
            {"text": "CBE Birr", "callback_data": f"wm:b:{code}"},
        ])
        rows.append([{"text": "Cancel", "callback_data": "cancel"}])

        hint = (
            "Tap a saved account to send instantly, or pick a method below to use a new one."
            if saved else "Choose where you want to receive your money."
        )
        text = (
            f"{head(WIT2)}\n\n{card([('Withdraw code', esc(code))])}\n\n{hint}\n\n"
            "⚠️ Receive your money on the same payment method you used to deposit "
            "(CBE → CBE, Telebirr → Telebirr, CBE Birr → CBE Birr)."
        )
        await self.step(chat_id, text, {"inline_keyboard": rows}, {"step": "wit2", "code": code})

    async def ask_wit_account(self, chat_id, code, mkey, error=False):
        if mkey == "c":
            hint, ph = "13-digit CBE account number", "CBE account number"
        else:
            hint, ph = f"{METHODS[mkey]} phone number (09… or 07…)", "Phone number"
        note = err(f"Invalid {hint}. Try again.") if error else ""
        text = (
            f"{head(WIT3)}\n\n{note}"
            f"{card([('Withdraw code', esc(code)), ('Method', METHODS[mkey])])}\n\n"
            f"Send your <b>{hint}</b>.\n{self.how_to()}"
        )
        await self.step(
            chat_id, text, self.prompt_markup(ph),
            {"step": "wit3", "code": code, "method": mkey},
        )

    async def submit_withdraw(self, user, chat_id, code, mkey, account):
        """Final step, shared by typed accounts and saved-account buttons."""
        s = await self.eff_settings()
        if not s["wit_on"]:
            await self.clear_state(chat_id)
            return await self.ui(chat_id, "Withdrawals are temporarily unavailable. Please try again later.")
        if not self.admins:
            print("ADMIN_ID is not set")
            return await self.ui(chat_id, "Service unavailable. Please try again later.")
        if not await self.rate_ok(user["id"]):
            await self.clear_state(chat_id)
            return await self.ui(
                chat_id, "Too many requests. Please try again later.",
                self.menu_markup(s, self.is_admin(user["id"])),
            )
        if await self.has_open_request(user["id"]):
            await self.clear_state(chat_id)
            return await self.ui(chat_id, OPEN_MSG, self.locked_markup(s, user["id"]))
        tk = hkey("wc:", code) if self.kv is not None else None
        if tk and await self.kv_exists(tk):
            await self.clear_state(chat_id)
            return await self.ui(
                chat_id, "This code is already waiting for the admin's review.",
                self.locked_markup(s, user["id"]),
            )

        rid, delivered = await self.send_to_admin(
            user, "w", None, account=account, code=code, method=METHODS[mkey], tk=tk
        )
        if tk:
            await self.kv_set(tk, 1, TXN_TTL)
        await self.note_request(user["id"], rid, "w", code, delivered, account=(mkey, account))
        await self.bump("wit_req")
        await self.clear_state(chat_id)
        await self.ui(
            chat_id,
            "<b>Request sent</b>\n\n"
            f"{card([('Withdraw code', esc(code)), (METHODS[mkey], f'<code>{esc(account)}</code>')])}\n\n"
            "Your request has been submitted. Please wait while the admin reviews and processes it. "
            "You'll be notified here.",
            self.sent_markup(s, user["id"]),
        )

    async def on_wit_account(self, msg, code, mkey, text):
        chat_id = msg["chat"]["id"]
        if not code:
            return await self.ask_wit_code(chat_id)
        if mkey not in METHODS:
            return await self.ask_wit_method(chat_id, code)
        account = parse_account(mkey, text)
        if not account:
            return await self.ask_wit_account(chat_id, code, mkey, error=True)
        await self.submit_withdraw(msg["from"], chat_id, code, mkey, account)

    # ---------- Routing ----------
    async def on_message(self, msg):
        chat_id = msg["chat"]["id"]
        uid = msg["from"]["id"]
        text = msg.get("text") or ""
        reply = (msg.get("reply_to_message") or {}).get("text") or ""

        state = await self.get_state(chat_id) or {}
        step = state.get("step")
        self.pm = state.get("pm")

        if text.startswith("/start") or text.startswith("/admin"):
            await self.delete(chat_id, self.pm)
            if self.kv is not None:
                await self.delete(chat_id, msg["message_id"])
            self.pm = None
            await self.clear_state(chat_id)
            if text.startswith("/admin") and self.is_admin(uid):
                return await self.send_panel(chat_id)
            return await self.menu(chat_id, uid)

        if text.startswith("/agent") and str(uid) in self.alts:
            await self.delete(chat_id, self.pm)
            self.pm = None
            await self.clear_state(chat_id)
            out, markup = await self.alt_prof_view(uid, True)
            return await self.ui(chat_id, out, markup)

        cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") and text.split() else ""
        if cmd in ("/deposit", "/withdraw", "/refer", "/online_check"):
            await self.delete(chat_id, self.pm)
            if self.kv is not None:
                await self.delete(chat_id, msg["message_id"])
            self.pm = None
            await self.clear_state(chat_id)
            return await self.run_command(msg, cmd)

        if text.startswith("/help") or text.startswith("/history"):
            await self.delete(chat_id, self.pm)
            if self.kv is not None:
                await self.delete(chat_id, msg["message_id"])
            self.pm = None
            await self.clear_state(chat_id)
            if text.startswith("/help"):
                out, markup = self.help_view(uid)
            else:
                out, markup = await self.hist_view(uid)
            return await self.ui(chat_id, out, markup)

        # Admin is typing the reason for a rejection
        if step == "reason" and self.is_agent(uid):
            if self.kv is not None:
                await self.delete(chat_id, msg["message_id"])
            reason = text.strip()[:300]
            if not reason:
                return
            return await self.finish_reject(chat_id, state, reason)

        # Admin is composing a broadcast
        if step == "bc" and self.is_admin(uid):
            return await self.on_broadcast_msg(msg)

        # Alt agent (or the owner) is typing one of the alt agent's own settings
        if step == "aset" and (self.is_owner(uid) or (str(uid) in self.alts and str(uid) == str(state.get("aid")))):
            if self.kv is not None:
                await self.delete(chat_id, msg["message_id"])
            return await self.save_alt_setting(msg, state)

        # Admin / agent is adding a payment method (name, then account)
        if step in ("pmn", "pma"):
            pa = str(state.get("aid") or "")
            if self.is_admin(uid) if not pa else (self.is_owner(uid) or (str(uid) in self.alts and str(uid) == pa)):
                if self.kv is not None:
                    await self.delete(chat_id, msg["message_id"])
                return await self.on_pm_msg(msg, state)

        # Owner is typing the ID of an alt agent to add
        if step == "alt" and self.is_owner(uid):
            if self.kv is not None:
                await self.delete(chat_id, msg["message_id"])
            return await self.on_alt_msg(chat_id, text)

        # Admin is typing the ID of a user to ban
        if step == "ban" and self.is_admin(uid):
            if self.kv is not None:
                await self.delete(chat_id, msg["message_id"])
            return await self.on_ban_msg(chat_id, text)

        # Fallback when storage is off
        if not step and reply:
            if SET_MARK in reply:
                m = re.search(r"ref: (\w+)", reply)
                step, state = "set", {"key": m.group(1) if m else None}
            elif DEP1 in reply:
                step = "dep1"
            elif WIT1 in reply:
                step = "wit1"
            else:
                am = re.search(r"Amount\s+([\d,.]+) ETB", reply)
                xm = re.search(r"1xBet ID\s+(\d+)", reply)
                cm = re.search(r"Withdraw code\s+(\w+)", reply)
                mm = re.search(r"Method\s+(CBE Birr|Telebirr|CBE)", reply)
                if am and DEP2 in reply:
                    step, state = "dep2", {"amount": am.group(1).replace(",", "")}
                elif am and xm and DEP3 in reply:
                    step, state = "dep3", {"amount": am.group(1).replace(",", ""), "xid": xm.group(1)}
                elif cm and mm and WIT3 in reply:
                    step, state = "wit3", {
                        "code": cm.group(1),
                        "method": LABEL_TO_KEY[mm.group(1)],
                    }

        # Keep the chat tidy: remove typed answers (the payment proof stays)
        if self.kv is not None and step in ("set", "dep1", "dep2", "wit1", "wit2", "wit3"):
            await self.delete(chat_id, msg["message_id"])

        if step == "set" and self.is_admin(uid):
            return await self.save_setting(chat_id, state.get("key"), text, msg.get("entities"))
        if step == "dep1":
            return await self.on_amount(chat_id, text)
        if step == "dep2" and state.get("amount"):
            return await self.on_xbet(chat_id, state["amount"], text)
        if step == "dep3" and state.get("amount"):
            return await self.on_proof(msg, state["amount"], state.get("xid"))
        if step == "wit1":
            return await self.on_wit_code(chat_id, text)
        if step == "wit2" and state.get("code"):
            return await self.ask_wit_method(chat_id, state["code"])
        if step == "wit3" and state.get("code"):
            return await self.on_wit_account(msg, state["code"], state.get("method"), text)

        if (msg.get("photo") or msg.get("document")) and not step:
            if msg.get("media_group_id"):
                return
            s = await self.eff_settings()
            return await self.ui(
                chat_id,
                "<b>Session expired</b>\n\nI couldn't match this file to a request. "
                "Tap <b>Deposit</b>, then send the receipt when asked.",
                await self.user_markup(s, uid),
            )

        await self.menu(chat_id, uid)

    async def run_command(self, msg, cmd):
        """/deposit /withdraw /refer /online_check: same as tapping the matching menu button."""
        chat_id = msg["chat"]["id"]
        uid = msg["from"]["id"]
        if cmd == "/refer":
            out, markup = await self.refer_view(uid)
            return await self.ui(chat_id, out, markup)

        s = await self.eff_settings()
        # a fake "button press" so the existing flow code can be reused (id None = answer with a message)
        q = {"id": None, "from": msg["from"], "message": {"chat": msg["chat"], "message_id": None}}

        if cmd == "/online_check":
            if self.is_agent(uid):
                return await self.ui(chat_id, "<b>Online check</b>\n\nAgents and admins don't need the online check.",
                                     await self.user_markup(s, uid))
            return await self.online_ask(q)

        go = "deposit" if cmd == "/deposit" else "withdraw"
        is_dep = go == "deposit"
        menu = await self.user_markup(s, uid)
        if not s["dep_on" if is_dep else "wit_on"]:
            return await self.ui(chat_id, "<b>Temporarily unavailable</b>\n\nPlease try again later.", menu)
        if not await self.rate_ok(uid):
            return await self.ui(chat_id, "Too many requests. Please try again later.", menu)
        if await self.has_open_request(uid):
            return await self.ui(chat_id, OPEN_MSG, menu)
        if await self.online_needed(uid):
            return await self.online_ask(q, go=go)
        if is_dep:
            return await self.ask_amount(chat_id, s)
        return await self.ask_wit_code(chat_id)

    async def on_callback(self, q):
        data = q.get("data") or ""
        uid = q["from"]["id"]
        chat_id = q["message"]["chat"]["id"]
        self.pm = q["message"]["message_id"]

        if data in ("deposit", "withdraw"):
            is_dep = data == "deposit"
            s = await self.eff_settings()
            if not s["dep_on" if is_dep else "wit_on"]:
                return await self.answer(q, "Temporarily unavailable. Please try again later.", True)
            if not await self.rate_ok(uid):
                return await self.answer(q, "Too many requests. Please try again later.", True)
            if await self.has_open_request(uid):
                return await self.answer(q, OPEN_MSG, True)
            await self.answer(q)
            if await self.online_needed(uid):  # Alt mode: confirm the agent is online first, then go on by itself
                return await self.online_ask(q, go=data)
            if is_dep:
                return await self.ask_amount(chat_id, s)
            return await self.ask_wit_code(chat_id)

        # The agent didn't confirm: the customer may still go on (the request waits for the reply)
        if data in ("ao:go:deposit", "ao:go:withdraw"):
            await self.answer(q)
            return await self.go_flow(uid, data[6:])

        # Saved 1xBet ID: one tap moves on to the payment step
        if data.startswith("sx:"):
            s = await self.eff_settings()
            if not s["dep_on"]:
                return await self.answer(q, "Temporarily unavailable. Please try again later.", True)
            try:
                _, xid, amount = data.split(":", 2)
            except ValueError:
                return await self.answer(q)
            amt = parse_amount(amount)
            if not parse_xbet_id(xid) or amt is None:
                return await self.answer(q)
            if amt < s["min_dep"] or amt > s["max_dep"]:
                return await self.answer(q, "Amount is outside the allowed limits.", True)
            await self.answer(q)
            return await self.show_pay_step(chat_id, amt, xid, s)

        # New withdraw account: user picked CBE / Telebirr / CBE Birr
        if data.startswith("wm:"):
            s = await self.eff_settings()
            if not s["wit_on"]:
                return await self.answer(q, "Temporarily unavailable. Please try again later.", True)
            try:
                _, mkey, code = data.split(":", 2)
            except ValueError:
                return await self.answer(q)
            if mkey not in METHODS or not parse_wit_code(code):
                return await self.answer(q)
            await self.answer(q)
            return await self.ask_wit_account(chat_id, code, mkey)

        # Saved withdraw account: one tap sends the request
        if data.startswith("sa:"):
            s = await self.eff_settings()
            if not s["wit_on"]:
                return await self.answer(q, "Temporarily unavailable. Please try again later.", True)
            try:
                _, mkey, account, code = data.split(":", 3)
            except ValueError:
                return await self.answer(q)
            if mkey not in METHODS or not parse_account(mkey, account) or not parse_wit_code(code):
                return await self.answer(q)
            await self.answer(q)
            await self.tg("editMessageReplyMarkup", {
                "chat_id": chat_id,
                "message_id": q["message"]["message_id"],
                "reply_markup": {"inline_keyboard": []},
            })
            return await self.submit_withdraw(q["from"], chat_id, code, mkey, account)

        # Admin confirmed the broadcast
        if data == "bc:go":
            if not self.is_admin(uid):
                return await self.answer(q, "Admins only", True)
            state = await self.get_state(chat_id) or {}
            if state.get("step") != "bc_confirm" or not state.get("mid"):
                return await self.answer(q, "This broadcast has expired.", True)
            await self.clear_state(chat_id)
            await self.answer(q)
            await self.ui(chat_id, "<b>Broadcast</b>\n\nSending…")
            return await self.run_broadcast(chat_id, state["mid"])

        if data in ("menu", "cancel"):
            await self.answer(q)
            await self.clear_state(chat_id)
            return await self.menu(chat_id, uid)

        # User closes their own open request
        if data.startswith("uc:"):
            rid = data[3:]
            rec = await self.kv_get(f"req:{rid}", None)
            if not isinstance(rec, dict) or str(rec.get("u")) != str(uid):
                return await self.answer(q, "This request is no longer available.", True)
            res, _ = await self.close_request(rid, "user")
            await self.answer(q, "Request closed." if res == "ok" else "The admin already handled it.", True)
            out, markup = await self.hist_view(uid)
            return await self.ui(chat_id, out, markup)

        if data == "ref":
            await self.answer(q)
            await self.clear_state(chat_id)
            out, markup = await self.refer_view(uid)
            return await self.ui(chat_id, out, markup)

        if data == "hist":
            await self.answer(q)
            out, markup = await self.hist_view(uid)
            return await self.ui(chat_id, out, markup)

        # Admin skipped the rejection reason
        if data == "rs:skip":
            if not self.is_agent(uid):
                return await self.answer(q, "Admins only", True)
            await self.answer(q)
            return await self.finish_reject(chat_id, await self.get_state(chat_id) or {}, None)

        # An alt agent edits their own settings
        if data.startswith("ag:"):
            if str(uid) not in self.alts:
                return await self.answer(q, "Not allowed", True)
            parts = data.split(":")[1:]
            if not parts or parts[0] not in ("home", "set", "t", "pm"):
                return await self.answer(q)
            if parts[0] != "set":
                await self.clear_state(chat_id)
            return await self.alt_prof_action(q, chat_id, uid, parts, True)

        # Customer asks "Is agent online?"
        if data == "ao:ask":
            return await self.online_ask(q)
        if data.startswith("ao:st:"):
            await self.answer(q)
            return await self.online_status(chat_id, data[6:], uid)

        # Agent answers an online check
        if data.startswith(("ap:y:", "ap:n:")):
            if not self.is_agent(uid):
                return await self.answer(q, "Not allowed", True)
            return await self.online_answer(q, data[3] == "y", data[5:])

        if data.startswith(("ok:", "no:")):
            if not self.is_agent(uid):
                return await self.answer(q, "Not allowed", True)
            parts = data.split(":")
            if len(parts) < 4 or parts[1] not in ("d", "w"):
                return await self.answer(q)
            action, kind, user_id, ref = parts[:4]
            rid = parts[4] if len(parts) > 4 else None
            approved = action == "ok"
            rec = None
            msg_ref = {"chat_id": chat_id, "message_id": q["message"]["message_id"]}
            if rid:
                if rid in _BUSY:  # a second tap while the first is still working
                    return await self.answer(q)
                if len(_BUSY) > 5000:
                    _BUSY.clear()
                _BUSY.add(rid)
                # take the buttons away at once, so one tap is all that's needed (and possible)
                await self.tg("editMessageReplyMarkup", {
                    **msg_ref,
                    "reply_markup": {"inline_keyboard": [[{"text": "Processing…", "callback_data": "noop"}]]},
                })
            if rid and self.kv is not None:
                rec = await self.kv_get(f"req:{rid}", None)
                if not isinstance(rec, dict):
                    await self.tg("editMessageReplyMarkup", {
                        **msg_ref,
                        "reply_markup": {"inline_keyboard": [[{"text": "Expired", "callback_data": "noop"}]]},
                    })
                    return await self.answer(q, "This request has expired.", True)
                if rec.get("s") != "p":
                    done = {"a": "approved", "r": "rejected", "c": "closed"}.get(rec.get("s"), "handled")
                    await self.tg("editMessageReplyMarkup", {
                        **msg_ref,
                        "reply_markup": {"inline_keyboard": [[{"text": f"Already {done}", "callback_data": "noop"}]]},
                    })
                    return await self.answer(q, f"Already {done}.", True)
                rec["s"] = "a" if approved else "r"
                await self.kv_set(f"req:{rid}", rec, REQ_TTL)
                await self.open_drop(rid)
            await self.answer(q)

            notified = None
            if approved:
                notified = await self.notify_decision(user_id, kind, ref, True, None)

            who = (q["from"].get("first_name") or "admin")[:20]
            label = f"{'Approved' if approved else 'Rejected'} by {who}"[:60]
            targets = rec["m"] if rec and rec.get("m") else [[chat_id, q["message"]["message_id"]]]
            if approved:  # one line only: no "Approved by ..." button
                if notified is False:
                    done_rows = [
                        [{"text": "⚠️ User approved, but did NOT receive it", "callback_data": "noop"}],
                        [{"text": "Open user chat", "url": f"tg://user?id={user_id}"}],
                    ]
                else:
                    done_rows = [[{"text": "✅ User approved", "callback_data": "noop"}]]
            else:
                done_rows = [[{"text": label, "callback_data": "noop"}]]
            if not self.is_admin(user_id):
                done_rows.append([{"text": "Ban user", "callback_data": f"bn:{user_id}"}])
            for c, m in targets:
                await self.tg("editMessageReplyMarkup", {
                    "chat_id": c,
                    "message_id": m,
                    "reply_markup": {"inline_keyboard": done_rows},
                })
            await self.bump(f"{'dep' if kind == 'd' else 'wit'}_{'ok' if approved else 'no'}")
            await self.hist_update(user_id, rid, "a" if approved else "r")

            if rec and rec.get("tk") and (not approved or kind == "w"):
                try:
                    await self.kv.delete(rec["tk"])
                except Exception:
                    print("txn delete error", traceback.format_exc())
            if approved:
                return
            if self.kv is None:
                return await self.notify_decision(user_id, kind, ref, False, None)
            await self.clear_state(chat_id)
            self.pm = None
            return await self.step(
                chat_id,
                "<b>Reject reason</b>\n\nSend a short reason for the user, or tap Skip.\n\nType it below.",
                {"inline_keyboard": [[{"text": "Skip", "callback_data": "rs:skip"}]]},
                {"step": "reason", "uid": user_id, "kind": kind, "ref": ref},
            )

        # Admin tapped "Ban user" on a request card
        if data.startswith("bn:"):
            if not self.is_admin(uid):
                return await self.answer(q, "Not allowed", True)
            target = data[3:]
            if not target.isdigit():
                return await self.answer(q)
            res = await self.ban_user(target)
            popup = {
                "ok": f"User {target} is banned.",
                "already": f"User {target} is already banned.",
                "admin": "Admins can't be banned.",
            }
            return await self.answer(q, popup.get(res, "Storage not connected: can't ban."), True)

        if data.startswith("adm:"):
            if not self.is_admin(uid):
                return await self.answer(q, "Admins only", True)
            parts = data.split(":")
            if parts[1] != "set":
                await self.clear_state(chat_id)
            if parts[1] == "pm":
                return await self.pm_action(q, chat_id, None, parts[2:], False)
            if parts[1] == "bc":
                await self.answer(q)
                return await self.ask_broadcast(chat_id)
            if parts[1] == "bans":
                await self.answer(q)
                text, markup = await self.bans_view()
                return await self.ui(chat_id, text, markup)
            if parts[1] == "banask":
                await self.answer(q)
                return await self.ask_ban(chat_id)
            if parts[1] == "unban" and len(parts) == 3 and parts[2].isdigit():
                await self.answer(q)
                await self.unban_user(parts[2])
                text, markup = await self.bans_view(f"<b>Unbanned</b> · <code>{parts[2]}</code>\n\n")
                return await self.ui(chat_id, text, markup)
            if parts[1].startswith("alt"):
                if not self.is_owner(uid):
                    return await self.answer(q, "Only the owner can manage alt agents.", True)
                s = await self.settings()
                alts = [str(a) for a in (s.get("alts") or [])]
                note = ""
                if parts[1] == "altadd":
                    await self.answer(q)
                    return await self.ask_alt(chat_id)
                if parts[1] in ("alta", "alts", "altt", "altp") and len(parts) >= 3:
                    op = {"alta": ["home"], "alts": ["set"], "altt": ["t"], "altp": ["pm"]}[parts[1]] + parts[3:]
                    return await self.alt_prof_action(q, chat_id, parts[2], op, False)
                if parts[1] == "altuse" and len(parts) == 3 and parts[2] in alts:
                    s["alt_cur"] = parts[2]
                    if not await self.save_settings(s):
                        return await self.answer(q, "Storage not connected: can't save.", True)
                    note = f"<b>In use</b> · {esc(await self.agent_name(parts[2]))}\n\n"
                if parts[1] == "alttog":
                    cur = str(s.get("alt_cur") or "")
                    cur = cur if cur in alts else (alts[0] if alts else "")
                    prof = (s.get("alt_prof") or {}).get(cur) or {}
                    if not s.get("alt_on") and not alts:
                        note = err("Add an alt agent first.")
                    elif not s.get("alt_on") and not (prof.get("pay_info") or clean_methods(prof.get("pay_methods"))):
                        note = err("Set the payment info of the agent in use first (⚙ next to their name). "
                                   "Customers would otherwise pay the wrong account.")
                    else:
                        s["alt_on"] = not s.get("alt_on")
                        s["alt_cur"] = cur
                        if not await self.save_settings(s):
                            return await self.answer(q, "Storage not connected: can't save.", True)
                        note = f"<b>Alt mode {'on' if s['alt_on'] else 'off'}</b>\n\n"
                if parts[1] == "altrm" and len(parts) == 3 and parts[2] in alts:
                    s["alts"] = [a for a in alts if a != parts[2]]
                    (s.get("alt_prof") or {}).pop(parts[2], None)
                    if str(s.get("alt_cur") or "") == parts[2]:
                        s["alt_cur"] = s["alts"][0] if s["alts"] else ""
                    if not s["alts"]:
                        s["alt_on"] = False  # nobody left to send to
                    if not await self.save_settings(s):
                        return await self.answer(q, "Storage not connected: can't save.", True)
                    note = f"<b>Removed</b> · <code>{parts[2]}</code>\n\n"
                await self.answer(q)
                text, markup = await self.alt_view(note)
                return await self.ui(chat_id, text, markup)
            if parts[1] == "reqs":
                await self.answer(q)
                text, markup = await self.reqs_view()
                return await self.ui(chat_id, text, markup)
            if parts[1] == "close" and len(parts) == 3:
                await self.answer(q)
                who = (q["from"].get("first_name") or "admin")[:20]
                res, rec = await self.close_request(parts[2], f"admin {who}")
                if res == "ok":
                    await self.notify_closed(rec["u"], rec["k"], rec["a"])
                else:
                    await self.open_drop(parts[2])  # stale entry: remove it from the list
                note = {"ok": "<b>Closed</b>\n\n", "done": err("Already handled."),
                        "expired": err("Request expired.")}[res]
                text, markup = await self.reqs_view(note)
                return await self.ui(chat_id, text, markup)
            s = await self.settings()
            if parts[1] in ("tdep", "twit"):
                key = "dep_on" if parts[1] == "tdep" else "wit_on"
                s[key] = not s[key]
                if not await self.save_settings(s):
                    return await self.answer(q, "Storage not connected: can't save.", True)
            await self.answer(q)
            if parts[1] == "set" and len(parts) == 3 and parts[2] in SETTING_INFO:
                return await self.ask_setting(chat_id, parts[2])
            if parts[1] == "stats":
                text, markup = await self.stats_view()
                return await self.ui(chat_id, text, markup)
            text, markup = self.panel_view(s)
            return await self.ui(chat_id, text, markup)

        await self.answer(q)


class Default(WorkerEntrypoint):
    async def setup(self, request):
        """GET /setup?key=<WEBHOOK_SECRET> registers the webhook (with the secret) and the command list."""
        url = urlparse(str(request.url))
        if url.path.rstrip("/") != "/setup":
            return Response("OK")
        secret = getattr(self.env, "WEBHOOK_SECRET", None)
        key = (parse_qs(url.query).get("key") or [""])[0]
        if not secret or not hmac.compare_digest(key.encode(), str(secret).encode()):
            return Response("Forbidden", status=403)
        bot = Bot(self.env)
        hook = await bot.tg("setWebhook", {
            "url": f"{url.scheme}://{url.netloc}/",
            "secret_token": str(secret),
            "allowed_updates": ["message", "callback_query"],
        })
        cmds = await bot.tg("setMyCommands", {"commands": [
            {"command": "start", "description": "Main menu"},
            {"command": "deposit", "description": "Deposit money"},
            {"command": "withdraw", "description": "Withdraw money"},
            {"command": "refer", "description": "Refer a friend"},
            {"command": "online_check", "description": "Is the agent online?"},
            {"command": "history", "description": "My request"},
            {"command": "help", "description": "How it works"},
        ]})
        return Response(f"setWebhook: {hook}\nsetMyCommands: {cmds}")

    async def scheduled(self, controller, env, ctx):
        """Cron trigger (every minute): alt-agent online checks with no answer move to the next agent."""
        try:
            bot = Bot(self.env)
            await bot.load_alts()
            await bot.ping_tick()
        except Exception:
            print("cron error", traceback.format_exc())

    async def report_error(self, update, tb):
        """Never stay silent: tell the user to retry and show the first admin what broke."""
        try:
            bot = Bot(self.env)
            m = (update or {}).get("message") or {}
            q = (update or {}).get("callback_query") or {}
            chat_id = (m.get("chat") or {}).get("id") or ((q.get("message") or {}).get("chat") or {}).get("id")
            who = m.get("from") or q.get("from") or {}
            if q.get("id"):
                await bot.answer(q)
            short = "\n".join(tb.strip().splitlines()[-4:])[-700:]
            if chat_id:
                await bot.send(
                    chat_id,
                    "<b>Something went wrong</b>\n\nPlease send /start and try again. The admin has been told.",
                )
            for aid in bot.admins[:1]:
                await bot.send(aid, f"<b>Bot error</b>\n\nUser <code>{who.get('id', '?')}</code>\n<pre>{esc(short)}</pre>")
        except Exception:
            print("report error failed", traceback.format_exc())

    async def fetch(self, request):
        if request.method == "GET":
            return await self.setup(request)
        if request.method != "POST":
            return Response("OK")
        secret = getattr(self.env, "WEBHOOK_SECRET", None)
        if secret:
            got = request.headers.get("X-Telegram-Bot-Api-Secret-Token") or ""
            if not hmac.compare_digest(str(got).encode(), str(secret).encode()):
                return Response("Forbidden", status=403)
        update = None
        try:
            update = await request.json()
            bot = Bot(self.env)
            await bot.load_alts()
            if update.get("message"):
                msg = update["message"]
                private = msg["chat"].get("type") == "private"
                if await bot.is_banned(msg["from"]["id"]):
                    if private:
                        await bot.send(msg["chat"]["id"], BAN_MSG)
                else:
                    if private:
                        await bot.touch(msg["from"]["id"])
                    await bot.on_message(msg)
            elif update.get("callback_query"):
                q = update["callback_query"]
                if await bot.is_banned(q["from"]["id"]):
                    await bot.answer(q, BAN_MSG, True)
                else:
                    await bot.touch(q["from"]["id"])
                    await bot.on_callback(q)
        except Exception:
            tb = traceback.format_exc()
            print("ERROR:", tb)
            await self.report_error(update, tb)
        return Response("OK")
