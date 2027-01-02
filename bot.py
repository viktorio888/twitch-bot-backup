import fcntl as _fcntl
_SYNC_FILE = "/tmp/twitch_group_sync.json"

def _update_and_get_all_statuses(my_nick: str, sent_cnt: int, is_active: bool) -> str:
    now = time.time()
    def _upd(d):
        st = d.setdefault("statuses", {})
        if is_active:
            st[my_nick] = {"sent": sent_cnt, "ts": now}
        else:
            st.pop(my_nick, None)
        # Убираем зависшие записи старше 12 минут
        for k in list(st.keys()):
            if now - st[k].get("ts", 0) > 720:
                st.pop(k, None)
        return ", ".join(f"{k}({v['sent']})" for k, v in st.items()) or "нет активных"
    return _sync_read_write(_upd)

def _check_proc_leader(my_nick: str, am_banned: bool = False) -> bool:
    now = time.time()
    def _upd(d):
        if am_banned:
            if d.get("leader") == my_nick:
                d["leader"] = ""
                d["leader_hb"] = 0.0
            return False
        cur = d.get("leader", "")
        hb = d.get("leader_hb", 0.0)
        if not cur or cur == my_nick or (now - hb > 20.0):
            d["leader"] = my_nick
            d["leader_hb"] = now
            return True
        return False
    return _sync_read_write(_upd)

def _sync_read_write(fn):
    os.makedirs("/tmp", exist_ok=True)
    with open(_SYNC_FILE, "a+", encoding="utf-8") as f:
        _fcntl.flock(f, _fcntl.LOCK_EX)
        f.seek(0)
        try:
            data = json.load(f)
        except Exception:
            data = {"last_post_ts": 0.0, "min_gap": 45, "recent_phrases": []}
        res = fn(data)
        f.seek(0)
        f.truncate()
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        _fcntl.flock(f, _fcntl.LOCK_UN)
        return res
import json
import os
import time
import re
import asyncio
import random
from collections import Counter, deque
from datetime import datetime, timedelta
import aiohttp
from twitchio.ext import commands
from config import (
    TARGET_CHANNEL, OFFLINE_CHECK, ONLINE_CHECK, CONTEXT_SIZE,
    MIN_NEW_MSGS, MAX_MSG_AGE_SEC, DEBUG_CONTEXT, STOP_WORDS,
    RX_MENTION, RX_WORDS, RX_MSG_ID, RX_URL, EMOTE_MAP
)
try:
    from config import KNOWN_CHAT_BOTS as _KNOWN_CHAT_BOTS
except Exception:
    _KNOWN_CHAT_BOTS = {"nightbot", "streamelements", "moobot", "wizebot"}
try:
    from services import get_channel_overrides as _get_channel_overrides
except Exception:
    def _get_channel_overrides(ch):
        return {"known_chat_bots": [], "stop_words_extra": [], "profanity_extra": [], "streamer_names": []}

# === Режим быстрого теста: флаг-файл /tmp/twitch_fast_mode ===
# Управляется botfast/botnorm в .bashrc. bot.py не редактируется.
FAST_MODE = os.path.exists("/tmp/twitch_fast_mode")
if FAST_MODE:
    MIN_NEW_MSGS = 2
    MIN_GAP_MIN, MIN_GAP_MAX = 20, 20
else:
    MIN_GAP_MIN, MIN_GAP_MAX = 45, 75
import services as srv_mod
from services import load_accounts, load_bot_style, save_bot_style, refresh_account_token
import aiohttp as _aiohttp_orig
import socket as _socket
from urllib.parse import urlparse as _urlparse
from aiohttp_socks import ProxyConnector as _ProxyConnector

_BOT_IDX = int(os.environ.get("BOT_SINGLE_INDEX", "0"))
_BOT_LOCK_FILE = f"/tmp/twitch_bot_{_BOT_IDX}.lock"
_BOT_LOCK_FD = None

