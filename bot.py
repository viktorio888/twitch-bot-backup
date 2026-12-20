import asyncio
import json
import os
import random
import re
from collections import Counter, deque
from datetime import datetime, timedelta
import aiohttp
from twitchio.ext import commands
from openai import OpenAI

with open("/root/twitch-chatter/secrets.json", "r", encoding="utf-8") as _f:
    _SEC = json.load(_f)
APP_CLIENT_ID = _SEC["app_client_id"]
APP_CLIENT_SECRET = _SEC["app_client_secret"]
GROQ_API_KEY = _SEC["groq_api_key"]
CHAT_TOKEN_CLIENT_ID = APP_CLIENT_ID
TARGET_CHANNEL = "welderb"

TOKENS_FILE = "/root/twitch-chatter/tokens.json"
MEMORY_FILE = f"/root/twitch-chatter/memory_{TARGET_CHANNEL.lower()}.json"

OFFLINE_CHECK = 300
ONLINE_CHECK = 600
MIN_DELAY = 60
MAX_DELAY = 120
CONTEXT_SIZE = 12
MIN_NEW_MSGS = 3
MAX_MSG_AGE_SEC = 240

ai_client = OpenAI(
    api_key=GROQ_API_KEY,
    base_url="https://" + "api." + "groq.com" + "/openai/v1",
)

STOP_WORDS = {
    "что", "как", "это", "все", "там", "тут", "уже", "еще", "или", "для",
    "просто", "вообще", "очень", "когда", "если", "меня", "тебя", "него",
    "было", "будет", "есть", "надо", "можно", "давай", "привет", "всем",
    "так", "нет", "вот", "ему", "нас", "куда", "может", "какие", "только",
    "той", "каждом", "перед", "мне", "весь", "зачем", "бота", "бот", "самообучаемого"
}

EMOTE_MAP = {
    "kappa": "Kappa", "kappapride": "KappaPride", "keepo": "Keepo",
    "lul": "LUL", "kekw": "LUL", "omegalul": "LUL", "lulw": "LUL",
    "pogchamp": "PogChamp", "pog": "PogChamp", "poggers": "PogChamp",
    "biblethump": "BibleThump", "notlikethis": "NotLikeThis", "4head": "4Head",
    "residentsleeper": "ResidentSleeper", "wutface": "WutFace", "seemsgood": "SeemsGood",
    "cmonbruh": "cmonBruh", "coolstorybob": "CoolStoryBob", "dansgame": "DansGame",
    "failfish": "FailFish", "heyguys": "HeyGuys", "kreygasm": "Kreygasm",
    "mrdestructoid": "MrDestructoid", "swiftrage": "SwiftRage", "trihard": "TriHard",
    "vohiyo": "VoHiYo", "smorc": "SMOrc", "babyrage": "BabyRage", "jebaited": "Jebaited"
}

GROQ_MODELS = [
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
]

LAST_USED_MODEL = GROQ_MODELS[0]

def call_groq_with_fallback(messages: list, temperature: float = 0.9, frequency_penalty: float = 0.5) -> str:
    global LAST_USED_MODEL
    last_err = None
    for model_name in GROQ_MODELS:
        try:
            response = ai_client.chat.completions.create(
                model=model_name,
                messages=messages,
                temperature=temperature,
                frequency_penalty=frequency_penalty,
                max_tokens=1024,
            )
            raw = response.choices[0].message.content or ""
            clean = raw.split("</" + "think>")[-1].strip().replace("\n", " ")
            if clean:
                LAST_USED_MODEL = model_name
                return fix_twitch_emotes(clean)
        except Exception as e:
            last_err = e
            if "429" in str(e) or "rate_limit" in str(e).lower():
                continue
            raise e
    raise last_err

def fix_twitch_emotes(text: str) -> str:
    text = re.sub(r"[^\w\s.,!?@:\-а-яА-ЯёЁa-zA-Z0-9_]", "", text)
    words = text.split()
    fixed = [
        EMOTE_MAP[w.lower()] if w.lower() in EMOTE_MAP
        else (w[0].upper() + w[1:] if re.match(r"^[a-zA-Z]", w) else w)
        for w in words
    ]
    return " ".join(fixed)

