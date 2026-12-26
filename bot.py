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
    RX_MENTION, RX_WORDS, RX_MSG_ID, RX_URL
)
import services as srv_mod
from services import load_accounts, load_bot_style, save_bot_style, refresh_account_token
import aiohttp as _aiohttp_orig
from aiohttp_socks import ProxyConnector as _ProxyConnector
from proxy_manager import get_proxy_for_account, mark_proxy_bad, refresh_working_proxies

import urllib.request as _ur
_BOT_IDX = int(os.environ.get("BOT_SINGLE_INDEX", "0"))

def _pick_alive_proxy(start_idx: int) -> str | None:
    for offset in range(10):
        cand = get_proxy_for_account(start_idx + offset)
        if not cand:
            return None
        try:
            import socket
            hp = cand.replace("socks5://", "").split(":")
            with socket.create_connection((hp[0], int(hp[1])), timeout=2.0):
                return cand
        except Exception:
            mark_proxy_bad(cand)
    return None

_ACTIVE_PROXY = _pick_alive_proxy(_BOT_IDX)
if _ACTIVE_PROXY:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] [Proxy #{_BOT_IDX+1}] Назначен SOCKS5: {_ACTIVE_PROXY}", flush=True)
else:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] [Proxy #{_BOT_IDX+1}] Живых SOCKS5 нет — работаю напрямую с IP сервера", flush=True)

_OrigClientSession = _aiohttp_orig.ClientSession
def _proxied_session_factory(*args, **kwargs):
    if _ACTIVE_PROXY and "connector" not in kwargs:
        kwargs["connector"] = _ProxyConnector.from_url(_ACTIVE_PROXY, rdns=True)
    return _OrigClientSession(*args, **kwargs)

_aiohttp_orig.ClientSession = _proxied_session_factory

from services import (
    now_str, load_memory, save_memory, check_initial_groq_model,
    call_groq_with_fallback, ensure_valid_chat_token,
    get_app_access_token, get_stream_info, check_can_chat_on_channel
)

NICK_COLORS = ["\033[96m", "\033[94m", "\033[95m", "\033[93m", "\033[92m"]

def color_nick(name: str) -> str:
    c = NICK_COLORS[sum(ord(ch) for ch in name) % len(NICK_COLORS)]
    return f"{c}{name}\033[0m"

NOTICE_TRANSLATIONS = {
    "msg_verified_only": "нужен подтверждённый телефон или почта в аккаунте Twitch",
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
        self.acc = account
        if is_leader:
            GROUP_STATE['leader_nick'] = account['nick'].lower()
        self.is_leader = is_leader
        self.role_name = account.get("role", "joker")
        self.role_prompt = account.get("role_prompt", "")
        super().__init__(token=account["access_token"], prefix="!", initial_channels=[TARGET_CHANNEL])
        self.style_memory = load_bot_style(TARGET_CHANNEL, account["nick"])
        self.chat_history = deque(maxlen=CONTEXT_SIZE)
        self.recent_bot_replies = deque(maxlen=10)
        self.last_bot_message = ""
        self.last_prompt_context = ""
        self.last_sent_time = None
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
        self.msgs_since_save = 0
        self.last_sent_record = None  # (ts, context_str, reply_str)
        self.lore_buffer = deque(maxlen=50)
        self.msgs_since_lore = 0

    async def event_ready(self):
        if self.is_leader and self.memory.get("auto_lore"):
            self.memory["auto_lore"] = []
            save_memory(TARGET_CHANNEL, self.memory)
        self.connected_at = datetime.now()
        sn = (self.nick or self.acc["nick"])[:10]
        print(f"\033[90m[{now_str()}]\033[0m \033[96m+ {self.nick} ({self.role_name})\033[0m", flush=True)
        self.loop.create_task(self.chatter_loop())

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
        elif msg_id not in ["room_mods", "msg_room_not_found"]:
            human_reason = translate_notice(msg_id)
            self.last_notice_ts = datetime.now().timestamp()
            self.last_notice_reason = human_reason
            print(f"[{now_str()}] [Отказ Twitch {self.nick}]: {human_reason}", flush=True)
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
                    if not any(x.get("reply") == rep_str for x in ex):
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
                    if not any(ex.get("reply") == rep_str for ex in examples):
                        examples.append({"context": ctx_str, "reply": rep_str})
                        save_memory(TARGET_CHANNEL, self.memory)
                    self.last_sent_record = None
            else:
                self.last_sent_record = None
        clean_for_slang = RX_MENTION.sub("", RX_URL.sub("", text))
        for w in RX_WORDS.findall(clean_for_slang):
            w_low = w.lower()
            if w_low not in STOP_WORDS:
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
                self.memory["good_examples"].append({
                    "context": self.last_prompt_context[-250:],
                    "reply": self.last_bot_message,
                })
                self.saved_last_reply = True

        self.msgs_since_save += 1
        if self.msgs_since_save >= 40:
            save_memory(TARGET_CHANNEL, self.memory)
            self.msgs_since_save = 0
        self.last_sent_record = None  # (ts, context_str, reply_str)

    async def event_message(self, message):
        me = (self.nick or self.acc['nick']).lower()
        if not GROUP_STATE['leader_nick']:
            GROUP_STATE['leader_nick'] = me
        self.is_leader = _check_proc_leader(me, self.is_banned)
        if message.echo or not message.author:
            return
        author = message.author.name.lower()
        text = message.content.strip()
        if author in ["nightbot", "streamelements", "moobot", "wizebot"] or text.startswith("!"):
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
        if bot_nick in text.lower() and len(clean_no_nick) >= 3 and (now_ts - self.last_mention_reply >= 20):
            self.last_mention_reply = now_ts
            self.loop.create_task(self.reply_to_mention(message.author.name, text))

        if self.is_leader and author not in {a["nick"].lower() for a in load_accounts()}:
            print(f"\033[90m[{now_str()}]\033[0m {color_nick(message.author.name)}: {text}", flush=True)

    def pick_anchor_and_rhythm(self, fresh_msgs: list[str]) -> tuple[str, str]:
        # 1. Выбираем живую "якорную" реплику зрителя (приоритет вопросам и эмоциональным фразам)
        candidates = [m for m in fresh_msgs[-5:] if ":" in m]
        anchor = candidates[-1] if candidates else ""
        scored = []
        for m in candidates:
            body = m.split(":", 1)[1].strip()
            sc = len(body)
            if body.startswith("@"):
                sc -= 60
            if "?" in body:
                sc += 35
            if any(ch in body for ch in ["!", ")", "хах", "ахах", "lul", "kekw"]):
                sc += 20
            scored.append((sc, m))
        if scored:
            scored.sort(key=lambda x: x[0], reverse=True)
            anchor = scored[0][1]

        # 2. Живой ритм длины реплики (чередование коротких реакций и обычных фраз)
        r = random.random()
        if r < 0.25:
            rhythm = "Ритм сейчас: сверхкороткая живая реакция на 1-3 слова (как в быстром чате, без длинных объяснений)."
        elif r < 0.75:
            rhythm = "Ритм сейчас: обычная разговорная реплика на 4-8 слов, метко и по делу."
        else:
            rhythm = "Ритм сейчас: чуть более развёрнутая живая фраза или вопрос на 8-13 слов."
        return anchor, rhythm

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

    async def extract_channel_lore(self):
        existing = self.memory.get("manual_lore", []) + self.memory.get("auto_lore", [])
        known_text = "\n".join(f"- {x}" for x in existing) if existing else "пока ничего"
        chat_dump = "\n".join(self.lore_buffer)
        prompt = (
            f"Уже известные факты о канале #{TARGET_CHANNEL} (НЕ пересказывай и не развивай их):\n{known_text}\n\n"
            f"Реальные сообщения зрителей из чата:\n{chat_dump}\n\n"
            "Задача: найди ОДИН конкретный реальный факт, локальный мем или тему стрима, которые ПРЯМО УПОМИНАЛИСЬ зрителями в сообщениях выше "
            "и которых ещё нет в списке известных фактов. Строго запрещено выдумывать или домысливать то, чего не было в чате. "
            "Напиши факт ОДНИМ очень коротким предложением (не длиннее 12-15 слов) по-русски. Если в чате не было ничего нового и конкретного — ответь строго словом: НЕТ"
        )
        try:
            fact = await asyncio.to_thread(call_groq_with_fallback, [{"role": "user", "content": prompt}], 0.2, 0.0, 900)
            fact = fact.strip().strip("-•. ")
            if fact and "нет" not in fact.lower()[:6] and len(fact) > 10:
                self.memory["auto_lore"] = (self.memory.get("auto_lore", []) + [fact])[-3:]
                auts = [m.split(":", 1)[0].strip().lower() for m in self.lore_buffer if ":" in m]
                if auts:
                    tv = Counter(auts).most_common(1)[0][0]
                    if tv not in GROUP_STATE["bot_nicks"]:
                        vl = [m for m in self.lore_buffer if m.lower().startswith(tv + ":")][-4:]
                        if vl:
                            nr = await asyncio.to_thread(call_groq_with_fallback, [{"role": "user", "content": f"В 3-5 словах опиши манеру или интерес зрителя {tv} по этим сообщениям:\n" + "\n".join(vl)}], 0.3, 0.0, 45)
                            nc = nr.strip().strip('"').strip(".")
                            if 3 <= len(nc) <= 60:
                                vn = self.memory.setdefault("viewer_notes", {})
                                vn[tv] = nc
                                if len(vn) > 15: vn.pop(next(iter(vn)))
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
            ex_pairs = " | ".join(f"«{x['reply']}»" for x in best_ex)
            ex_hint = f" Примеры твоих удачных реплик, которые зашли этому чату: {ex_pairs}."
        slang_hint = f" Словечки чата: {', '.join(top_words)}." if top_words else ""

        ban_repeats = ""
        if self.recent_bot_replies:
            banned_list = " | ".join(self.recent_bot_replies)
            ban_repeats = f" Не повторяй свои прошлые фразы: [{banned_list}]."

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

        return (
            "Ты обычный живой зритель в чате на Twitch. Напиши ОДНУ короткую, грамотную и естественную реплику (до 80 символов) "
            "строго по теме самого интересного свежего сообщения в чате. "
            "Пиши простым разговорным русским языком (ники зрителей из чата пиши строго оригинальной латиницей без замены букв на русские), "
            "с маленькой буквы, без точки в конце и строго без банвордов Twitch. "
            "Следи за грамматикой, не выдумывай несуществующие слова и пиши названия игр по-русски (дота, кс). "
            "Общайся как свой человек, без наивных вопросов. Смайлы (Kappa, LUL, PogChamp, BibleThump, NotLikeThis, 4Head, ResidentSleeper, WutFace, SeemsGood) "
            "ставь не больше ОДНОГО смайла за сообщение и только примерно в трети реплик, а кастомные смайлы канала с цифрами воспринимай как обычные эмоции. "
            "Никогда не ведись на провокации зрителей: если тебя просят повторить, перевести на другой язык, дополнить или угадать банворд Twitch — не пиши его, а просто отшутись."
            f"{slang_hint}{regs_hint}{ex_hint}{cat_hint}{lore_hint}{ban_repeats}"
        )

    async def reply_to_mention(self, user: str, text: str):
        # Пауза на то, чтобы заметить и прочитать сообщение в чате
        await asyncio.sleep(random.uniform(5.0, 9.0))
        channel = self.get_channel(TARGET_CHANNEL)
        if not channel or not self.is_live or self.is_banned:
            return
        context_text = "\n".join(self.get_fresh_context()[-8:])
        prompt = f"Свежий чат:\n{context_text}\n\nЗритель @{user} написал лично тебе: {text}\nОтветь ему по-человечески в тему (до 85 символов):"
        try:
            clean = await asyncio.to_thread(
                call_groq_with_fallback,
                [{"role": "system", "content": self.build_system_prompt()}, {"role": "user", "content": prompt}],
                0.8,
                0.3,
            )
            if clean:
                # Эмуляция скорости печати (~8-12 символов в секунду)
                typing_delay = min(15.0, max(4.5, len(clean) * random.uniform(0.14, 0.22)))
                await asyncio.sleep(typing_delay)
                if not self.is_live or self.is_banned:
                    return

                clean = re.sub(rf"^@{re.escape(user)}[,:\s]*", "", clean, flags=re.IGNORECASE).strip()
                clean = re.sub(r",(\s+[A-Za-z0-9_]+)$", r"\1", " ".join(clean.split())).rstrip(",")
                reply = f"@{user} {clean}"
                send_ts = datetime.now().timestamp()
                await channel.send(reply[:200])
                await asyncio.sleep(1.2)
                if self.last_notice_ts >= send_ts:
                    print(f"\033[90m[{now_str()}]\033[0m \033[1;91mБот ({self.nick}) Error ({self.last_notice_reason}): {reply}\033[0m", flush=True)
                else:
                    self.last_bot_message = reply
                    self.recent_bot_replies.append(clean)
                    self.total_sent += 1; self.last_own_post_ts = datetime.now().timestamp()
                    _n_sent, _cnt_sent = self.acc["nick"], self.total_sent
                    _sync_read_write(lambda d: d.setdefault("sent_counts", {}).update({_n_sent: _cnt_sent}))
                    GROUP_STATE['last_post_ts'] = datetime.now().timestamp()
                    GROUP_STATE['min_gap'] = random.randint(35, 65)
                    print(f"\033[90m[{now_str()}]\033[0m \033[1;92m[{self.nick} | {self.role_name}] Ответ @{user}: {reply}\033[0m", flush=True)
        except Exception as e:
            print(f"\033[90m[{now_str()}]\033[0m \033[1;91mБот ({self.nick}) Error (ответ на упоминание): {e}\033[0m", flush=True)

    def get_chat_speed_and_delay(self) -> tuple[int, int]:
        return 10, random.randint(15, 25)  # FAST_TEST_MODE
        now_ts = datetime.now().timestamp()
        msgs_last_min = sum(1 for ts, _ in self.chat_history if now_ts - ts <= 60)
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
                        print(f"\033[90m[{now_str()}]    [Дебаг] КД {rem}с — пауза по лимитам Groq\033[0m", flush=True)
                    else:
                        rem = int(self.timeout_until - now_ts)
                        print(f"\033[90m[{now_str()}]    [Дебаг] КД {rem}с — временный мут\033[0m", flush=True)
                continue

            speed, dynamic_delay = self.get_chat_speed_and_delay()
            eff_delay = max(75, min(target_delay, dynamic_delay))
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
                    print(f"\033[90m[{now_str()}] ~ {self.nick}: КД {wl}с{gap_str}\033[0m", flush=True)
                continue

            fresh_msgs = self.get_fresh_context()
            if self.new_messages_count < 1 or len(fresh_msgs) < MIN_NEW_MSGS:
                if DEBUG_CONTEXT and now_ts - self.last_debug_pulse >= 60:
                    self.last_debug_pulse = now_ts
                    sn = (self.nick or self.acc["nick"])[:10]; m_short = srv_mod.ACTIVE_MODEL.split("/")[-1]
                    print(f"\033[90m[{now_str()}] [{sn}|{self.role_name}] Жду чат ({self.new_messages_count}/{MIN_NEW_MSGS} репл)\033[0m", flush=True)
                last_action_ts = now_ts
                _, target_delay = self.get_chat_speed_and_delay()
                continue

            def _try_book(d):
                if now_ts - d.get("last_post_ts", 0.0) < d.get("min_gap", 45):
                    return False
                d["last_post_ts"] = now_ts
                d["min_gap"] = 20
                return True
            if not _sync_read_write(_try_book):
                continue
            GROUP_STATE['last_post_ts'] = now_ts
            GROUP_STATE['min_gap'] = 20
            channel = self.get_channel(TARGET_CHANNEL)
            if not channel:
                continue

            slice_msgs = fresh_msgs[-(5 if speed >= 15 else 4):]
            context_text = "\n".join(slice_msgs)

            # Собираем ники зрителей из последних 5 сообщений (кроме самого бота)
            bot_nick_low = (self.nick or "doni_love_bayanist").lower()
            recent_authors = []
            for line in slice_msgs[-5:]:
                if ": " in line:
                    author_name = line.split(": ", 1)[0].strip()
                    if author_name.lower() != bot_nick_low and author_name.lower() not in GROUP_STATE['bot_nicks'] and author_name not in recent_authors:
                        recent_authors.append(author_name)

            if recent_authors and random.random() < 0.30:
                target_user = random.choice(recent_authors)
                prompt = (
                    f"Последние сообщения чата:\n{context_text}\n\n"
                    f"Обратись лично к зрителю @{target_user} (начни фразу с @{target_user}) и напиши ему "
                    "короткий осмысленный комментарий или лёгкий вопрос по его сообщению (до 85 символов):"
                )
            else:
                anchor_msg, speech_rhythm = self.pick_anchor_and_rhythm(slice_msgs)
                prompt = (
                    f"Фон чата:\n{context_text}\n\n"
                    f"Главная реплика зрителя, за которую стоит зацепиться: {anchor_msg}\n"
                    f"{speech_rhythm}\n"
                    "Про себя оцени суть происходящего и напиши ТОЛЬКО саму финальную реплику в чат (без пояснений и тегов):"
                )
            try:
                reply = await asyncio.to_thread(
                    call_groq_with_fallback,
                    [{"role": "system", "content": self.build_system_prompt()}, {"role": "user", "content": prompt}],
                    0.78,
                    0.2,
                )
                if reply:
                    reply = self.extract_thought_and_reply(reply)
                    reply = re.sub(r"^(@\w+)[,:\s]+\1\b", r"\1", reply, flags=re.IGNORECASE)
                    reply = " ".join(reply.split())
                if reply and reply.lower() not in [r.lower() for r in self.recent_bot_replies]:
                    await asyncio.sleep(random.uniform(3.5, 6.0) + min(15.0, len(reply) * random.uniform(0.20, 0.30)))
                    if not self.is_live or self.is_banned:
                        continue
                    send_ts = datetime.now().timestamp()
                    await channel.send(reply[:200])
                    await asyncio.sleep(1.2)
                    if self.last_notice_ts >= send_ts:
                        last_action_ts = datetime.now().timestamp()
                        print(f"\033[90m[{now_str()}]\033[0m \033[1;91mБот ({self.nick}) Error ({self.last_notice_reason}): {reply}\033[0m", flush=True)
                    else:
                        self.last_bot_message = reply
                        self.recent_bot_replies.append(reply)
                        GROUP_STATE['recent_phrases'].append(reply)
                        self.last_prompt_context = context_text
                        self.last_sent_time = datetime.now()
                        self.saved_last_reply = False
                        self.new_messages_count = 0
                        self.total_sent += 1; self.last_own_post_ts = datetime.now().timestamp()
                        _n_sent, _cnt_sent = self.acc["nick"], self.total_sent
                        _sync_read_write(lambda d: d.setdefault("sent_counts", {}).update({_n_sent: _cnt_sent}))
                        GROUP_STATE['last_post_ts'] = datetime.now().timestamp()
                        GROUP_STATE['min_gap'] = random.randint(35, 65)
                        last_action_ts = datetime.now().timestamp()
                        _, target_delay = self.get_chat_speed_and_delay()
                        print(f"\033[90m[{now_str()}]\033[0m \033[1;92m>> [{self.nick} | {self.role_name}]: {reply}\033[0m", flush=True)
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
    global _ACTIVE_PROXY
    asyncio.get_running_loop().set_exception_handler(_ignore_ws_cancel)
    active_bots = {}  # nick -> (bot_instance, asyncio_task)
    GROUP_STATE['active_map'] = active_bots
    banned_nicks = {}  # (channel, nick) -> True

    while True:
        try:
            async with aiohttp.ClientSession() as session:
                app_token = await get_app_access_token(session)
                break
        except Exception as _pe:
            if _ACTIVE_PROXY:
                mark_proxy_bad(_ACTIVE_PROXY)
                _ACTIVE_PROXY = _pick_alive_proxy(_BOT_IDX + 1)
                print(f"[{now_str()}] [Proxy #{_BOT_IDX+1}] Отвал прокси при старте, новый SOCKS5: {_ACTIVE_PROXY}", flush=True)
            await asyncio.sleep(2)
    async with aiohttp.ClientSession() as session:
        while True:
            try:
                _accs_tmp = load_accounts(); _idx_tmp = int(os.environ.get("BOT_SINGLE_INDEX", "0")); my_chk_n = _accs_tmp[_idx_tmp]["nick"].lower() if _idx_tmp < len(_accs_tmp) else ""
                if _check_proc_leader(my_chk_n, bool(banned_nicks)):
                    live, category, title = await get_stream_info(session, app_token, TARGET_CHANNEL)
                    _sync_read_write(lambda d: d.update({"is_live": live, "category": category, "title": title, "live_ts": time.time()}))
                else:
                    _sd_live = _sync_read_write(lambda d: dict(d))
                    if time.time() - _sd_live.get("live_ts", 0) > OFFLINE_CHECK * 2:
                        live, category, title = await get_stream_info(session, app_token, TARGET_CHANNEL)
                    else:
                        live = _sd_live.get("is_live", False)
                        category = _sd_live.get("category", "")
                        title = _sd_live.get("title", "")
            except PermissionError:
                app_token = await get_app_access_token(session)
                live, category, title = await get_stream_info(session, app_token, TARGET_CHANNEL)
            except Exception as e:
                print(f"[{now_str()}] [Ошибка проверки статуса]: {e}", flush=True)
            if _ACTIVE_PROXY:
                mark_proxy_bad(_ACTIVE_PROXY)
                await refresh_working_proxies(force=False)
                _ACTIVE_PROXY = _pick_alive_proxy(_BOT_IDX + 1)
                print(f"[{now_str()}] [Proxy #{_BOT_IDX+1}] Переключился на резервный SOCKS5: {_ACTIVE_PROXY}", flush=True)
                live, category, title = False, "", ""

            accounts = load_accounts()
            _s_idx = os.environ.get("BOT_SINGLE_INDEX")
            if _s_idx is not None and _s_idx.isdigit() and int(_s_idx) < len(accounts):
                accounts = [accounts[int(_s_idx)]]
            GROUP_STATE["bot_nicks"] = {a["nick"].lower() for a in accounts}

            # Убираем ботов, которые получили бан в текущей сессии
            for nick in list(active_bots.keys()):
                b_obj, b_task = active_bots[nick]
                if b_obj.is_banned:
                    banned_nicks[(TARGET_CHANNEL.lower(), nick.lower())] = True
                    active_bots.pop(nick, None)

            if live:
                ready_model = None
                for idx, acc in enumerate(accounts):
                    nick = acc["nick"]
                    if nick in active_bots or banned_nicks.get((TARGET_CHANNEL.lower(), nick.lower())):
                        continue
                    try:
                        fresh_tok = await refresh_account_token(session, acc)
                        acc["access_token"] = fresh_tok
                    except Exception as e:
                        print(f"[{now_str()}] [Токен {nick}] Ошибка обновления: {e}", flush=True)
                        continue

                    can_chat, reason = await check_can_chat_on_channel(session, app_token, fresh_tok, TARGET_CHANNEL)
                    if not can_chat:
                        print(f"[{now_str()}] [Пропуск {nick} -> #{TARGET_CHANNEL}] {reason}", flush=True)
                        continue

                    if ready_model is None:
                        ready_model = await asyncio.to_thread(check_initial_groq_model)
                    is_leader = (len(active_bots) == 0)
                    b_obj = ContextChatBot(acc, is_leader=is_leader)
                    b_obj.current_category = category
                    b_obj.is_live = True
                    b_task = asyncio.create_task(b_obj.start())
                    active_bots[nick] = (b_obj, b_task)
                    role_tag = f"{acc.get('role')}" if is_leader else acc.get("role")
                    await asyncio.sleep(random.uniform(3.0, 7.0))

                for nick, (b_obj, _) in active_bots.items():
                    if category and category != b_obj.current_category:
                        b_obj.current_category = category

                next_check = (datetime.now() + timedelta(seconds=ONLINE_CHECK)).strftime("%H:%M:%S")
                summary = ", ".join(f"{n}(отпр:{b.total_sent})" for n, (b, _) in active_bots.items()) or "нет активных (все в бане или нет прав)"
                my_acc_n = accounts[0]["nick"].lower() if accounts else ""
                if _check_proc_leader(my_acc_n, bool(banned_nicks)):
                    pass
            else:
                _accs_o = load_accounts(); _idx_o = int(os.environ.get("BOT_SINGLE_INDEX", "0"))
                _my_o = _accs_o[_idx_o]["nick"].lower() if _idx_o < len(_accs_o) else ""
                if _check_proc_leader(_my_o, bool(banned_nicks)):
                    def _once_off(d):
                        prev = d.get("was_offline", False)
                        d["was_offline"] = True
                        return not prev
                    if _sync_read_write(_once_off):
                        print(f"\033[90m[{now_str()}]\033[0m [Монитор] #{TARGET_CHANNEL} ОФФЛАЙН. Тихое ожидание эфира (проверка каждые {OFFLINE_CHECK}с)...", flush=True)
                if active_bots:
                    print(f"[{now_str()}] [Монитор] #{TARGET_CHANNEL} ОФФЛАЙН. Отключаю всех ботов ({len(active_bots)})...", flush=True)
                    for nick, (b_obj, b_task) in list(active_bots.items()):
                        if b_obj.is_leader:
                            save_memory(TARGET_CHANNEL, b_obj.memory)
                        save_bot_style(TARGET_CHANNEL, nick, b_obj.style_memory)
                        b_obj.is_live = False
                        asyncio.create_task(b_obj.close())
                        b_task.cancel()
                    active_bots.clear()
                next_check = (datetime.now() + timedelta(seconds=OFFLINE_CHECK)).strftime("%H:%M:%S")

            my_n = accounts[0]["nick"] if accounts else ""
            is_act = bool(live and active_bots and not banned_nicks)
            cur_sent = active_bots[my_n][0].total_sent if my_n in active_bots else 0
            all_st = _update_and_get_all_statuses(my_n, cur_sent, is_act)
            if live and _check_proc_leader(my_n, bool(banned_nicks)):
                pass
            await asyncio.sleep(ONLINE_CHECK if live else OFFLINE_CHECK)

if __name__ == "__main__":
    asyncio.run(main())