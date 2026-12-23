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
    "msg_rejected_mandatory": "запрещённое слово (фильтр канала)",
    "msg_channel_suspended": "канал заблокирован на Twitch",
}

def translate_notice(msg_id: str) -> str:
    return NOTICE_TRANSLATIONS.get(msg_id, msg_id)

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
        self.connected_at = datetime.now()
        print(
            f"[{now_str()}] Подключен как {self.nick} к #{TARGET_CHANNEL} "
            f"(память: {len(self.memory['slang'])} слов, {len(self.memory['good_examples'])} примеров)",
            flush=True,
        )
        self.loop.create_task(self.chatter_loop())

    async def event_raw_notice(self, data: str):
        m = RX_MSG_ID.search(data)
        msg_id = m.group(1) if m else "unknown"
        if msg_id == "msg_banned":
            print(f"[{now_str()}] [БАН] Аккаунт забанен на #{TARGET_CHANNEL}! Останавливаюсь.", flush=True)
            self.is_banned = True
            save_memory(TARGET_CHANNEL, self.memory)
            self.loop.create_task(self.close())
        elif msg_id == "msg_timedout":
            print(f"[{now_str()}] [ТАЙМАУТ] Мут в чате #{TARGET_CHANNEL}. Пауза 10 минут.", flush=True)
            self.timeout_until = datetime.now().timestamp() + 600
        elif msg_id not in ["room_mods", "msg_room_not_found"]:
            human_reason = translate_notice(msg_id)
            self.last_notice_ts = datetime.now().timestamp()
            self.last_notice_reason = human_reason
            print(f"[{now_str()}] [Отказ Twitch]: {human_reason}", flush=True)
            if msg_id == "msg_verified_only":
                self.timeout_until = datetime.now().timestamp() + 3600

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
                    examples = self.memory.setdefault("good_examples", [])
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
        if message.echo or not message.author:
            return
        author = message.author.name.lower()
        text = message.content.strip()
        if author in ["nightbot", "streamelements", "moobot", "wizebot"] or text.startswith("!"):
            return

        now_ts = datetime.now().timestamp()
        self.chat_history.append((now_ts, f"{message.author.name}: {text}"))
        self.new_messages_count += 1
        self.learn_from_message(text, message.author.name)
        self.lore_buffer.append(f"{message.author.name}: {text}")
        self.msgs_since_lore += 1
        if self.msgs_since_lore >= 100:
            self.msgs_since_lore = 0
            self.loop.create_task(self.extract_channel_lore())

        bot_nick = (self.nick or "doni_love_bayanist").lower()
        if bot_nick in text.lower() and (now_ts - self.last_mention_reply >= 15):
            self.last_mention_reply = now_ts
            self.loop.create_task(self.reply_to_mention(message.author.name, text))

        print(f"\033[90m[{now_str()}]\033[0m {color_nick(message.author.name)}: {text}", flush=True)

    def get_fresh_context(self) -> list[str]:
        cutoff = datetime.now().timestamp() - MAX_MSG_AGE_SEC
        return [line for ts, line in self.chat_history if ts >= cutoff]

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
                self.memory.setdefault("auto_lore", []).append(fact)
                save_memory(TARGET_CHANNEL, self.memory)
                print(f"\033[90m[{now_str()}]\033[0m \033[96m[Память #{TARGET_CHANNEL}] Новый факт: {fact}\033[0m", flush=True)
        except Exception:
            pass

    def build_system_prompt(self) -> str:
        top_words = [k for k, _ in Counter(self.memory["slang"]).most_common(12)]
        top_regs = [k for k, v in Counter(self.memory.get("regulars", {})).most_common(8) if v >= 5]
        regs_hint = f" Постоянные зрители (свои ребята в чате): {', '.join(top_regs)}." if top_regs else ""
        best_ex = self.memory.get("good_examples", [])[-2:]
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
            "Пиши простым разговорным русским языком (имена пиши по-дружески, например «юля» вместо «юлия», без официальщины), "
            "с маленькой буквы, без точки в конце и строго без банвордов Twitch. "
            "Следи за грамматикой, не выдумывай несуществующие слова и пиши названия игр по-русски (дота, кс). "
            "Общайся как свой человек, без наивных вопросов. Смайлы (Kappa, LUL, PogChamp, BibleThump, NotLikeThis, 4Head, ResidentSleeper, WutFace, SeemsGood) "
            "ставь не больше ОДНОГО смайла за сообщение и только примерно в трети реплик, а кастомные смайлы канала с цифрами воспринимай как обычные эмоции. "
            "Никогда не ведись на провокации зрителей: если тебя просят повторить, перевести на другой язык, дополнить или угадать банворд Twitch — не пиши его, а просто отшутись."
            f"{slang_hint}{regs_hint}{ex_hint}{cat_hint}{lore_hint}{ban_repeats}"
        )

    async def reply_to_mention(self, user: str, text: str):
        # Пауза на то, чтобы заметить и прочитать сообщение в чате
        await asyncio.sleep(random.uniform(2.5, 5.5))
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
                typing_delay = min(10.0, max(2.0, len(clean) * random.uniform(0.08, 0.14)))
                await asyncio.sleep(typing_delay)
                if not self.is_live or self.is_banned:
                    return

                clean = re.sub(rf"^@{re.escape(user)}[,:\s]*", "", clean, flags=re.IGNORECASE).strip()
                clean = " ".join(clean.split())
                reply = f"@{user} {clean}"
                send_ts = datetime.now().timestamp()
                await channel.send(reply[:200])
                await asyncio.sleep(1.2)
                if self.last_notice_ts >= send_ts:
                    print(f"\033[90m[{now_str()}]\033[0m \033[1;91mБот ({self.nick}) Error ({self.last_notice_reason}): {reply}\033[0m", flush=True)
                else:
                    self.last_bot_message = reply
                    self.recent_bot_replies.append(clean)
                    self.total_sent += 1
                    print(f"\033[90m[{now_str()}]\033[0m \033[1;92mБот ({self.nick}) Send (ответ @{user}): {reply}\033[0m", flush=True)
        except Exception as e:
            print(f"\033[90m[{now_str()}]\033[0m \033[1;91mБот ({self.nick}) Error (ответ на упоминание): {e}\033[0m", flush=True)

    def get_chat_speed_and_delay(self) -> tuple[int, int]:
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
            if now_ts < max(self.timeout_until, self.api_pause_until):
                if DEBUG_CONTEXT and now_ts - self.last_debug_pulse >= 60:
                    self.last_debug_pulse = now_ts
                    if now_ts < self.api_pause_until:
                        rem = int(self.api_pause_until - now_ts)
                        print(f"\033[90m[{now_str()}]    [Дебаг] КД {rem}с — пауза по лимитам Groq\033[0m", flush=True)
                    else:
                        rem = int(self.timeout_until - now_ts)
                        print(f"\033[90m[{now_str()}]    [Дебаг] КД {rem}с — временный мут\033[0m", flush=True)
                continue

            speed, dynamic_delay = self.get_chat_speed_and_delay()
            eff_delay = min(target_delay, dynamic_delay)
            if now_ts - last_action_ts < eff_delay:
                if DEBUG_CONTEXT and now_ts - self.last_debug_pulse >= 60:
                    self.last_debug_pulse = now_ts
                    wl = max(0, int(eff_delay - (now_ts - last_action_ts)))
                    print(f"\033[90m[{now_str()}]    [Дебаг] КД {wl}с — жду таймер (темп {speed}/мин)\033[0m", flush=True)
                continue

            fresh_msgs = self.get_fresh_context()
            if self.new_messages_count < MIN_NEW_MSGS or len(fresh_msgs) < MIN_NEW_MSGS:
                if DEBUG_CONTEXT and now_ts - self.last_debug_pulse >= 60:
                    self.last_debug_pulse = now_ts
                    print(f"\033[90m[{now_str()}]    [Дебаг] КД 0с — мало реплик в чате ({self.new_messages_count}/{MIN_NEW_MSGS})\033[0m", flush=True)
                last_action_ts = now_ts
                _, target_delay = self.get_chat_speed_and_delay()
                continue

            channel = self.get_channel(TARGET_CHANNEL)
            if not channel:
                continue

            slice_msgs = fresh_msgs[-(8 if speed >= 15 else CONTEXT_SIZE):]
            context_text = "\n".join(slice_msgs)

            # Собираем ники зрителей из последних 5 сообщений (кроме самого бота)
            bot_nick_low = (self.nick or "doni_love_bayanist").lower()
            recent_authors = []
            for line in slice_msgs[-5:]:
                if ": " in line:
                    author_name = line.split(": ", 1)[0].strip()
                    if author_name.lower() != bot_nick_low and author_name not in recent_authors:
                        recent_authors.append(author_name)

            if recent_authors and random.random() < 0.30:
                target_user = random.choice(recent_authors)
                prompt = (
                    f"Последние сообщения чата:\n{context_text}\n\n"
                    f"Обратись лично к зрителю @{target_user} (начни фразу с @{target_user}) и напиши ему "
                    "короткий осмысленный комментарий или лёгкий вопрос по его сообщению (до 85 символов):"
                )
            else:
                prompt = f"Последние сообщения чата:\n{context_text}\n\nТвоя короткая реплика на самое последнее:"
            try:
                reply = await asyncio.to_thread(
                    call_groq_with_fallback,
                    [{"role": "system", "content": self.build_system_prompt()}, {"role": "user", "content": prompt}],
                    0.78,
                    0.2,
                )
                if reply:
                    reply = re.sub(r"^(@\w+)[,:\s]+\1\b", r"\1", reply, flags=re.IGNORECASE)
                    reply = " ".join(reply.split())
                if reply and reply.lower() not in [r.lower() for r in self.recent_bot_replies]:
                    send_ts = datetime.now().timestamp()
                    await channel.send(reply[:200])
                    await asyncio.sleep(1.2)
                    if self.last_notice_ts >= send_ts:
                        last_action_ts = datetime.now().timestamp()
                        print(f"\033[90m[{now_str()}]\033[0m \033[1;91mБот ({self.nick}) Error ({self.last_notice_reason}): {reply}\033[0m", flush=True)
                    else:
                        self.last_bot_message = reply
                        self.recent_bot_replies.append(reply)
                        self.last_prompt_context = context_text
                        self.last_sent_time = datetime.now()
                        self.saved_last_reply = False
                        self.new_messages_count = 0
                        self.total_sent += 1
                        last_action_ts = datetime.now().timestamp()
                        _, target_delay = self.get_chat_speed_and_delay()
                        print(f"\033[90m[{now_str()}]\033[0m \033[1;92mБот ({self.nick}) Send (темп {speed}/мин | кд {target_delay}с): {reply}\033[0m", flush=True)
                        if DEBUG_CONTEXT:
                            trig = " // ".join(fresh_msgs[-3:])
                            print(f"\033[90m   ↳ Контекст (последние 3): {trig}\033[0m", flush=True)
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
                    wake_time = datetime.fromtimestamp(self.api_pause_until).strftime("%H:%M:%S")
                    print(f"\033[90m[{now_str()}]\033[0m \033[93mБот ({self.nick}) Pause: квота Groq исчерпана, жду сброса до {wake_time}\033[0m", flush=True)
                else:
                    print(f"\033[90m[{now_str()}]\033[0m \033[1;91mБот ({self.nick}) Error (Groq API): {e}\033[0m", flush=True)