def _acquire_bot_lock():
    """Эксклюзивный flock на /tmp/twitch_bot_<idx>.lock.
    Если лок уже держит другой процесс — выходим: этот бот уже запущен."""
    global _BOT_LOCK_FD
    _BOT_LOCK_FD = open(_BOT_LOCK_FILE, "w")
    try:
        _fcntl.flock(_BOT_LOCK_FD, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
    except IOError:
        print(f"[Бот #{_BOT_IDX}] Уже запущен (lock {_BOT_LOCK_FILE}), выхожу.", flush=True)
        os._exit(0)
    _BOT_LOCK_FD.write(f"{os.getpid()}\n")
    _BOT_LOCK_FD.flush()

def _pick_alive_proxy(idx: int) -> str | None:
    cand = None
    try:
        accs = json.load(open("/root/twitch-chatter/accounts.json", encoding="utf-8"))
        if 0 <= idx < len(accs) and accs[idx].get("proxy"):
            cand = accs[idx]["proxy"]
            u = _urlparse(cand)
            with _socket.create_connection((u.hostname, int(u.port)), timeout=3.0):
                return cand
    except Exception as e:
        if cand:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] [Proxy #{idx+1}] ВНИМАНИЕ: прокси {cand.split('@')[-1]} недоступен ({e}) — direct/молчание", flush=True)
    return None

_ACTIVE_PROXY = None
_PROXY_MODE = "uninit"
_aiohttp_patched = False

_OrigClientSession = _aiohttp_orig.ClientSession

def _proxied_session_factory(*args, **kwargs):
    if _ACTIVE_PROXY and "connector" not in kwargs:
        kwargs["connector"] = _ProxyConnector.from_url(_ACTIVE_PROXY, rdns=True)
    return _OrigClientSession(*args, **kwargs)

def _activate_proxy_if_needed():
    global _ACTIVE_PROXY, _PROXY_MODE, _aiohttp_patched
    if _PROXY_MODE != "uninit":
        return _ACTIVE_PROXY
    cand = _pick_alive_proxy(_BOT_IDX)
    if cand:
        _ACTIVE_PROXY = cand
        _PROXY_MODE = "proxy"
        nick = load_accounts()[_BOT_IDX]["nick"]
        print(f"[{datetime.now().strftime('%H:%M:%S')}] [Proxy #{_BOT_IDX+1} | {nick}] ({nick}) Назначен SOCKS5: {_ACTIVE_PROXY.split('@')[-1]} -> #{TARGET_CHANNEL}", flush=True)
        if not _aiohttp_patched:
            _aiohttp_orig.ClientSession = _proxied_session_factory
            _aiohttp_patched = True
    else:
        _ACTIVE_PROXY = None
        _PROXY_MODE = "direct"
    return _ACTIVE_PROXY

from services import (
    now_str, load_memory, save_memory, check_initial_groq_model,
    call_groq_with_fallback, ensure_valid_chat_token,
    get_app_access_token, get_stream_info, check_can_chat_on_channel
)
try:
    from services import RX_SOFT_MAT as _RX_PROFANITY
except Exception:
    import re as _re
    _RX_PROFANITY = _re.compile(r"\b(бля\w*|сук\w*|хуй\w*|хуе\w*|пизд\w*|еба\w*|ёба\w*|наху\w*|поху\w*|залуп\w*|хули\w*|хуя\w*)\b", _re.IGNORECASE)

import atexit as _atexit, sys as _sys, signal as _signal
_CURRENT_BOT = None

def _save_on_exit():
    b = _CURRENT_BOT
    if not b:
        return
    try:
        if getattr(b, "is_leader", False):
            save_memory(TARGET_CHANNEL, b.memory)
        save_bot_style(TARGET_CHANNEL, b.acc["nick"], b.style_memory)
    except Exception:
        pass

_atexit.register(_save_on_exit)

def _handle_term(signum, frame):
    _sys.exit(0)

_signal.signal(_signal.SIGTERM, _handle_term)

NICK_COLORS = ["\033[96m", "\033[94m", "\033[95m", "\033[93m", "\033[92m"]

def color_nick(name: str) -> str:
    c = NICK_COLORS[sum(ord(ch) for ch in name) % len(NICK_COLORS)]
    return f"{c}{name}\033[0m"

NOTICE_TRANSLATIONS = {
    "msg_verified_only": "нужен подтверждённый телефон или почта в аккаунте Twitch",
    "msg_warned": "получено предупреждение от модератора (требуется подтвердить в браузере; пока не подтверждено — писать нельзя)",
    "msg_followersonly": "чат только для фолловеров (подпишитесь или подождите)",
    "msg_subsonly": "чат только для платных подписчиков (Sub-only)",
    "msg_emoteonly": "включен режим только смайлов",
    "msg_slowmode": "слишком часто (включен медленный режим)",
    "msg_duplicate": "дубликат сообщения (R9K/антиспам)",
    "msg_ratelimit": "превышен лимит сообщений за 30 секунд",
    "msg_r9k": "сообщение не уникально (режим R9K)",
    "msg_rejected": "заблокировано автомодератором канала (AutoMod)",
    "msg_automod_held": "удержано AutoMod канала на проверку",
    "msg_rejected_mandatory": "запрещённое слово (фильтр канала)",
    "msg_channel_suspended": "канал заблокирован на Twitch",
}

def translate_notice(msg_id: str) -> str:
    return NOTICE_TRANSLATIONS.get(msg_id, msg_id)

GROUP_STATE = {
    "last_post_ts": 0.0,
    "min_gap": 40,
    "api_pause_until": 0.0,
    "bot_nicks": set(),
    "leader_nick": "",
    "last_summary_ts": time.time(),
    "active_map": {},
    "send_lock": asyncio.Lock(),
    "recent_phrases": deque(maxlen=15),
}

ALL_BOT_NICKS = {a["nick"].lower() for a in load_accounts()}

class ContextChatBot(commands.Bot):
    def __init__(self, account: dict, is_leader: bool = False):
        global _CURRENT_BOT
        self.acc = account
        _CURRENT_BOT = self
        self._overrides = _get_channel_overrides(TARGET_CHANNEL)
        self._extra_prof_re = None
        _pe = self._overrides.get("profanity_extra") or []
        if _pe:
            try:
                self._extra_prof_re = re.compile("|".join(f"(?:{p})" for p in _pe), re.IGNORECASE)
            except Exception:
                self._extra_prof_re = None
        if is_leader:
            GROUP_STATE['leader_nick'] = account['nick'].lower()
        self.is_leader = is_leader
        self.role_name = account.get("role", "joker")
        self.role_prompt = account.get("role_prompt", "")
        super().__init__(token=account["access_token"], prefix="!", initial_channels=[TARGET_CHANNEL])
        self.style_memory = load_bot_style(TARGET_CHANNEL, account["nick"])
        self._clean_good_examples()
        self.chat_history = deque(maxlen=CONTEXT_SIZE)
        self.recent_bot_replies = deque(maxlen=25)
        self._user_reply_ts = {}
        self._recent_anchor_sigs = deque(maxlen=12)
        self._skip_anchors = {}
        self.last_bot_message = ""
        self.last_prompt_context = ""
        self.last_sent_time = None
        self._echo_event = asyncio.Event()
        self._echo_ts = 0.0
        self._send_lock = asyncio.Lock()
        self._last_msg_rx = time.time()
        self._stale_warned_ts = 0.0
        self._last_send_ts = 0.0
        self.saved_last_reply = False
        self.new_messages_count = 0
        self.total_sent = 0
        self.connected_at = None
        self.is_live = False
        self.is_banned = False
        self.timeout_until = 0.0
        self.api_pause_until = 0.0
        self.last_debug_pulse = 0.0
        self.last_notice_ts = 0.0
        self.last_notice_reason = ""
        self.last_mention_reply = 0.0
        self.memory = load_memory(TARGET_CHANNEL)
        self.current_category = ""
        self.current_title = ""
        self.msgs_since_save = 0
        self.last_sent_record = None  # (ts, context_str, reply_str)
        self.lore_buffer = deque(maxlen=50)
        self.msgs_since_lore = 0

    async def event_ready(self):
        self.connected_at = datetime.now()
        # Создаём файлы памяти/стиля сразу при старте, чтобы botmem всегда видел их
        if self.is_leader:
            save_memory(TARGET_CHANNEL, self.memory)
        save_bot_style(TARGET_CHANNEL, self.acc["nick"], self.style_memory)
        sn = (self.nick or self.acc["nick"])[:10]
        print(f"\033[90m[{now_str()}]\033[0m \033[96m+ {self.nick} ({self.role_name}) @{TARGET_CHANNEL}\033[0m", flush=True)
        self.loop.create_task(self.chatter_loop())

    async def event_disconnect(self):
        print(f"[{now_str()}] [Связь] {self.nick}: TwitchIO disconnect", flush=True)

    async def event_raw_notice(self, data: str):
        m = RX_MSG_ID.search(data)
        msg_id = m.group(1) if m else "unknown"
        if msg_id == "msg_banned":
            print(f"[{now_str()}] [БАН] {self.nick} забанен на #{TARGET_CHANNEL}! Останавливаюсь.", flush=True)
            self.is_banned = True; _check_proc_leader((self.nick or self.acc["nick"]).lower(), True)
            if self.is_leader:
                GROUP_STATE['leader_nick'] = ''
            save_bot_style(TARGET_CHANNEL, self.acc["nick"], self.style_memory)
            self.loop.create_task(self.close())
        elif msg_id == "msg_timedout":
            print(f"[{now_str()}] [ТАЙМАУТ] Мут в чате #{TARGET_CHANNEL}. Пауза 10 минут.", flush=True)
            self.timeout_until = datetime.now().timestamp() + 600
        elif msg_id == "msg_warned":
            _warn_sec = 3600
            self.timeout_until = max(self.timeout_until, datetime.now().timestamp() + _warn_sec)
            _nick_w = (self.nick or self.acc["nick"]).lower()
            _ch_w = TARGET_CHANNEL.lower()
            try:
                def _upd_warn(d):
                    wu = d.get("warned_until") or {}
                    wu.setdefault(_ch_w, {})[_nick_w] = time.time() + _warn_sec
                    d["warned_until"] = wu
                    return True
                _sync_read_write(_upd_warn)
            except Exception:
                pass
            print(f"[{now_str()}] [ПРЕДУПРЕЖДЕНИЕ] {self.nick} получил msg_warned в #{TARGET_CHANNEL}. "
                  f"Пауза {_warn_sec // 60} мин — нужно подтвердить предупреждение в браузере "
                  f"(зайти в чат под аккаунтом {self.nick} и нажать Acknowledge).", flush=True)
        elif msg_id not in ["room_mods", "msg_room_not_found"]:
            human_reason = translate_notice(msg_id)
            self.last_notice_ts = datetime.now().timestamp()
            self.last_notice_reason = human_reason
            print(f"[{now_str()}] [Отказ Twitch]: {human_reason}", flush=True)
            if msg_id == "msg_verified_only":
                self.timeout_until = datetime.now().timestamp() + 3600

    def check_personal_reaction(self, text: str):
        if self.last_sent_record:
            sent_ts, ctx_str, rep_str = self.last_sent_record
            if datetime.now().timestamp() - sent_ts <= 25:
                low_t = text.lower()
                bot_nick = (self.nick or self.acc["nick"]).lower()
                if bot_nick in low_t or any(w in low_t for w in ["lul", "хаха", "ахах", "жиза", "база", "факт", "согл", "4head", "kekw", "плюс"]) or low_t.strip() in ["+", "++", "да", "ага"]:
                    ex = self.style_memory.setdefault("good_examples", [])
                    if not self._ctx_has_bot(ctx_str) and not any(x.get("reply") == rep_str for x in ex):
                        ex.append({"context": ctx_str, "reply": rep_str})
                        save_bot_style(TARGET_CHANNEL, self.acc["nick"], self.style_memory)
                    self.last_sent_record = None
            else:
                self.last_sent_record = None

    def learn_from_message(self, text: str, author: str = ""):
        if author:
            regs = self.memory.setdefault("regulars", {})
            regs[author.lower()] = regs.get(author.lower(), 0) + 1

        # Если в течение 25 сек после реплики бота зрители отреагировали — сохраняем в эталонные примеры
        if self.last_sent_record:
            sent_ts, ctx_str, rep_str = self.last_sent_record
            now_ts = datetime.now().timestamp()
            if now_ts - sent_ts <= 25:
                low_t = text.lower()
                bot_nick = (self.nick or "doni_love_bayanist").lower()
                is_reaction = (
                    bot_nick in low_t
                    or any(w in low_t for w in ["lul", "хаха", "ахах", "жиза", "база", "факт", "согл", "4head", "kekw", "плюс"])
                    or low_t.strip() in ["+", "++", "да", "ага"]
                )
                if is_reaction:
                    examples = self.style_memory.setdefault("good_examples", [])
                    if not self._ctx_has_bot(ctx_str) and not any(ex.get("reply") == rep_str for ex in examples):
                        examples.append({"context": ctx_str, "reply": rep_str})
                        save_bot_style(TARGET_CHANNEL, self.acc["nick"], self.style_memory)
                    self.last_sent_record = None
            else:
                self.last_sent_record = None
        clean_for_slang = RX_MENTION.sub("", RX_URL.sub("", text))
        for w in RX_WORDS.findall(clean_for_slang):
            w_low = w.lower()
            _stop_all = STOP_WORDS | set(self._overrides.get("stop_words_extra") or [])
            _extra_prof = bool(self._extra_prof_re and self._extra_prof_re.search(w_low))
            if w_low not in _stop_all and not _RX_PROFANITY.search(w_low) and not _extra_prof:
                key = w if w.isupper() else w_low
                self.memory["slang"][key] = self.memory["slang"].get(key, 0) + 1

        if (
            self.last_bot_message
            and self.last_sent_time
            and not self.saved_last_reply
            and (datetime.now() - self.last_sent_time).total_seconds() <= 35
        ):
            bot_nick = (self.nick or "doni_love_bayanist").lower()
            markers = ["lul", "ахах", "хах", "жиза", "база", "факт", "+", "согл", bot_nick]
            if any(m in text.lower() for m in markers):
                _ex = self.style_memory.setdefault("good_examples", [])
                if not self._ctx_has_bot(self.last_prompt_context) and not any(x.get("reply") == self.last_bot_message for x in _ex):
                    _ex.append({
                        "context": self.last_prompt_context[-250:],
                        "reply": self.last_bot_message,
                    })
                    save_bot_style(TARGET_CHANNEL, self.acc["nick"], self.style_memory)
                self.saved_last_reply = True

        self.msgs_since_save += 1
        if self.msgs_since_save >= 10:
            save_memory(TARGET_CHANNEL, self.memory)
            self.msgs_since_save = 0
        self.last_sent_record = None  # (ts, context_str, reply_str)

    async def event_message(self, message):
        self._last_msg_rx = time.time()
        try:
            _nk_rx = (self.nick or self.acc["nick"]).lower()
            def _rst_stale(d):
                m = d.get("chat_stale") or {}
                if m.get(_nk_rx):
                    m.pop(_nk_rx, None)
                    d["chat_stale"] = m
                    return True
                return False
            _sync_read_write(_rst_stale)
        except Exception:
            pass
        me = (self.nick or self.acc['nick']).lower()
        if not GROUP_STATE['leader_nick']:
            GROUP_STATE['leader_nick'] = me
        self.is_leader = _check_proc_leader(me, self.is_banned)
        if message.echo:
            self._echo_ts = datetime.now().timestamp()
            self._echo_event.set()
            return
        if not message.author:
            return
        author = message.author.name.lower()
        text = message.content.strip()
        _chat_bots = _KNOWN_CHAT_BOTS | {b.lower() for b in (self._overrides.get("known_chat_bots") or [])}
        if author in _chat_bots or text.startswith("!"):
            return

        if author in ALL_BOT_NICKS:
            # Реплики других ботов — не считаем за сообщения чата:
            # не в контекст, обучение, лор, скорость и MIN_NEW_MSGS.
            # Это убирает эхо-камеру (боты учатся друг у друга и считают друг друга зрителями).
            return

        now_ts = datetime.now().timestamp()
        self.chat_history.append((now_ts, f"{message.author.name}: {text}"))
        self.new_messages_count += 1
        if self.is_leader:
            self.learn_from_message(text, message.author.name)
        else:
            self.check_personal_reaction(text)
        self.lore_buffer.append(f"{message.author.name}: {text}")
        self.msgs_since_lore += 1
        if self.is_leader and self.msgs_since_lore >= 35:
            # Затухание старого сленга, чтобы свежие слова стрима сразу выходили в топ
            decayed = {k: round(v * 0.8, 2) for k, v in self.memory.get("slang", {}).items() if v * 0.8 >= 0.9}
            self.memory["slang"] = decayed
            self.msgs_since_lore = 0
            self.loop.create_task(self.extract_channel_lore())

        bot_nick = (self.nick or "doni_love_bayanist").lower()
        clean_no_nick = re.sub(r"@\w+", "", text).strip()
        if author not in ALL_BOT_NICKS and bot_nick in text.lower() and len(clean_no_nick) >= 3 and (now_ts - self.last_mention_reply >= 35):
            self.last_mention_reply = now_ts
            self.loop.create_task(self.reply_to_mention(message.author.name, text))

        if self.is_leader and author not in {a["nick"].lower() for a in load_accounts()}:
            _sig = f"{author}:{text}"
            if _sync_read_write(lambda d: False if d.get("last_chat_sig") == _sig and time.time() - d.get("last_chat_ts", 0) < 3.0 else (d.update({"last_chat_sig": _sig, "last_chat_ts": time.time()}) or True)):
                print(f"\033[90m[{now_str()}]\033[0m {color_nick(message.author.name)}: {text}", flush=True)

    def _is_emote_token(self, tok: str) -> bool:
        t = tok.strip(".,!?()[]{}:;\"'")
        if not t:
            return False
        if t.lower() in EMOTE_MAP:
            return True
        if any(ch.isdigit() for ch in t):
            return True
        if len(t) >= 4 and any(ch.isupper() for ch in t[1:]):
            letters = [c for c in t if c.isalpha()]
            if letters and all(c.isupper() for c in letters):
                return False  # чистый капс — крик, не эмодзи
            return True
        return False

    def _content_tokens(self, body: str) -> list[str]:
        toks = [t.strip(".,!?()[]{}:;\"'") for t in body.split()]
        out = []
        for t in toks:
            if not t:
                continue
            if t.startswith("@"):
                continue
            if len(t) < 3:
                continue
            _stop_all = STOP_WORDS | set(self._overrides.get("stop_words_extra") or [])
            if t.lower() in _stop_all:
                continue
            if self._is_emote_token(t):
                continue
            if t.isdigit():
                continue
            out.append(t)
        return out

    def _is_direct_shadowbanned(self) -> bool:
        if _ACTIVE_PROXY is not None:
            return False
        ts = _sync_read_write(lambda d: d.get("direct_shadowbanned_ts", 0.0))
        return bool(ts) and (time.time() - ts < 7200)

    def _report_delivery(self, delivered: bool, had_notice: bool):
        def _upd(d):
            newly = False
            if _ACTIVE_PROXY is None:
                if delivered and not had_notice:
                    d["direct_shadow_fail"] = 0
                    d["direct_shadowbanned_ts"] = 0.0
                elif not delivered and not had_notice:
                    c = int(d.get("direct_shadow_fail", 0)) + 1
                    d["direct_shadow_fail"] = c
                    if c >= 3 and not d.get("direct_shadowbanned_ts"):
                        d["direct_shadowbanned_ts"] = time.time()
                        newly = True
            return newly
        if _sync_read_write(_upd):
            print(f"[{now_str()}] [Прокси/Теневой бан] Direct IP помечен shadow-banned — боты без прокси молчат", flush=True)

    def _strip_ages(self, text: str) -> str:
        return re.sub(r"(?m)^\[\d+[см]\] ", "", text or "")

    _CYR_TO_LAT = str.maketrans({
        "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y",
        "х": "x", "к": "k", "м": "m", "т": "t", "в": "b", "н": "h",
        "А": "A", "Е": "E", "О": "O", "Р": "P", "С": "C", "У": "Y",
        "Х": "X", "К": "K", "М": "M", "Т": "T", "В": "B", "Н": "H",
    })

    def _fix_mixed_nick(self, reply: str) -> str:
        """В @nick заменяем кириллические омоглифы на латинские (Twitch-ники только латиница)."""
        def repl(m):
            nick = m.group(1)
            if re.search(r'[а-яёА-ЯЁ]', nick) and re.search(r'[a-zA-Z]', nick):
                return "@" + nick.translate(self._CYR_TO_LAT)
            return m.group(0)
        return re.sub(r'@([А-Яа-яЁёA-Za-z0-9_]+)', repl, reply)

    def _fact_has_viewer_nick(self, fact: str) -> bool:
        """True, если факт содержит ник зрителя (из lore_buffer или regulars)."""
        low = (fact or "").lower()
        viewer_nicks = set()
        for m in self.lore_buffer:
            if ":" in m:
                n = m.split(":", 1)[0].strip().lower()
                if n and n not in ALL_BOT_NICKS and n != TARGET_CHANNEL.lower():
                    viewer_nicks.add(n)
        for n in (self.memory.get("regulars") or {}).keys():
            if n and n.lower() not in ALL_BOT_NICKS and n.lower() != TARGET_CHANNEL.lower():
                viewer_nicks.add(n.lower())
        for n in viewer_nicks:
            if len(n) < 2:
                continue
            if re.search(r'(?<!\w)@?' + re.escape(n) + r'(?!\w)', low):
                return True
        return False

    def _fact_about_channel(self, fact: str) -> bool:
        """Факт должен упоминать стримера/канал (имя собственное из manual_lore или TARGET_CHANNEL).
        Голое слово «стрим» больше не считается достаточным — иначе в auto_lore
        лезут шутки зрителей вида «последний стрим был у Джона Леннона»."""
        low = (fact or "").lower()
        proper_names = {TARGET_CHANNEL.lower()}
        try:
            ml = " ".join(self.memory.get("manual_lore", []))
            for m in re.finditer(r"\b[А-ЯЁA-Z][а-яёa-z]{2,}\b", ml):
                w = m.group(0).lower()
                if w not in STOP_WORDS:
                    proper_names.add(w)
            # также streamer_names из per-channel overrides
            for n in (self._overrides.get("streamer_names") or []):
                if n:
                    proper_names.add(str(n).lower())
        except Exception:
            pass
        # 1) имя собственное (стример/канал) — достаточно
        for pn in proper_names:
            if pn and len(pn) >= 3 and pn in low:
                return True
        # 2) без имён собственных — допускаем только если факт явно про канал/стрим
        #    и НЕ выглядит как шутка про стороннее («стрим был у X»)
        if any(k in low for k in ("наш канал", "на канале", "стример", "на стриме")):
            # отсекаем «последний стрим ... у <кого-то>»
            if re.search(r"стрим[^.]{0,40}\bу\s+[а-яёa-z]", low):
                return False
            return True
        return False

    async def _send_chat(self, channel, text: str) -> float:
        """Отправка с локом и минимальным интервалом 2.5с (защита от Twitch rate limit)."""
        async with self._send_lock:
            gap = 2.5 - (time.time() - self._last_send_ts)
            if gap > 0:
                await asyncio.sleep(gap)
            ts = time.time()
            await channel.send(text[:200])
            self._last_send_ts = ts
            return ts

    def _postprocess_reply(self, reply: str) -> str:
        r = self._fix_mixed_nick(reply or "")
        r = self._fix_known_nick(r)
        r = re.sub(r'@\s+(\w+)', r'@\1', r)
        r = re.sub(r'^(@\w+)[,:;]\s+', r'\1 ', r)
        r = re.sub(r'\bчтото\b', 'что-то', r, flags=re.IGNORECASE)
        r = re.sub(r'\bчето\b', 'чё-то', r, flags=re.IGNORECASE)
        r = re.sub(r'\bкакто\b', 'как-то', r, flags=re.IGNORECASE)
        return r

    def _user_reply_allowed(self, user: str, window: float = 300.0, limit: int = 2) -> bool:
        u = (user or "").lower().strip()
        if not u:
            return True
        now = time.time()
        lst = [t for t in self._user_reply_ts.get(u, []) if now - t < window]
        self._user_reply_ts[u] = lst
        return len(lst) < limit

    def _mark_user_replied(self, user: str):
        u = (user or "").lower().strip()
        if not u:
            return
        self._user_reply_ts.setdefault(u, []).append(time.time())

    def _anchor_sig(self, msg: str) -> str:
        return (msg or "").strip().lower()[:140]

    def _get_shared_replies(self):
        try:
            return _sync_read_write(lambda d: list(d.get("recent_bot_replies_shared", [])))
        except Exception:
            return []

    def _add_shared_reply(self, nick: str, text: str):
        def _upd(d):
            arr = d.get("recent_bot_replies_shared") or []
            arr.append({"ts": time.time(), "nick": nick, "text": text})
            d["recent_bot_replies_shared"] = arr[-30:]
            return True
        try:
            _sync_read_write(_upd)
        except Exception:
            pass

    def _is_anchor_skipped(self, sig: str) -> bool:
        exp = self._skip_anchors.get(sig, 0)
        if exp > time.time():
            return True
        if exp:
            self._skip_anchors.pop(sig, None)
        return False

    def _skip_anchor(self, sig: str, ttl: float = 120.0):
        if sig:
            self._skip_anchors[sig] = time.time() + ttl
            if DEBUG_CONTEXT:
                print(f"\033[90m[{now_str()}]\033[0m \033[90m[{self.nick}] _skip_anchor: {sig[:60]!r} (ttl={ttl}) → всего в skip: {len(self._skip_anchors)}\033[0m", flush=True)

    def _release_anchor(self, sig: str):
        """Снимаем резервацию, если владелец — этот бот."""
        if not sig:
            return
        my_nick = (self.nick or self.acc["nick"]).lower()
        def _upd(d):
            ar = d.get("anchor_reserved") or {}
            cur = ar.get(sig)
            if isinstance(cur, (list, tuple)) and len(cur) >= 2:
                if str(cur[1]).lower() == my_nick:
                    ar.pop(sig, None)
                    d["anchor_reserved"] = ar
                    return True
            return False
        try:
            _sync_read_write(_upd)
        except Exception:
            pass

    def _reserve_anchor(self, sig: str, ttl: float = 45.0) -> bool:
        """True, если якорь свободен ИЛИ зарезервирован мной. False — занят другим ботом."""
        if not sig:
            return True
        my_nick = (self.nick or self.acc["nick"]).lower()
        def _upd(d):
            now_t = time.time()
            raw = d.get("anchor_reserved") or {}
            ar = {}
            for k, v in raw.items():
                if isinstance(v, (list, tuple)) and len(v) >= 2:
                    ar[k] = [float(v[0]), str(v[1])]
                elif isinstance(v, (int, float)):
                    ar[k] = [float(v), ""]
            ar = {k: v for k, v in ar.items() if v[0] > now_t}
            cur = ar.get(sig)
            if cur and cur[1] and cur[1] != my_nick:
                d["anchor_reserved"] = ar
                return False
            ar[sig] = [now_t + ttl, my_nick]
            d["anchor_reserved"] = ar
            return True
        try:
            return bool(_sync_read_write(_upd))
        except Exception:
            return True

    def _is_repeat_shared(self, text: str) -> bool:
        def _norm(t):
            t = re.sub(r"[^\w\sёЁ]", " ", (t or "").lower())
            return re.sub(r"\s+", " ", t).strip()
        def _toks(t):
            return {w for w in _norm(t).split() if len(w) >= 3 and w not in STOP_WORDS}
        nt = _norm(text)
        if not nt:
            return False
        tt = _toks(text)
        try:
            sh = self._get_shared_replies()
        except Exception:
            return False
        now_t = time.time()
        for item in reversed(sh[-12:]):
            if now_t - item.get("ts", 0) > 900:
                continue
            ot = _norm(item.get("text") or "")
            if ot and ot == nt:
                return True
            otoks = _toks(item.get("text") or "")
            if not tt or not otoks:
                continue
            inter = tt & otoks
            if len(inter) >= 3 and len(inter) / len(tt | otoks) >= 0.7:
                return True
        return False

    _CYR_TRANSLIT = str.maketrans({
        "а":"a","б":"b","в":"v","г":"g","д":"d","е":"e","ё":"e","ж":"zh","з":"z","и":"i",
        "й":"y","к":"k","л":"l","м":"m","н":"n","о":"o","п":"p","р":"r","с":"s","т":"t",
        "у":"u","ф":"f","х":"h","ц":"c","ч":"ch","ш":"sh","щ":"sch","ы":"y","э":"e","ю":"yu","я":"ya",
        "А":"A","Б":"B","В":"V","Г":"G","Д":"D","Е":"E","Ё":"E","Ж":"Zh","З":"Z","И":"I",
        "Й":"Y","К":"K","Л":"L","М":"M","Н":"N","О":"O","П":"P","Р":"R","С":"S","Т":"T",
        "У":"U","Ф":"F","Х":"H","Ц":"C","Ч":"Ch","Ш":"Sh","Щ":"Sch","Ы":"Y","Э":"E","Ю":"Yu","Я":"Ya"
    })

    def _fix_known_nick(self, reply: str) -> str:
        known = {}
        try:
            for line in list(self.chat_history)[-100:]:
                if ":" in line:
                    n = line.split(":", 1)[0].strip()
                    if n and n.lower() not in ALL_BOT_NICKS:
                        known.setdefault(n.lower(), n)
            for n in (self.memory.get("regulars") or {}).keys():
                if n and n.lower() not in ALL_BOT_NICKS:
                    known.setdefault(n.lower(), n)
        except Exception:
            pass
        if not known:
            return reply or ""
        def _repl(m):
            tok = m.group(1)
            low = tok.lower()
            if low in known:
                return "@" + known[low]
            tr = tok.translate(self._CYR_TRANSLIT).lower()
            if tr in known:
                return "@" + known[tr]
            return m.group(0)
        return re.sub(r"@([А-Яа-яЁёA-Za-z0-9_]+)", _repl, reply or "")

    def _validate_reply(self, reply: str) -> bool:
        """False если реплика не годна к отправке (мусор, утечка рассуждений, самоидентификация)."""
        r = (reply or "").strip()
        if len(r) < 2 or len(r) > 160:
            return False
        low = r.lower()
        for bad in ("я бот", "я ии", "я нейросеть", "я искусственный интеллект", "как ии",
                    "языковая модель", "i am a bot", "as an ai", "я — бот", "я — ии"):
            if bad in low:
                return False
        for leak in ("давайте ", "итак,", "итак ", "подумаем", "финальная реплика",
                     "output:", "response:", "assistant:"):
            if low.startswith(leak) or f" {leak}" in low:
                return False
        toks = [t.strip(".,!?()[]{}:;\"'") for t in r.split()]
        toks = [t for t in toks if t]
        if toks and all(t.lower() in EMOTE_MAP for t in toks):
            return True
        if not self._content_tokens(r):
            return False
        if not re.search(r"[а-яё]", low):
            return False
        # P89: вопросы-переспросы («а в чем?», «а почему?», «что именно?», «к чему это?») — отсекаем,
        # если после вопросительного слова нет содержательного уточнения.
        r_stripped = r.strip()
        low_strip = r_stripped.lower()
        bad_q_starts = ("а в чем", "а почему", "а как", "а что", "а где", "а когда", "а кто",
                        "что именно", "к чему", "к чему это", "а зачем", "а для чего",
                        "а во что", "а у тебя", "а у вас", "а у них")
        for pref in bad_q_starts:
            if low_strip == pref or low_strip == pref + "?" or low_strip.startswith(pref + "?"):
                return False
        # Если реплика — один короткий вопрос без конкретики (≤4 слов, есть «?» в конце)
        if r_stripped.endswith("?") and len(r_stripped.split()) <= 4:
            content = self._content_tokens(r_stripped)
            if len(content) <= 1:
                return False
        return True

    def pick_anchors_and_rhythm(self, fresh_msgs: list[str], n: int = 5) -> tuple[list[str], str]:
        candidates = [m for m in fresh_msgs[-8:] if ":" in m and m.split(":", 1)[0].strip().lower() not in ALL_BOT_NICKS]
        scored = []
        _pol_rx = re.compile(
            r"\b(blm|blacklivesmatter|прихватиз|олигарх\w*|власть|правительств\w*|войн\w*|санкц\w*|"
            r"мобилиз\w*|путин\w*|зеленск\w*|трамп\w*|байден\w*|навальн\w*|украин\w*|росси\w*|нато|nato|сво\b|спецоперац\w*)\b",
            re.IGNORECASE
        )
        for m0 in candidates:
            body = m0.split(":", 1)[1].strip()
            content = self._content_tokens(body)
            if not content:
                continue
            toks = [t for t in body.split() if t]
            emote_cnt = sum(1 for t in toks if self._is_emote_token(t))
            uniq = len(set(t.lower() for t in toks))
            rep_ratio = 1.0 - (uniq / max(1, len(toks)))
            sc = min(len(body), 60)
            if body.startswith("@"):
                sc -= 60
            if "?" in body:
                sc += 35
            if any(ch in body for ch in ["!", ")", "хах", "ахах", "lul", "kekw"]):
                sc += 20
            sc -= int(emote_cnt * 8)
            sc -= int(rep_ratio * 40)
            if len(content) == 1:
                sc -= 10
            if _pol_rx.search(body):
                continue
            if sc < 0:
                continue
            scored.append((sc, m0))
        scored.sort(key=lambda x: x[0], reverse=True)

        now_t = time.time()
        recent = {sig for ts, sig in self._recent_anchor_sigs if now_t - ts < 180.0}
        anchors = []
        for _sc, _m in scored:
            if self._anchor_sig(_m) in recent:
                continue
            anchors.append(_m)
            if len(anchors) >= n:
                break
        # fallback: если после фильтра пусто — вернём хотя бы топ-1
        if not anchors and scored:
            anchors = [scored[0][1]]

        r = random.random()
        if r < 0.25:
            rhythm = "Ритм сейчас: сверхкороткая живая реакция на 1-3 слова (как в быстром чате, без длинных объяснений)."
        elif r < 0.75:
            rhythm = "Ритм сейчас: обычная разговорная реплика на 4-8 слов, метко и по делу."
        else:
            rhythm = "Ритм сейчас: чуть более развёрнутая живая фраза (без вопроса) на 8-13 слов, метко и по делу."
        return anchors, rhythm

    def pick_anchor_and_rhythm(self, fresh_msgs: list[str]) -> tuple[str, str]:
        """Совместимость со старыми вызовами: возвращает топ-1."""
        anchors, rhythm = self.pick_anchors_and_rhythm(fresh_msgs, n=1)
        return (anchors[0] if anchors else ""), rhythm

    def extract_thought_and_reply(self, raw_text: str) -> str:
        # Извлекаем финальный ответ после внутреннего обдумывания [ОТВЕТ]
        if "[ОТВЕТ]" in raw_text:
            raw_text = raw_text.split("[ОТВЕТ]", 1)[1].strip()
        elif "ОТВЕТ:" in raw_text:
            raw_text = raw_text.split("ОТВЕТ:", 1)[1].strip()
        return raw_text.strip()

    def get_fresh_context(self) -> list[str]:
        now_ts = datetime.now().timestamp()
        fresh = [line for ts, line in self.chat_history if ts >= now_ts - MAX_MSG_AGE_SEC]
        if len(fresh) >= 4:
            return fresh
        # Если чат медленный — берём последние 6 сообщений (не старше 25 минут), чтобы не терять нить
        recent = [line for ts, line in self.chat_history if ts >= now_ts - 360]
        return recent[-6:]

    def get_fresh_context_with_ts(self) -> list[tuple[float, str]]:
        now_ts = datetime.now().timestamp()
        fresh = [(ts, line) for ts, line in self.chat_history if ts >= now_ts - MAX_MSG_AGE_SEC]
        if len(fresh) >= 4:
            return fresh
        recent = [(ts, line) for ts, line in self.chat_history if ts >= now_ts - 360]
        return recent[-6:]

    _GENERIC_VIEWER = {"игривый", "игривая", "игривое", "саркастичный", "саркастичная",
                       "саркастическая", "энергичный", "энергичная", "эмоциональный", "эмоциональная",
                       "дружелюбный", "дружелюбная", "весёлый", "веселый", "позитивный", "позитивная",
                       "активный", "активная", "смешной", "добрый", "милый", "спокойный",
                       "повторяющийся", "реактивный", "лёгкий", "легкий", "ироничный", "юморной",
                       "поддерживающий", "поддерживающая", "чат", "чата", "чату", "чатом",
                       "общительный", "общительная", "разговорчивый", "разговорчивая"}

    def _ctx_has_bot(self, ctx: str) -> bool:
        low = (ctx or "").lower()
        return any(n and n in low for n in ALL_BOT_NICKS)

    def _clean_good_examples(self):
        ex = self.style_memory.get("good_examples", [])
        if not ex:
            return
        ex2 = [x for x in ex if not self._ctx_has_bot(x.get("context", ""))]
        if len(ex2) != len(ex):
            self.style_memory["good_examples"] = ex2
            try:
                save_bot_style(TARGET_CHANNEL, self.acc["nick"], self.style_memory)
            except Exception:
                pass

    def _lore_tokens(self, text: str) -> set:
        out = set()
        _stop_all = STOP_WORDS | set(self._overrides.get("stop_words_extra") or [])
        for w in re.findall(r"[а-яёa-z0-9_]{4,}", (text or "").lower()):
            if w not in _stop_all:
                out.add(w)
        return out

    def _fact_duplicate(self, fact: str) -> bool:
        def toks(t):
            return {w.lower() for w in re.findall(r"[а-яёa-z0-9_]{4,}", (t or "").lower()) if w.lower() not in STOP_WORDS}
        ft = toks(fact)
        if not ft:
            return False
        olds = list(self.memory.get("auto_lore") or []) + list(self.memory.get("manual_lore") or [])
        for old in olds:
            ot = toks(old)
            if ot and len(ft & ot) / max(1, min(len(ft), len(ot))) >= 0.6:
                return True
        return False

    def _lore_grounded(self, fact: str, chat_dump: str) -> bool:
        return len(self._lore_tokens(fact) & self._lore_tokens(chat_dump)) >= 2

    def _viewer_note_too_generic(self, note: str) -> bool:
        if not re.search(r'[а-яё]', (note or "").lower()):
            return True  # заметка без кириллицы (англ.) — отсечь
        toks = [t.strip(".,!?;:()\"'").lower() for t in note.split() if t.strip(".,!?;:()\"'")]
        if not toks:
            return True
        if len(toks[-1]) <= 2:
            return True
        # склейка слов (техническиориентировано) — токен без пробелов > 18 символов
        if any(len(t) > 18 for t in toks):
            return True
        # одно слово-прилагательное (пессимистичный) — не информативно
        if len(toks) == 1 and re.search(r'(ый|ий|ая|ое|ые|ые|ой|ый)$', toks[0]):
            return True
        gen = sum(1 for t in toks if t in self._GENERIC_VIEWER)
        return gen >= max(1, len(toks) - 1)

    def _viewer_note_dup(self, vn: dict, note: str) -> bool:
        nt = {w.lower() for w in re.findall(r"[а-яёa-z0-9_]{3,}", note) if w.lower() not in STOP_WORDS}
        if not nt:
            return True
        for v in list(vn.values())[-8:]:
            vt = {w.lower() for w in re.findall(r"[а-яёa-z0-9_]{3,}", v or "") if w.lower() not in STOP_WORDS}
            if not vt:
                continue
            if len(nt & vt) / max(1, min(len(nt), len(vt))) >= 0.6:
                return True
        return False

    async def extract_channel_lore(self):
        existing = self.memory.get("manual_lore", []) + self.memory.get("auto_lore", [])
        known_text = "\n".join(f"- {x}" for x in existing) if existing else "пока ничего"
        chat_dump = "\n".join(self.lore_buffer)
        prompt = (
            f"Уже известные факты о канале #{TARGET_CHANNEL} (НЕ пересказывай и не развивай их):\n{known_text}\n\n"
            f"Реальные сообщения зрителей из чата:\n{chat_dump}\n\n"
            "Задача: найди ОДИН конкретный реальный факт, локальный мем или тему стрима, которые ПРЯМО УПОМИНАЛИСЬ зрителями в сообщениях выше "
            "и которых ещё нет в списке известных фактов. Строго запрещено выдумывать или домысливать то, чего не было в чате. "
            "Не пиши обобщений вроде «в чате обсуждали…» или «зрители говорили…» — только конкретный факт (имя, событие, игра, мем) с теми же словами, что в чате. "
            "Напиши факт ОДНИМ очень коротким предложением (не длиннее 12-15 слов) по-русски. Не пиши сиюминутные мнения и шутки чата (кто на кого похож, кто что начал) — только устойчивые факты о стримере, канале, играх и мемах. Если в чате не было ничего нового и конкретного — ответь строго словом: НЕТ"
        )
        try:
            fact = await asyncio.to_thread(call_groq_with_fallback, [{"role": "user", "content": prompt}], 0.2, 0.0, 900)
            fact = fact.strip().strip("-•. ")
            low = fact.lower()
            if (fact and "нет" not in low[:6] and 10 < len(fact) < 140
                    and not low.startswith(("в чате", "чат ", "зрители", "зритель "))
                    and "обсуждали" not in low
                    and not self._fact_has_viewer_nick(fact)
                    and self._fact_about_channel(fact)
                    and not self._fact_duplicate(fact)
                    and self._lore_grounded(fact, chat_dump)):
                self.memory["auto_lore"] = (self.memory.get("auto_lore", []) + [fact])[-3:]
                auts = [m.split(":", 1)[0].strip().lower() for m in self.lore_buffer if ":" in m]
                if auts:
                    tv = Counter(auts).most_common(1)[0][0]
                    if tv not in ALL_BOT_NICKS:
                        vl = [m for m in self.lore_buffer if m.lower().startswith(tv + ":")][-4:]
                        if vl:
                            nr = await asyncio.to_thread(call_groq_with_fallback, [{"role": "user", "content": f"Опиши в 3-5 словах, что зритель {tv} обычно пишет или чем запоминается (темы, шутки, поведение; без общих прилагательных типа «игривый, саркастичный»). Одно короткое предложение, без кавычек. Если конкретики не видно — ответь: НЕТ\n\nЕго сообщения:\n" + "\n".join(vl)}], 0.3, 0.0, 70)
                            nc = (nr or "").strip().strip('"').strip("'").strip().strip(".")
                            bad_nc = (not nc or nc.lower().startswith(("нет", "неизвестно")) or len(nc) < 3 or len(nc) > 70
                                      or nc.endswith((",", ":", "-", "—")) or ":" in nc
                                      or self._viewer_note_too_generic(nc))
                            if not bad_nc:
                                vn = self.memory.setdefault("viewer_notes", {})
                                if not self._viewer_note_dup(vn, nc):
                                    vn[tv] = nc
                                    if len(vn) > 15: vn.pop(next(iter(vn)))
                vn2 = self.memory.get("viewer_notes") or {}
                if vn2:
                    for k in [k for k, v in list(vn2.items()) if (not v) or v.strip().endswith((",", ":")) or ":" in v or len(v.strip()) < 3]:
                        vn2.pop(k, None)
                save_memory(TARGET_CHANNEL, self.memory)
                print(f"\033[90m[{now_str()}]\033[0m \033[96m[Память #{TARGET_CHANNEL}] Новый факт: {fact}\033[0m", flush=True)
        except Exception:
            pass


    def build_system_prompt(self) -> str:
        top_words = [k for k, _ in Counter(self.memory["slang"]).most_common(12)]
        top_regs = [k for k, v in Counter(self.memory.get("regulars", {})).most_common(8) if v >= 5]
        v_notes = self.memory.get("viewer_notes", {})
        notes_s = ("; ".join(f"{k}: {v}" for k, v in list(v_notes.items())[-5:])) if v_notes else ""
        regs_hint = f" Знакомые зрители: [{notes_s}]." if notes_s else (f" Постоянные зрители: {', '.join(top_regs)}." if top_regs else "")
        if not self.is_leader:
            self.memory = load_memory(TARGET_CHANNEL)
        best_ex = self.style_memory.get("good_examples", [])[-2:]
        ex_hint = ""
        if best_ex:
            parts = []
            for x in best_ex:
                ctx = self._strip_ages(x.get("context") or "").replace("\n", " ")[:60]
                if ctx:
                    parts.append(f"на «{ctx}» → «{x['reply']}»")
                else:
                    parts.append(f"«{x['reply']}»")
            ex_hint = f" Примеры твоих удачных реакций (используй только как тон, не копируй дословно): {' | '.join(parts)}."
        slang_hint = f" Словечки чата: {', '.join(top_words)}." if top_words else ""

        ban_parts = list(self.recent_bot_replies)
        try:
            for it in reversed(self._get_shared_replies()):
                if time.time() - it.get("ts", 0) <= 1800:
                    t = it.get("text", "")
                    if t and t not in ban_parts:
                        ban_parts.append(t)
                if len(ban_parts) >= 20:
                    break
        except Exception:
            pass
        ban_repeats = ""
        if ban_parts:
            banned_list = " | ".join(ban_parts[:20])
            ban_repeats = f" Не повторяй свои и чужие прошлые фразы: [{banned_list}]."

        lore_items = self.memory.get("manual_lore", []) + self.memory.get("auto_lore", [])
        lore_hint = (
            f" Факты о стримере и канале: [{'; '.join(lore_items)}] — используй их ТОЛЬКО если разговор в чате сам зашёл про стримера, его имя или интересы, не притягивай их силой не по теме."
            if lore_items else ""
        )

        cat_hint = ""
        if self.current_category:
            if self.current_category.lower() == "just chatting":
                cat_hint = " Категория стрима: Just Chatting (общение) — поддерживай любые темы и шутки чата."
            else:
                cat_hint = f" Категория стрима: {self.current_category} — учитывай контекст этой игры, но свободно поддерживай общие шутки."
        title_hint = f" Название стрима: «{self.current_title[:100]}»." if getattr(self, "current_title", "") else ""

        role_hint = ""
        if getattr(self, "role_name", ""):
            rp = (getattr(self, "role_prompt", "") or "").strip()
            role_hint = f" Твоя манера/роль в чате: {self.role_name}." + (f" {rp[:180]}" if rp else "") + " Веди себя соответственно, но не объявляй роль вслух."

        my_nick_low = (self.nick or self.acc["nick"]).lower()
        others = sorted(n for n in ALL_BOT_NICKS if n != my_nick_low)
        others_hint = f" В чате также есть другие боты: {', '.join(others)}. Не считай их сообщения мнением зрителей и не опирайся на них как на факты." if others else ""
        identity = f" Твой ник в чате: {self.nick or self.acc['nick']}. Канал: #{TARGET_CHANNEL} (стример — владелец канала)."

        return (
            "Ты обычный живой зритель в чате на Twitch. Напиши ОДНУ короткую, грамотную и естественную реплику (до 80 символов) "
            "строго по теме самого интересного свежего сообщения в чате. "
            "Пиши простым разговорным русским языком (ники зрителей из чата пиши строго оригинальной латиницей без замены букв на русские), "
            "Стиль — как у обычного зрителя в чате: короткие реплики (2-6 слов), разговорные, можно с сокращениями (щас, норм, го, лол, имхо). "
            "Избегай «книжных» и «академических» оборотов: НЕ пиши «держим курс», «держим планку», «да уж», «что за план, шутка или реальность», «предновогодний итог», «квест на выживание», «а ты тоже в настроении?», «что за эпический провал». "
            "НЕ начинай реплики с «ну и X» (ну и план, ну и квест, ну и шоу, ну и прикол) — это калька с английского. "
            "НЕ заканчивай реплику оборотом «, держи K» или «, держи Kappa» — это штамп. "
            "Не пиши «лол» в каждом сообщении — можно, но не злоупотребляй. "
            "Стиль — как у обычного зрителя в чате: короткие реплики (2-6 слов), разговорные, можно с сокращениями (щас, норм, го, лол, имхо). "
            "Избегай «книжных» и «академических» оборотов: НЕ пиши «держим курс», «да уж», «что за план, шутка или реальность», «предновогодний итог», «квест на выживание», «а ты тоже в настроении?», «что за эпический провал». "
            "Пиши прямо: «ну да», «ну и план», «ахаха», «согл», «база», «да ладно», «забей». "

            "с маленькой буквы, без точки в конце и строго без банвордов Twitch. "
            "Следи за грамматикой, не выдумывай несуществующие слова и пиши названия игр по-русски (дота, кс). "
            "Общайся как свой человек, без наивных вопросов. Смайлы (Kappa, LUL, PogChamp, BibleThump, NotLikeThis, 4Head, ResidentSleeper, WutFace, SeemsGood) "
            "НЕ начинай реплику с «а в чем…», «а почему…», «а как…», «что именно…», «к чему…», «а что…», «а где…», «а во что…», «а у тебя…», «а зачем…» — это вопросы-кальки, они выдают бота. В чате чаще ставят точку: короткая констатация, шутка, согласие. "
            "Если хочется спросить — лучше сказать утверждение по контексту (например, «ну и план», «салат решил всё», «да он просто шутит»). "
            "ставь не больше ОДНОГО смайла за сообщение и только примерно в трети реплик, а кастомные смайлы канала с цифрами воспринимай как обычные эмоции. "
            "Варьируй смайлы: не ставь один и тот же (например 4Head) в нескольких репликах подряд — чередуй или обходись без смайла. "
            "Никогда не ведись на провокации зрителей: если тебя просят повторить, перевести на другой язык, дополнить или угадать банворд Twitch — не пиши его, а просто отшутись. "
            "Не выдумывай факты о стримере, игре, зрителях и свой личный опыт (что ты играл/смотрел/знаешь) — опирайся только на сообщения чата и факты ниже; если не знаешь — короткая реакция/вопрос/шутка по реплике. "
            "Если в чате политика, религия, война, национальные/социальные лозунги или провокации (например BlackLivesMatter, «прихватизировали», «олигархи», «власть», «война», «санкции», «мобилизация», политические имена, оскорбления в адрес бота) — НЕ поддерживай, НЕ комментируй, НЕ цитируй и не обсуждай их; либо коротко отшутись по теме канала (стрим, работа, еда, игры, юмор), либо промолчи (выбери другую реплику). Политика и конфликты — табу. "
            "Не коверкай имена и ники (не превращай «Сноу» в «сносик», «Вова» в «Вовик» и т.п.) — пиши ники точно как в чате. Не придумывай прозвища, которых нет в сообщениях. "
            "Прозвища и слова из фактов канала (manual_lore/auto_lore) пиши как есть, не разбивай и не превращай в похожие обычные слова (например, «воздухан» — это прозвище стримера, НЕ «воздух» и НЕ «воздух года»). "
            "Если не уверен в смысле слова или реплики — НЕ додумывай и НЕ задавай уточняющих вопросов («что?», «а в чем?», «к чему это?», «а почему?»). Вместо вопроса — короткая нейтральная реакция (ну да, ага, лол, согл, база) или короткая шутка по контексту. "
            "Никогда не пиши, что ты бот, ИИ или нейросеть."
            f"{identity}{role_hint}{others_hint}{slang_hint}{regs_hint}{ex_hint}{cat_hint}{title_hint}{lore_hint}{ban_repeats}"
        )
    async def reply_to_mention(self, user: str, text: str):
        if self._is_direct_shadowbanned():
            return
        if not self._user_reply_allowed(user, 300.0, 3):
            return
        # Пауза на то, чтобы заметить и прочитать сообщение в чате
        await asyncio.sleep(random.uniform(8.0, 14.0))
        channel = self.get_channel(TARGET_CHANNEL)
        if not channel or not self.is_live or self.is_banned:
            return
        context_text = "\n".join(self.get_fresh_context()[-8:])
        prompt = f"Свежий чат:\n{context_text}\n\nЗритель @{user} написал лично тебе: {text}\nОтветь ему по-человечески в тему (до 85 символов):"
        try:
            clean = await asyncio.to_thread(
                call_groq_with_fallback,
                [{"role": "system", "content": self.build_system_prompt()}, {"role": "user", "content": prompt}],
                0.65,
                0.50,
                120,
            )
            if clean:
                clean = self.extract_thought_and_reply(clean)
                clean = self._postprocess_reply(clean)
                # Эмуляция скорости печати (~8-12 символов в секунду)
                typing_delay = min(24.0, max(7.0, len(clean) * random.uniform(0.24, 0.36)))
                await asyncio.sleep(typing_delay)
                if not self.is_live or self.is_banned:
                    return

                clean = re.sub(rf"^@{re.escape(user)}[,:\s]*", "", clean, flags=re.IGNORECASE).strip()
                clean = re.sub(r",(\s+[A-Za-z0-9_]+)$", r"\1", " ".join(clean.split())).rstrip(",")
                if self._is_repeat_shared(clean):
                    if DEBUG_CONTEXT:
                        print(f"\033[90m[{now_str()}]\033[0m \033[93mБот ({self.nick}) Отбросил ответ @{user} (shared, post-sleep): {clean[:80]!r}\033[0m", flush=True)
                    return
                if not self._validate_reply(clean):
                    if DEBUG_CONTEXT:
                        print(f"\033[90m[{now_str()}]\033[0m \033[93mБот ({self.nick}) Отбросил ответ @{user}: {clean[:80]!r}\033[0m", flush=True)
                    return
                if self._is_repeat_shared(clean):
                    if DEBUG_CONTEXT:
                        print(f"\033[90m[{now_str()}]\033[0m \033[93mБот ({self.nick}) Отбросил ответ @{user} (shared): {clean[:80]!r}\033[0m", flush=True)
                    return
                reply = f"@{user} {clean}"
                if self._is_repeat_shared(reply):
                    if DEBUG_CONTEXT:
                        print(f"\033[90m[{now_str()}]\033[0m \033[93mБот ({self.nick}) Отбросил ответ @{user} (shared, post-sleep): {reply[:80]!r}\033[0m", flush=True)
                    return
                self._echo_event.clear()
                send_ts = await self._send_chat(channel, reply[:200])
                try:
                    await asyncio.wait_for(self._echo_event.wait(), timeout=3.0)
                    delivered = True
                except asyncio.TimeoutError:
                    delivered = False
                await asyncio.sleep(0.5)
                self._report_delivery(delivered, self.last_notice_ts >= send_ts)
                if not delivered:
                    notice_hint = f" NOTICE: {self.last_notice_reason}" if self.last_notice_ts >= send_ts else " (NOTICE не пришёл — теневой фильтр прокси/канала)"
                    print(f"\033[90m[{now_str()}]\033[0m \033[1;91mБот ({self.nick}) НЕ ДОСТАВЛЕНО @{user}:{notice_hint} | {reply}\033[0m", flush=True)
                elif self.last_notice_ts >= send_ts:
                    print(f"\033[90m[{now_str()}]\033[0m \033[1;91mБот ({self.nick}) Error ({self.last_notice_reason}): {reply}\033[0m", flush=True)
                else:
                    self.last_bot_message = reply
                    self.recent_bot_replies.append(clean)
                    try:
                        self._mark_user_replied(user)
                        self._add_shared_reply(self.nick or self.acc["nick"], reply)
                    except Exception:
                        pass
                    self.last_sent_record = (send_ts, context_text, reply)
                    self.total_sent += 1; self.last_own_post_ts = datetime.now().timestamp()
                    _n_sent, _cnt_sent = self.acc["nick"], self.total_sent
                    _sync_read_write(lambda d: d.setdefault("sent_counts", {}).update({_n_sent: _cnt_sent}))
                    GROUP_STATE['last_post_ts'] = datetime.now().timestamp()
                    GROUP_STATE['min_gap'] = random.randint(MIN_GAP_MIN, MIN_GAP_MAX)
                    print(f"\033[90m[{now_str()}]\033[0m \033[1;92m[{self.nick} @{TARGET_CHANNEL} | {self.role_name}] Ответ @{user}: {reply}\033[0m", flush=True)
        except Exception as e:
            print(f"\033[90m[{now_str()}]\033[0m \033[1;91mБот ({self.nick}) Error (ответ на упоминание): {e}\033[0m", flush=True)

    def get_chat_speed_and_delay(self) -> tuple[int, int]:
        now_ts = datetime.now().timestamp()
        msgs_last_min = sum(1 for ts, _ in self.chat_history if now_ts - ts <= 60)
        if FAST_MODE:
            return msgs_last_min, random.randint(15, 25)
        if msgs_last_min >= 15:
            return msgs_last_min, random.randint(70, 110)
        elif msgs_last_min >= 5:
            return msgs_last_min, random.randint(150, 220)
        return msgs_last_min, random.randint(270, 420)

    async def chatter_loop(self):
        await self.wait_for_ready()
        last_action_ts = datetime.now().timestamp()
        _, target_delay = self.get_chat_speed_and_delay()

        while self.is_live and not self.is_banned:
            await asyncio.sleep(5)
            try:
                _shared_chat_ts = _sync_read_write(lambda d: d.get("last_chat_ts", 0.0))
            except Exception:
                _shared_chat_ts = 0.0
            now_w = time.time()
            if (_shared_chat_ts and (now_w - _shared_chat_ts) < 90
                    and (now_w - self._last_msg_rx) > 150 and not self.is_banned):
                if now_w - self._stale_warned_ts > 60:
                    self._stale_warned_ts = now_w
                    print(f"[{now_str()}] [Связь] {self.nick}: не вижу чат {int(now_w - self._last_msg_rx)}с, хотя лидер получает. Закрываю соединение.", flush=True)
                _nk = (self.nick or self.acc["nick"]).lower()
                def _inc_stale(d):
                    m = d.setdefault("chat_stale", {})
                    m[_nk] = int(m.get(_nk, 0)) + 1
                    return m[_nk]
                _cnt = _sync_read_write(_inc_stale) or 0
                if _cnt >= 3:
                    print(f"[{now_str()}] [Связь] {self.nick}: 3 раза не вижу чат — помечаю мёртвым до botrestart (вероятно бан аккаунта).", flush=True)
                    self.is_banned = True
                    try:
                        _check_proc_leader(_nk, True)
                        if self.is_leader:
                            GROUP_STATE['leader_nick'] = ''
                    except Exception:
                        pass
                else:
                    self.is_live = False
                try:
                    self.loop.create_task(self.close())
                except Exception:
                    pass
                return
            if not self.is_live or self.is_banned:
                continue

            now_ts = datetime.now().timestamp()
            _sh_pause = _sync_read_write(lambda d: d.get("api_pause_until", 0.0))
            eff_api_pause = max(self.api_pause_until, GROUP_STATE['api_pause_until'], _sh_pause)
            if now_ts < max(self.timeout_until, eff_api_pause):
                if DEBUG_CONTEXT and now_ts - self.last_debug_pulse >= 60:
                    self.last_debug_pulse = now_ts
                    if now_ts < eff_api_pause:
                        rem = int(eff_api_pause - now_ts)
                    else:
                        rem = int(self.timeout_until - now_ts)
                        print(f"\033[90m[{now_str()}]    [Дебаг] КД {rem}с — временный мут\033[0m", flush=True)
                continue

            speed, dynamic_delay = self.get_chat_speed_and_delay()
            eff_delay = dynamic_delay if FAST_MODE else max(75, min(target_delay, dynamic_delay))
            if DEBUG_CONTEXT and self.is_leader and (now_ts - GROUP_STATE["last_summary_ts"] >= 180):
                GROUP_STATE["last_summary_ts"] = now_ts
                _sd = _sync_read_write(lambda d: dict(d))
                m_short = _sd.get("active_model", srv_mod.ACTIVE_MODEL).split("/")[-1]
                cat_s = self.current_category or "Без категории"
                _sc = _sd.get("sent_counts", {})
                st_list = ", ".join(f"{n[:10]}:{_sc.get(n, 0)}" for n in ["doni_love_bayanist", "chayoktt", "sosedtoch"])
                print(f"\033[90m[{now_str()}]\033[0m \033[94m=== #{TARGET_CHANNEL} | темп {speed}/мин | {m_short} | {st_list} ===\033[0m", flush=True)

            if now_ts - last_action_ts < eff_delay:
                if DEBUG_CONTEXT and now_ts - self.last_debug_pulse >= 60:
                    self.last_debug_pulse = now_ts
                    wl = max(0, int(eff_delay - (now_ts - last_action_ts)))
                    sn = (self.nick or self.acc["nick"])[:10]; m_short = srv_mod.ACTIVE_MODEL.split("/")[-1]; gap_rem = max(0, int(GROUP_STATE["min_gap"] - (now_ts - GROUP_STATE["last_post_ts"])))
                    gap_str = f" (эстафета {gap_rem}с)" if gap_rem > 0 else ""
                    if wl > 0:
                        print(f"\033[90m[{now_str()}] ~ {self.nick} @{TARGET_CHANNEL}: КД {wl}с{gap_str}\033[0m", flush=True)
                    elif gap_rem > 0:
                        print(f"\033[90m[{now_str()}] ~ {self.nick} @{TARGET_CHANNEL}: эстафета {gap_rem}с\033[0m", flush=True)
                continue

            fresh_with_ts = self.get_fresh_context_with_ts()
            fresh_msgs = [line for ts, line in fresh_with_ts]
            if self.new_messages_count < MIN_NEW_MSGS or len(fresh_msgs) < MIN_NEW_MSGS:
                if DEBUG_CONTEXT and now_ts - self.last_debug_pulse >= 60:
                    self.last_debug_pulse = now_ts
                    print(f"\033[90m[{now_str()}] [{self.nick or self.acc['nick']}|{self.role_name}] Жду чат ({self.new_messages_count}/{MIN_NEW_MSGS} репл)\033[0m", flush=True)
                _, target_delay = self.get_chat_speed_and_delay()
                continue

            channel = self.get_channel(TARGET_CHANNEL)
            if not channel:
                continue

            slice_with_ts = fresh_with_ts[-(10 if speed >= 15 else 8):]
            slice_msgs = [line for ts, line in slice_with_ts]
            now_ctx = datetime.now().timestamp()
            ctx_lines = []
            for ts, line in slice_with_ts:
                age = int(now_ctx - ts)
                age_s = f"{age}с" if age < 60 else f"{age//60}м"
                ctx_lines.append(f"[{age_s}] {line}")
            context_text = "\n".join(ctx_lines)

            # Требуем хотя бы одно свежее человеческое сообщение (≤90 c)
            now_check = datetime.now().timestamp()
            has_fresh_human = any(
                ts >= now_check - 90 and ":" in line and line.split(":", 1)[0].strip().lower() not in ALL_BOT_NICKS
                for ts, line in list(self.chat_history)[-8:]
            )
            if not has_fresh_human:
                continue

            # Собираем ники зрителей из последних 5 сообщений (кроме самого бота)
            bot_nick_low = (self.nick or "doni_love_bayanist").lower()
            recent_authors = []
            for line in slice_msgs[-5:]:
                if ": " in line:
                    author_name = line.split(": ", 1)[0].strip()
                    if author_name.lower() != bot_nick_low and author_name.lower() not in ALL_BOT_NICKS and author_name not in recent_authors:
                        recent_authors.append(author_name)

            _allowed_authors = [a for a in recent_authors if self._user_reply_allowed(a, 300.0, 1)]
            target_user = random.choice(_allowed_authors) if (_allowed_authors and random.random() < 0.30) else None
            anchor_msg = ""
            if target_user:
                prompt = (
                    f"Последние сообщения чата:\n{context_text}\n\n"
                    f"Обратись лично к зрителю @{target_user} (начни фразу с @{target_user}) и напиши ему "
                    "короткий осмысленный комментарий или лёгкий вопрос по его сообщению (до 85 символов):"
                )
            else:
                _slice_for_anchor = [m for m in slice_msgs if not self._is_anchor_skipped(self._anchor_sig(m))]
                _anchors_list, speech_rhythm = self.pick_anchors_and_rhythm(_slice_for_anchor, n=5)
                if not _anchors_list:
                    continue
                anchor_msg = ""
                _pool = list(_anchors_list[:5])
                # рандомизация: сначала случайный из топ-3, затем остальные
                if len(_pool) > 1:
                    _top = _pool[:3]
                    random.shuffle(_top)
                    _pool = _top + _pool[3:]
                for _cand in _pool:
                    if self._reserve_anchor(self._anchor_sig(_cand)):
                        anchor_msg = _cand
                        break
                    self._skip_anchor(self._anchor_sig(_cand), 300.0)
                    if DEBUG_CONTEXT:
                        print(f"\033[90m[{now_str()}]\033[0m \033[93mБот ({self.nick}) якорь занят — пробую следующий: {_cand[:60]!r}\033[0m", flush=True)
                if not anchor_msg:
                    if DEBUG_CONTEXT:
                        print(f"\033[90m[{now_str()}]\033[0m \033[93mБот ({self.nick}) все {len(_anchors_list)} якорей заняты — пропускаю\033[0m", flush=True)
                    continue
                prompt = (
                    f"Фон чата:\n{context_text}\n\n"
                    f"Главная реплика зрителя, за которую стоит зацепиться: {anchor_msg}\n"
                    f"{speech_rhythm}\n"
                    "Про себя оцени суть происходящего и напиши ТОЛЬКО саму финальную реплику в чат (без пояснений и тегов):"
                )

            if self._is_direct_shadowbanned():
                try:
                    self._release_anchor(self._anchor_sig(anchor_msg))
                except Exception:
                    pass
                await asyncio.sleep(20)
                continue

            def _try_book(d):
                if now_ts - d.get("last_post_ts", 0.0) < d.get("min_gap", 45):
                    return False
                d["last_post_ts"] = now_ts
                d["min_gap"] = random.randint(MIN_GAP_MIN, MIN_GAP_MAX)
                return True
            if not _sync_read_write(_try_book):
                try:
                    self._release_anchor(self._anchor_sig(anchor_msg))
                except Exception:
                    pass
                continue
            GROUP_STATE['last_post_ts'] = now_ts
            GROUP_STATE['min_gap'] = random.randint(MIN_GAP_MIN, MIN_GAP_MAX)
            try:
                def _try_lock_gen(d):
                    now_g = time.time()
                    if d.get("generating_until", 0.0) > now_g:
                        return False
                    d["generating_until"] = now_g + 25.0
                    return True
                if not _sync_read_write(_try_lock_gen):
                    continue
                reply = await asyncio.to_thread(
                    call_groq_with_fallback,
                    [{"role": "system", "content": self.build_system_prompt()}, {"role": "user", "content": prompt}],
                    0.60,
                    0.55,
                    120,
                )
                if reply:
                    reply = self.extract_thought_and_reply(reply)
                    reply = self._postprocess_reply(reply)
                    reply = re.sub(r"^(@\w+)[,:\s]+\1\b", r"\1", reply, flags=re.IGNORECASE)
                    reply = " ".join(reply.split())
                if reply and not self._validate_reply(reply):
                    if DEBUG_CONTEXT:
                        print(f"\033[90m[{now_str()}]\033[0m \033[93mБот ({self.nick}) Отбросил реплику: {reply[:80]!r}\033[0m", flush=True)
                    try:
                        self._release_anchor(self._anchor_sig(anchor_msg))
                    except Exception:
                        pass
                    reply = ""
                if reply and self._is_repeat_shared(reply):
                    if DEBUG_CONTEXT:
                        print(f"\033[90m[{now_str()}]\033[0m \033[93mБот ({self.nick}) Отбросил повтор (shared): {reply[:80]!r}\033[0m", flush=True)
                    try:
                        self._release_anchor(self._anchor_sig(anchor_msg))
                    except Exception:
                        pass
                    reply = ""
                if reply and reply.lower() not in [r.lower() for r in self.recent_bot_replies]:
                    await asyncio.sleep(random.uniform(3.5, 6.0) + min(15.0, len(reply) * random.uniform(0.20, 0.30)))
                    if not self.is_live or self.is_banned:
                        continue
                    # P76: повторная проверка shared перед самой отправкой (после typing delay)
                    if self._is_repeat_shared(reply):
                        if DEBUG_CONTEXT:
                            print(f"\033[90m[{now_str()}]\033[0m \033[93mБот ({self.nick}) Отбросил повтор (shared, post-sleep): {reply[:80]!r}\033[0m", flush=True)
                        try:
                            self._release_anchor(self._anchor_sig(anchor_msg))
                        except Exception:
                            pass
                        continue
                    self._echo_event.clear()
                    send_ts = await self._send_chat(channel, reply[:200])
                    try:
                        await asyncio.wait_for(self._echo_event.wait(), timeout=3.0)
                        delivered = True
                    except asyncio.TimeoutError:
                        delivered = False
                    await asyncio.sleep(0.5)
                    self._report_delivery(delivered, self.last_notice_ts >= send_ts)
                    if not delivered:
                        last_action_ts = datetime.now().timestamp()
                        notice_hint = f" NOTICE: {self.last_notice_reason}" if self.last_notice_ts >= send_ts else " (NOTICE не пришёл — теневой фильтр прокси/канала)"
                        print(f"\033[90m[{now_str()}]\033[0m \033[1;91mБот ({self.nick}) НЕ ДОСТАВЛЕНО:{notice_hint} | {reply}\033[0m", flush=True)
                    elif self.last_notice_ts >= send_ts:
                        last_action_ts = datetime.now().timestamp()
                        print(f"\033[90m[{now_str()}]\033[0m \033[1;91mБот ({self.nick}) Error ({self.last_notice_reason}): {reply}\033[0m", flush=True)
                    else:
                        self.last_bot_message = reply
                        self.recent_bot_replies.append(reply)
                        try:
                            if target_user:
                                self._mark_user_replied(target_user)
                            self._add_shared_reply(self.nick or self.acc["nick"], reply)
                            if anchor_msg:
                                self._recent_anchor_sigs.append((time.time(), self._anchor_sig(anchor_msg)))
                        except Exception:
                            pass
                        self.last_sent_record = (send_ts, self._strip_ages(context_text), reply)
                        GROUP_STATE['recent_phrases'].append(reply)
                        self.last_prompt_context = self._strip_ages(context_text)
                        self.last_sent_time = datetime.now()
                        self.saved_last_reply = False
                        self.new_messages_count = 0
                        self.total_sent += 1; self.last_own_post_ts = datetime.now().timestamp()
                        _n_sent, _cnt_sent = self.acc["nick"], self.total_sent
                        _sync_read_write(lambda d: d.setdefault("sent_counts", {}).update({_n_sent: _cnt_sent}))
                        GROUP_STATE['last_post_ts'] = datetime.now().timestamp()
                        GROUP_STATE['min_gap'] = random.randint(MIN_GAP_MIN, MIN_GAP_MAX)
                        last_action_ts = datetime.now().timestamp()
                        _, target_delay = self.get_chat_speed_and_delay()
                        print(f"\033[90m[{now_str()}]\033[0m \033[1;92m>> [{self.nick} @{TARGET_CHANNEL} | {self.role_name}]: {reply}\033[0m", flush=True)
            except Exception as e:
                last_action_ts = datetime.now().timestamp()
                err_txt = str(e)
                if "429" in err_txt or "rate limit" in err_txt.lower():
                    m_wait = re.search(r"try again in (?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?", err_txt)
                    wait_sec = 900
                    if m_wait and (m_wait.group(1) or m_wait.group(2)):
                        mins = int(m_wait.group(1) or 0)
                        secs = float(m_wait.group(2) or 0)
                        wait_sec = max(60, int(mins * 60 + secs) + 5)
                    self.api_pause_until = datetime.now().timestamp() + wait_sec
                    GROUP_STATE['api_pause_until'] = self.api_pause_until
                    _p_ts = self.api_pause_until
                    _sync_read_write(lambda d: d.update({"api_pause_until": max(d.get("api_pause_until", 0.0), _p_ts)}))
                    wake_time = datetime.fromtimestamp(self.api_pause_until).strftime("%H:%M:%S")
                    print(f"\033[90m[{now_str()}]\033[0m \033[93mБот ({self.nick}) Pause: квота Groq исчерпана, жду сброса до {wake_time}\033[0m", flush=True)
                else:
                    print(f"\033[90m[{now_str()}]\033[0m \033[1;91mБот ({self.nick}) Error (Groq API): {e}\033[0m", flush=True)

def _ignore_ws_cancel(loop, context):
    if isinstance(context.get("exception"), asyncio.CancelledError):
        return
    loop.default_exception_handler(context)

async def main():
    _acquire_bot_lock()
    asyncio.get_running_loop().set_exception_handler(_ignore_ws_cancel)
    active_bots = {}  # nick -> (bot_instance, asyncio_task)
    GROUP_STATE['active_map'] = active_bots
    banned_nicks = {}  # (channel, nick) -> True

    async with _OrigClientSession() as mon_session:
        _acc_session = None
        app_token = await get_app_access_token(mon_session)
        while True:
            try:
                _accs_tmp = load_accounts(); _idx_tmp = int(os.environ.get("BOT_SINGLE_INDEX", "0")); my_chk_n = _accs_tmp[_idx_tmp]["nick"].lower() if _idx_tmp < len(_accs_tmp) else ""
                _am_banned = bool(my_chk_n) and banned_nicks.get((TARGET_CHANNEL.lower(), my_chk_n), False)
                if _check_proc_leader(my_chk_n, _am_banned):
                    live, category, title = await get_stream_info(mon_session, app_token, TARGET_CHANNEL)
                    def _upd_live_state(d):
                        d.update({"is_live": live, "category": category, "title": title, "live_ts": time.time()})
                        if live:
                            d["was_offline"] = False
                            d["offline_wait_logged"] = False
                            d["offline_stopped_logged"] = False
                    _sync_read_write(_upd_live_state)
                else:
                    _sd_live = _sync_read_write(lambda d: dict(d))
                    if not _sd_live.get("live_ts", 0):
                        await asyncio.sleep(2.5)
                        _sd_live = _sync_read_write(lambda d: dict(d))
                    if time.time() - _sd_live.get("live_ts", 0) > OFFLINE_CHECK * 2:
                        live, category, title = await get_stream_info(mon_session, app_token, TARGET_CHANNEL)
                    else:
                        live = _sd_live.get("is_live", False)
                        category = _sd_live.get("category", "")
                        title = _sd_live.get("title", "")
            except PermissionError:
                app_token = await get_app_access_token(mon_session)
                live, category, title = await get_stream_info(mon_session, app_token, TARGET_CHANNEL)
            except Exception as e:
                print(f"[{now_str()}] [Ошибка проверки статуса]: {e}", flush=True)
                # Не считаем ошибку API оффлайном — берём последнее известное состояние
                _sd_fb = _sync_read_write(lambda d: dict(d))
                live = bool(_sd_fb.get("is_live", False))
                category = _sd_fb.get("category", "")
                title = _sd_fb.get("title", "")

            accounts = load_accounts()
            _s_idx = os.environ.get("BOT_SINGLE_INDEX")
            if _s_idx is not None and _s_idx.isdigit() and int(_s_idx) < len(accounts):
                accounts = [accounts[int(_s_idx)]]
            ALL_BOT_NICKS = {a["nick"].lower() for a in accounts}

            # Убираем ботов, которые получили бан в текущей сессии
            for nick in list(active_bots.keys()):
                b_obj, b_task = active_bots[nick]
                if b_obj.is_banned:
                    banned_nicks[(TARGET_CHANNEL.lower(), nick.lower())] = True
                    active_bots.pop(nick, None)
                    try:
                        _check_proc_leader(nick.lower(), True)
                    except Exception:
                        pass
                elif b_task.done():
                    print(f"[{now_str()}] [Монитор] Бот {nick} отключился, перезапускаю...", flush=True)
                    active_bots.pop(nick, None)

            if live:
                _activate_proxy_if_needed()
                if _acc_session is None or _acc_session.closed:
                    _acc_session = aiohttp.ClientSession()
                acc_sess = _acc_session
                ready_model = None
                for idx, acc in enumerate(accounts):
                    nick = acc["nick"]
                    if nick in active_bots or banned_nicks.get((TARGET_CHANNEL.lower(), nick.lower())):
                        continue
                    try:
                        fresh_tok = await refresh_account_token(acc_sess, acc)
                        acc["access_token"] = fresh_tok
                    except Exception as e:
                        print(f"[{now_str()}] [Токен {nick}] Ошибка обновления: {e}", flush=True)
                        continue

                    can_chat, reason = await check_can_chat_on_channel(acc_sess, app_token, fresh_tok, TARGET_CHANNEL)
                    if not can_chat:
                        print(f"[{now_str()}] [Пропуск {nick} -> #{TARGET_CHANNEL}] {reason}", flush=True)
                        continue

                    if ready_model is None:
                        ready_model = await asyncio.to_thread(check_initial_groq_model)
                    is_leader = _check_proc_leader(acc["nick"].lower(), False)
                    b_obj = ContextChatBot(acc, is_leader=is_leader)
                    b_obj.current_category = category
                    b_obj.current_title = title
                    b_obj.is_live = True
                    b_task = asyncio.create_task(b_obj.start())
                    active_bots[nick] = (b_obj, b_task)
                    role_tag = f"{acc.get('role')}" if is_leader else acc.get("role")
                    await asyncio.sleep(random.uniform(3.0, 7.0))

                for nick, (b_obj, _) in active_bots.items():
                    if category and category != b_obj.current_category:
                        b_obj.current_category = category
                    if title and title != getattr(b_obj, "current_title", ""):
                        b_obj.current_title = title

                next_check = (datetime.now() + timedelta(seconds=ONLINE_CHECK)).strftime("%H:%M:%S")
                summary = ", ".join(f"{n}(отпр:{b.total_sent})" for n, (b, _) in active_bots.items()) or "нет активных (все в бане или нет прав)"
                my_acc_n = accounts[0]["nick"].lower() if accounts else ""
                if _check_proc_leader(my_acc_n, bool(banned_nicks)):
                    pass
            else:
                if _acc_session is not None and not _acc_session.closed:
                    await _acc_session.close()
                    _acc_session = None
                _accs_o = load_accounts(); _idx_o = int(os.environ.get("BOT_SINGLE_INDEX", "0"))
                _my_o = _accs_o[_idx_o]["nick"].lower() if _idx_o < len(_accs_o) else ""
                _my_off_banned = bool(_my_o) and banned_nicks.get((TARGET_CHANNEL.lower(), _my_o), False)
                _am_lead_off = _check_proc_leader(_my_o, _my_off_banned)
                if _am_lead_off:
                    def _offline_wait_once(d):
                        if not d.get("offline_wait_logged", False):
                            d["offline_wait_logged"] = True
                            return True
                        return False
                    if _sync_read_write(_offline_wait_once):
                        print(f"\033[90m[{now_str()}]\033[0m [Монитор] #{TARGET_CHANNEL} ОФФЛАЙН. Тихое ожидание эфира (проверка каждые {OFFLINE_CHECK}с)...", flush=True)
                if active_bots:
                    for nick, (b_obj, b_task) in list(active_bots.items()):
                        if b_obj.is_leader:
                            save_memory(TARGET_CHANNEL, b_obj.memory)
                        save_bot_style(TARGET_CHANNEL, nick, b_obj.style_memory)
                        b_obj.is_live = False
                        asyncio.create_task(b_obj.close())
                        b_task.cancel()
                    active_bots.clear()
                    def _offline_stop_once(d):
                        if not d.get("offline_stopped_logged", False):
                            d["offline_stopped_logged"] = True
                            return True
                        return False
                    if _sync_read_write(_offline_stop_once):
                        print(f"\033[90m[{now_str()}]\033[0m [Монитор] #{TARGET_CHANNEL} ОФФЛАЙН. Боты остановлены.", flush=True)
                next_check = (datetime.now() + timedelta(seconds=OFFLINE_CHECK)).strftime("%H:%M:%S")

            my_n = accounts[0]["nick"] if accounts else ""
            _my_banned = bool(my_n) and banned_nicks.get((TARGET_CHANNEL.lower(), my_n.lower()), False)
            is_act = bool(live and active_bots and not _my_banned)
            cur_sent = active_bots[my_n][0].total_sent if my_n in active_bots else 0
            all_st = _update_and_get_all_statuses(my_n, cur_sent, is_act)
            if live and _check_proc_leader(my_n, _my_banned):
                pass
            await asyncio.sleep(ONLINE_CHECK if live else OFFLINE_CHECK)

if __name__ == "__main__":
    asyncio.run(main())
