import asyncio
import re
import subprocess
from collections import Counter
import aiohttp
from twitchio.ext import commands
from config import TARGET_CHANNEL, RX_MSG_ID
from services import load_memory, call_groq_with_fallback, ensure_valid_chat_token

NOTICE_MAP = {
    "msg_verified_only": "нужен подтверждённый телефон или почта в аккаунте Twitch",
    "msg_followersonly": "чат только для фолловеров (подпишитесь или подождите)",
    "msg_subsonly": "чат только для платных подписчиков (Sub-only)",
    "msg_emoteonly": "включен режим только смайлов",
    "msg_slowmode": "слишком часто (медленный режим)",
    "msg_duplicate": "дубликат сообщения (R9K/антиспам)",
    "msg_ratelimit": "превышен лимит сообщений за 30 секунд",
    "msg_banned": "аккаунт забанен на этом канале",
}

def get_recent_context() -> str:
    raw_log = subprocess.getoutput("sudo journalctl -u twitchbot -n 50 -o cat --no-pager")
    ansi_escape = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
    chat_lines = []
    for line in raw_log.splitlines():
        clean = ansi_escape.sub("", line)
        if "] " in clean and not clean.startswith("[") and "Бот (" not in clean:
            msg_part = clean.split("] ", 1)[-1]
            if ": " in msg_part and not msg_part.startswith("["):
                chat_lines.append(msg_part)
    recent = chat_lines[-8:] if chat_lines else ["user1: ну что там", "user2: жестко конечно"]
    return "\n".join(recent)

class OneShotTestBot(commands.Bot):
    def __init__(self, chat_token: str, reply_text: str):
        super().__init__(token=chat_token, prefix="!", initial_channels=[TARGET_CHANNEL])
        self.reply_text = reply_text
        self.error_reason = ""

    async def event_raw_notice(self, data: str):
        m = RX_MSG_ID.search(data)
        if m:
            code = m.group(1)
            if code not in ["room_mods", "msg_room_not_found"]:
                self.error_reason = NOTICE_MAP.get(code, code)

    async def event_ready(self):
        channel = self.get_channel(TARGET_CHANNEL)
        if channel:
            await channel.send(self.reply_text[:200])
            await asyncio.sleep(1.5)
            if self.error_reason:
                print(f"\033[1;91mБот ({self.nick}) Error ({self.error_reason}): {self.reply_text}\033[0m")
            else:
                print(f"\033[1;92mБот ({self.nick}) Send (тест в #{TARGET_CHANNEL}): {self.reply_text}\033[0m")
        await self.close()

async def run_test():
    context_text = get_recent_context()
    mem = load_memory(TARGET_CHANNEL)
    top_words = [k for k, _ in Counter(mem.get("slang", {})).most_common(12)]
    slang_hint = f"Слова из лексикона этого чата: {', '.join(top_words)}." if top_words else ""

    system_prompt = (
        "Ты обычный живой зритель в чате на Twitch. Прочитай свежие сообщения и отреагируй "
        "ОДНОЙ короткой репликой (до 85 символов) строго на САМЫЕ ПОСЛЕДНИЕ 2-3 сообщения чата. "
        "Правила: русский текст пиши с маленькой буквы и без точек в конце. Никогда не признавайся, что ты бот. "
        "Пиши разнообразно: не используй имя стримера в каждой фразе, ставь смайлы (ТОЛЬКО глобальные Twitch: "
        "Kappa, LUL, PogChamp, BibleThump, NotLikeThis, 4Head, ResidentSleeper, WutFace, SeemsGood, CoolStoryBob) "
        "только в 1 из 3 сообщений, в остальных пиши чисто текстом без смайлов. "
        f"{slang_hint}"
    )

    print(f"\033[90mКонтекст чата #{TARGET_CHANNEL}:\n{context_text}\033[0m\n")
    reply = call_groq_with_fallback(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"Последние сообщения чата:\n{context_text}\n\nТвоя короткая реплика на самое последнее:"},
        ],
        temperature=0.95,
        frequency_penalty=0.6,
    )

    async with aiohttp.ClientSession() as session:
        chat_token = await ensure_valid_chat_token(session)

    bot = OneShotTestBot(chat_token, reply)
    try:
        await bot.start()
    except Exception:
        pass

if __name__ == "__main__":
    asyncio.run(run_test())