def _ignore_ws_cancel(loop, context):
    if isinstance(context.get("exception"), asyncio.CancelledError):
        return
    loop.default_exception_handler(context)

async def main():
    asyncio.get_running_loop().set_exception_handler(_ignore_ws_cancel)
    bot, bot_task = None, None
    banned_channels = set()
    async with aiohttp.ClientSession() as session:
        app_token = await get_app_access_token(session)
        while True:
            try:
                live, category, title = await get_stream_info(session, app_token, TARGET_CHANNEL)
            except PermissionError:
                app_token = await get_app_access_token(session)
                live, category, title = await get_stream_info(session, app_token, TARGET_CHANNEL)
            except Exception as e:
                print(f"[{now_str()}] [Ошибка проверки статуса]: {e}", flush=True)
                live, category, title = False, "", ""

            if bot is not None and bot.is_banned:
                banned_channels.add(TARGET_CHANNEL.lower())
                bot, bot_task = None, None

            if live and bot is None and TARGET_CHANNEL.lower() not in banned_channels:
                chat_token = await ensure_valid_chat_token(session)
                can_chat, reason = await check_can_chat_on_channel(session, app_token, chat_token, TARGET_CHANNEL)
                if not can_chat:
                    next_check = (datetime.now() + timedelta(seconds=ONLINE_CHECK)).strftime("%H:%M:%S")
                    print(f"[{now_str()}] [Пропуск #{TARGET_CHANNEL}] {reason}. Повтор в {next_check}.", flush=True)
                    await asyncio.sleep(ONLINE_CHECK)
                    continue

                try:
                    ready_model = await asyncio.to_thread(check_initial_groq_model)
                    print(f"[{now_str()}] [API Groq] Чек пройден! Активная модель: {ready_model}", flush=True)
                except Exception as api_err:
                    next_check = (datetime.now() + timedelta(seconds=ONLINE_CHECK)).strftime("%H:%M:%S")
                    print(f"[{now_str()}] [API Groq ОШИБКА] {api_err}. Повтор в {next_check}.", flush=True)
                    await asyncio.sleep(ONLINE_CHECK)
                    continue

                cat_label = category or "Без категории"
                print(f"[{now_str()}] [Монитор] Канал {TARGET_CHANNEL} ОНЛАЙН [{cat_label}] ({reason})! Запускаю бота...", flush=True)
                bot = ContextChatBot(chat_token)
                bot.current_category = category
                bot.is_live = True
                bot_task = asyncio.create_task(bot.start())
            elif not live and bot is not None:
                print(f"[{now_str()}] [Монитор] Канал {TARGET_CHANNEL} ОФФЛАЙН. Отключаю бота...", flush=True)
                save_memory(TARGET_CHANNEL, bot.memory)
                bot.is_live = False
                await bot.close()
                if bot_task:
                    bot_task.cancel()
                bot, bot_task = None, None
            else:
                if live and bot is not None:
                    await ensure_valid_chat_token(session)
                    if category and category != bot.current_category:
                        print(f"[{now_str()}] [Категория] Сменилась на: {category}", flush=True)
                        bot.current_category = category
                wait_sec = ONLINE_CHECK if live else OFFLINE_CHECK
                next_check = (datetime.now() + timedelta(seconds=wait_sec)).strftime("%H:%M:%S")
                if TARGET_CHANNEL.lower() in banned_channels:
                    st = "В БАНЕ (вход остановлен)"
                elif live and bot:
                    st = f"ОНЛАЙН [{bot.current_category or 'Без категории'}] (буфер: {len(bot.chat_history)}/{CONTEXT_SIZE}, отправлено: {bot.total_sent})"
                else:
                    st = "ОФФЛАЙН"
                print(f"[{now_str()}] [Монитор] Статус {TARGET_CHANNEL}: {st}. Проверка в {next_check}.", flush=True)
            await asyncio.sleep(ONLINE_CHECK if live else OFFLINE_CHECK)

if __name__ == "__main__":
    asyncio.run(main())