def now_str() -> str:
    return datetime.now().strftime("%H:%M:%S")

def load_tokens() -> dict:
    with open(TOKENS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)

def save_tokens(data: dict):
    with open(TOKENS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

async def ensure_valid_chat_token(session: aiohttp.ClientSession) -> str:
    tokens = load_tokens()
    access_token = tokens["access_token"]
    validate_url = "https://" + "id." + "twitch.tv" + "/oauth2/validate"
    async with session.get(validate_url, headers={"Authorization": f"OAuth {access_token}"}) as resp:
        if resp.status == 200:
            data = await resp.json()
            if data.get("expires_in", 0) > 86400:
                return f"oauth:{access_token}"

    print(f"[{now_str()}] [Токен] Обновляю chat access_token...", flush=True)
    token_url = "https://" + "id." + "twitch.tv" + "/oauth2/token"
    payload = {
        "grant_type": "refresh_token",
        "refresh_token": tokens["refresh_token"],
        "client_id": CHAT_TOKEN_CLIENT_ID,
        "client_secret": APP_CLIENT_SECRET,
    }
    async with session.post(token_url, data=payload) as resp:
        new_data = await resp.json()
        if "access_token" in new_data:
            tokens["access_token"] = new_data["access_token"]
            if "refresh_token" in new_data:
                tokens["refresh_token"] = new_data["refresh_token"]
            save_tokens(tokens)
            print(f"[{now_str()}] [Токен] Успешно обновлён!", flush=True)
            return f"oauth:{tokens['access_token']}"
        print(f"[{now_str()}] [Токен ОШИБКА]: {new_data}", flush=True)
        return f"oauth:{access_token}"

def load_memory() -> dict:
    if os.path.exists(MEMORY_FILE):
        try:
            with open(MEMORY_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"slang": {}, "good_examples": []}

def save_memory(mem: dict):
    mem["slang"] = dict(Counter(mem["slang"]).most_common(60))
    mem["good_examples"] = mem["good_examples"][-10:]
    with open(MEMORY_FILE, "w", encoding="utf-8") as f:
        json.dump(mem, f, ensure_ascii=False, indent=2)

async def get_app_access_token(session: aiohttp.ClientSession) -> str:
    url = "https://" + "id." + "twitch.tv" + "/oauth2/token"
    params = {
        "client_id": APP_CLIENT_ID,
        "client_secret": APP_CLIENT_SECRET,
        "grant_type": "client_credentials",
    }
    async with session.post(url, params=params) as resp:
        data = await resp.json()
        return data["access_token"]

async def check_follower_only_mode(session: aiohttp.ClientSession, app_token: str, channel_login: str) -> int:
    # Возвращает -1, если чат открыт для всех, или кол-во минут подписки (0 = любой фолловер)
    headers = {"Client-ID": APP_CLIENT_ID, "Authorization": f"Bearer {app_token}"}
    u_url = "https://" + "api." + "twitch.tv" + f"/helix/users?login={channel_login.lower()}"
    async with session.get(u_url, headers=headers) as resp:
        u_data = await resp.json()
        users = u_data.get("data", [])
        if not users:
            return -1
        broadcaster_id = users[0]["id"]

    c_url = "https://" + "api." + "twitch.tv" + f"/helix/chat/settings?broadcaster_id={broadcaster_id}"
    async with session.get(c_url, headers=headers) as resp:
        c_data = await resp.json()
        settings = c_data.get("data", [])
        if settings and settings[0].get("follower_mode"):
            return settings[0].get("follower_mode_duration") or 0
    return -1

async def is_channel_live(session: aiohttp.ClientSession, app_token: str, channel: str) -> bool:
    url = "https://" + "api." + "twitch.tv" + f"/helix/streams?user_login={channel.lower()}"
    headers = {"Client-ID": APP_CLIENT_ID, "Authorization": f"Bearer {app_token}"}
    async with session.get(url, headers=headers) as resp:
        if resp.status == 401:
            raise PermissionError("Token expired")
        data = await resp.json()
        return len(data.get("data", [])) > 0

class ContextChatBot(commands.Bot):
    def __init__(self, chat_token: str):
        super().__init__(token=chat_token, prefix="!", initial_channels=[TARGET_CHANNEL])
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
        self.follower_blocked = False
        self.timeout_until = 0.0
        self.last_mention_reply = 0.0
        self.memory = load_memory()
        self.msgs_since_save = 0

    async def event_ready(self):
        self.connected_at = datetime.now()
        print(
            f"[{now_str()}] [IRC] Подключен как {self.nick} к #{TARGET_CHANNEL} "
            f"(память: {len(self.memory['slang'])} слов, {len(self.memory['good_examples'])} примеров)",
            flush=True,
        )
        self.loop.create_task(self.chatter_loop())

    async def event_raw_notice(self, data: str, tags: dict):
        msg_id = tags.get("msg-id", "")
        if msg_id == "msg_banned":
            print(f"[{now_str()}] [БАН] Аккаунт забанен на #{TARGET_CHANNEL}! Останавливаюсь.", flush=True)
            self.is_banned = True
            save_memory(self.memory)
            await self.close()
        elif msg_id == "msg_timedout":
            print(f"[{now_str()}] [ТАЙМАУТ] Мут в чате #{TARGET_CHANNEL}. Пауза 10 минут.", flush=True)
            self.timeout_until = datetime.now().timestamp() + 600
        elif msg_id == "msg_followersonly":
            if not self.follower_blocked:
                print(f"[{now_str()}] [Режим фолловеров] Чат только для подписчиков! Поставьте Follow вручную на https://twitch.tv{TARGET_CHANNEL} — после этого бот продолжит писать.", flush=True)
            self.follower_blocked = True
        elif msg_id in ["msg_slowmode", "msg_verified_only"]:
            print(f"[{now_str()}] [Ограничение чата]: {msg_id}", flush=True)

    def learn_from_message(self, text: str):
        clean_for_slang = re.sub(r"@\w+", "", text)
        words = re.findall(r"[а-яА-ЯёЁa-zA-Z0-9_]{3,}", clean_for_slang)
        for w in words:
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
                print(f"[{now_str()}] [Обучение] Запомнил реплику: '{self.last_bot_message}'", flush=True)

        self.msgs_since_save += 1
        if self.msgs_since_save >= 5:
            save_memory(self.memory)
            self.msgs_since_save = 0

    async def event_message(self, message):
        if message.echo or not message.author:
            return
        author = message.author.name.lower()
        text = message.content.strip()
        if author in ["nightbot", "streamelements", "moobot", "wizebot"] or text.startswith("!"):
            return

        now_ts = datetime.now().timestamp()
        self.chat_history.append((now_ts, f"{message.author.name}: {text}"))
        self.new_messages_count += 1
        self.learn_from_message(text)

        bot_nick = (self.nick or "doni_love_bayanist").lower()
        if bot_nick in text.lower():
            if now_ts - self.last_mention_reply >= 15:
                self.last_mention_reply = now_ts
                self.loop.create_task(self.reply_to_mention(message.author.name, text))

        print(
            f"[{now_str()}] [Буфер: {len(self.chat_history)}/{CONTEXT_SIZE} | "
            f"Новых: {self.new_messages_count}/{MIN_NEW_MSGS}] {message.author.name}: {text}",
            flush=True,
        )

    def get_fresh_context(self) -> list[str]:
        cutoff = datetime.now().timestamp() - MAX_MSG_AGE_SEC
        return [line for ts, line in self.chat_history if ts >= cutoff]

    def build_system_prompt(self) -> str:
        top_words = [k for k, _ in Counter(self.memory["slang"]).most_common(12)]
        slang_hint = f"Слова из лексикона этого чата: {', '.join(top_words)}." if top_words else ""

        ban_repeats = ""
        if self.recent_bot_replies:
            banned_list = " | ".join(self.recent_bot_replies)
            ban_repeats = f"\nСТРОГО ЗАПРЕЩЕНО повторять или перефразировать твои прошлые сообщения: [{banned_list}]."

        return (
            "Ты обычный живой зритель в чате на Twitch. Прочитай свежие сообщения и отреагируй "
            "ОДНОЙ короткой репликой (до 85 символов) строго на САМЫЕ ПОСЛЕДНИЕ 2-3 сообщения чата. "
            "Правила: русский текст пиши с маленькой буквы и без точек в конце. Никогда не признавайся, что ты бот. "
            "Пиши разнообразно: не используй имя стримера в каждой фразе, ставь смайлы (ТОЛЬКО глобальные Twitch: "
            "Kappa, LUL, PogChamp, BibleThump, NotLikeThis, 4Head, ResidentSleeper, WutFace, SeemsGood, CoolStoryBob) "
            "только в 1 из 3 сообщений, в остальных пиши чисто текстом без смайлов. "
            f"{slang_hint}{ban_repeats}"
        )

    async def reply_to_mention(self, user: str, text: str):
        await asyncio.sleep(random.uniform(2.0, 4.0))
        channel = self.get_channel(TARGET_CHANNEL)
        if not channel or not self.is_live or self.is_banned:
            return
        fresh = self.get_fresh_context()
        context_text = "\n".join(fresh[-8:])
        prompt = f"Свежий чат:\n{context_text}\n\nЗритель @{user} написал лично тебе: {text}\nОтветь ему по теме (до 90 символов):"
        try:
            clean = await asyncio.to_thread(
                call_groq_with_fallback,
                [
                    {"role": "system", "content": self.build_system_prompt()},
                    {"role": "user", "content": prompt},
                ],
                0.9,
                0.4,
            )
            if clean:
                reply = f"@{user} {clean}"
                await channel.send(reply[:200])
                self.last_bot_message = reply
                self.recent_bot_replies.append(clean)
                self.total_sent += 1
                print(f"[{now_str()}] [ОТВЕТ НА УПОМИНАНИЕ #{self.total_sent} | {LAST_USED_MODEL}]: {reply}", flush=True)
        except Exception as e:
            print(f"[{now_str()}] [Ошибка ответа на упоминание]: {e}", flush=True)

    def get_chat_speed_and_delay(self) -> tuple[int, int]:
        now_ts = datetime.now().timestamp()
        msgs_last_min = sum(1 for ts, _ in self.chat_history if now_ts - ts <= 60)
        if msgs_last_min >= 15:
            return msgs_last_min, random.randint(55, 85)   # чат летит
        elif msgs_last_min >= 5:
            return msgs_last_min, random.randint(110, 160)   # средний темп
        else:
            return msgs_last_min, random.randint(180, 260) # редкий чат

    async def chatter_loop(self):
        await self.wait_for_ready()
        last_action_ts = datetime.now().timestamp()
        _, target_delay = self.get_chat_speed_and_delay()

        while self.is_live and not self.is_banned:
            await asyncio.sleep(5)
            if not self.is_live or self.is_banned:
                break
            if datetime.now().timestamp() < self.timeout_until or self.follower_blocked:
                continue

            now_ts = datetime.now().timestamp()
            speed, dynamic_delay = self.get_chat_speed_and_delay()
            # Если чат резко ускорился — сокращаем текущее ожидание
            effective_delay = min(target_delay, dynamic_delay)

            if now_ts - last_action_ts < effective_delay:
                continue

            fresh_msgs = self.get_fresh_context()
            if self.new_messages_count < MIN_NEW_MSGS or len(fresh_msgs) < MIN_NEW_MSGS:
                last_action_ts = now_ts
                _, target_delay = self.get_chat_speed_and_delay()
                print(
                    f"[{now_str()}] [Пропуск] Мало свежих сообщений ({len(fresh_msgs)}). "
                    f"Темп: {speed} сообщ/мин, следующая проверка через {target_delay} сек.",
                    flush=True,
                )
                continue

            channel = self.get_channel(TARGET_CHANNEL)
            if not channel:
                continue

            # При быстром чате берём только 8 самых свежих строк, при обычном — все 12
            slice_size = 8 if speed >= 15 else CONTEXT_SIZE
            context_text = "\n".join(fresh_msgs[-slice_size:])
            prompt = f"Последние сообщения чата (от старых к самым новым):\n{context_text}\n\nТвоя короткая реплика на самое последнее:"
            try:
                reply = await asyncio.to_thread(
                    call_groq_with_fallback,
                    [
                        {"role": "system", "content": self.build_system_prompt()},
                        {"role": "user", "content": prompt},
                    ],
                    0.95,
                    0.6,
                )

                if reply and reply.lower() not in [r.lower() for r in self.recent_bot_replies]:
                    await channel.send(reply[:200])
                    self.last_bot_message = reply
                    self.recent_bot_replies.append(reply)
                    self.last_prompt_context = context_text
                    self.last_sent_time = datetime.now()
                    self.saved_last_reply = False
                    self.new_messages_count = 0
                    self.total_sent += 1
                    last_action_ts = datetime.now().timestamp()
                    _, target_delay = self.get_chat_speed_and_delay()
                    print(
                        f"[{now_str()}] [ОТПРАВЛЕНО #{self.total_sent}] (темп {speed} сообщ/мин, след. пауза ~{target_delay}с): {reply}",
                        flush=True,
                    )
            except Exception as e:
                last_action_ts = datetime.now().timestamp()
                print(f"[{now_str()}] [Ошибка Groq/Отправки]: {e}", flush=True)

async def main():
    bot = None
    bot_task = None
    async with aiohttp.ClientSession() as session:
        app_token = await get_app_access_token(session)
        while True:
            try:
                live = await is_channel_live(session, app_token, TARGET_CHANNEL)
            except PermissionError:
                app_token = await get_app_access_token(session)
                live = await is_channel_live(session, app_token, TARGET_CHANNEL)
            except Exception as e:
                print(f"[{now_str()}] [Ошибка проверки статуса]: {e}", flush=True)
                live = False

            if live and bot is None:
                print(f"[{now_str()}] [Монитор] Канал {TARGET_CHANNEL} ОНЛАЙН! Запускаю бота...", flush=True)
                f_mins = await check_follower_only_mode(session, app_token, TARGET_CHANNEL)
                if f_mins >= 0:
                    print(f"[{now_str()}] [Чат] Включен режим ТОЛЬКО ДЛЯ ФОЛЛОВЕРОВ (от {f_mins} мин). Убедитесь, что аккаунт бота подписан на канал!", flush=True)
                else:
                    print(f"[{now_str()}] [Чат] Режим чата открытый (фоллоу не требуется).", flush=True)
                chat_token = await ensure_valid_chat_token(session)
                bot = ContextChatBot(chat_token)
                bot.is_live = True
                bot_task = asyncio.create_task(bot.start())
            elif not live and bot is not None:
                print(f"[{now_str()}] [Монитор] Канал {TARGET_CHANNEL} ОФФЛАЙН. Сохраняю память и отключаю бота...", flush=True)
                save_memory(bot.memory)
                bot.is_live = False
                await bot.close()
                if bot_task:
                    bot_task.cancel()
                bot = None
                bot_task = None
            else:
                if live and bot is not None:
                    await ensure_valid_chat_token(session)
                wait_sec = ONLINE_CHECK if live else OFFLINE_CHECK
                next_check = (datetime.now() + timedelta(seconds=wait_sec)).strftime("%H:%M:%S")
                status_text = (
                    f"ОНЛАЙН (в буфере: {len(bot.chat_history)}/{CONTEXT_SIZE}, новых: {bot.new_messages_count}, отправлено: {bot.total_sent})"
                    if (live and bot is not None) else "ОФФЛАЙН (ожидание)"
                )
                print(f"[{now_str()}] [Монитор] Статус {TARGET_CHANNEL}: {status_text}. Следующая проверка в {next_check}.", flush=True)
            await asyncio.sleep(ONLINE_CHECK if live else OFFLINE_CHECK)

if __name__ == "__main__":
    asyncio.run(main())
