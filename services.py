import time
import re
import json
import os
from collections import Counter
from datetime import datetime
import aiohttp
from openai import OpenAI
from config import (
    APP_CLIENT_ID, APP_CLIENT_SECRET, CHAT_TOKEN_CLIENT_ID,
    GROQ_API_KEY, GROQ_MODELS, TOKENS_FILE,
    EMOTE_MAP, RX_NON_TEXT, RX_LATIN
)

ACTIVE_MODEL = GROQ_MODELS[0]
MODEL_COOLDOWNS = {}
COOLDOWN_SEC = 1800  # 30 минут отдыха для модели при 429

ai_client = OpenAI(
    api_key=GROQ_API_KEY,
    base_url="https://" + "api." + "groq.com" + "/openai/v1",
)

def now_str() -> str:
    return datetime.now().strftime("%H:%M:%S")

def get_memory_path(channel: str) -> str:
    d = f"/root/twitch-chatter/channels/{channel.lower()}"
    os.makedirs(d, exist_ok=True)
    return f"{d}/memory.json"

def load_memory(channel: str) -> dict:
    path = get_memory_path(channel)
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"slang": {}, "good_examples": [], "manual_lore": [], "auto_lore": []}

def save_memory(channel: str, mem: dict):
    mem["slang"] = dict(Counter(mem["slang"]).most_common(60))
    mem["good_examples"] = mem["good_examples"][-10:]
    mem["auto_lore"] = mem.get("auto_lore", [])[-15:]
    with open(get_memory_path(channel), "w", encoding="utf-8") as f:
        json.dump(mem, f, ensure_ascii=False, indent=2)

RX_BAD_WORDS = re.compile(
    r"\b(бля\w*|еба\w*|ёба\w*|хуй\w*|хуе\w*|хуя\w*|пизд\w*|сука\w*|наху\w*|поху\w*|"
    r"пидор\w*|пидар\w*|педик\w*|гомик\w*|негр\w*|нигер\w*|нигг\w*|хач\w*|чурк\w*|жид\w*|даун\w*|аутист\w*|хохл\w*|хохол\w*|кацап\w*|москал\w*|"
    r"nigg\w*|fagg\w*|fag\b|retard\w*|kike\w*|chink\w*|tranny\w*|cunt\w*|whore\w*|slut\w*|kys\b)\b",
    re.IGNORECASE
)

LEET_MAP = str.maketrans({
    "0": "о", "1": "и", "3": "е", "4": "а", "6": "б", "@": "а", "$": "s"
})

def contains_tos_banword(text: str) -> bool:
    low = text.lower()
    # Проверяем исходный текст и нормализованный (без цифр-заменителей и лишних пробелов)
    norm_ru = low.translate(LEET_MAP)
    compact = re.sub(r"[\s._\-*]+", "", norm_ru)
    for variant in (low, norm_ru, compact):
        if RX_BAD_WORDS.search(variant):
            return True
    return False

def fix_twitch_emotes(text: str) -> str:
    # Если обнаружен жёсткий банворд Twitch — полностью блокируем отправку сообщения
    if contains_tos_banword(text):
        return ""
    text = RX_NON_TEXT.sub("", text)
    words = text.split()
    fixed = []
    for w in words:
        token = EMOTE_MAP[w.lower()] if w.lower() in EMOTE_MAP else w.lower()
        if not fixed or fixed[-1].lower() != token.lower():
            fixed.append(token)
    res = " ".join(fixed)
    if len(res) > 110:
        res = res[:110].rsplit(" ", 1)[0]
    return res

def get_prioritized_models() -> list[str]:
    now = time.time()
    ready = [m for m in GROQ_MODELS if now >= MODEL_COOLDOWNS.get(m, 0)]
    if ready:
        return ready
    # Если все в кулдауне — пробуем ту, у которой таймер истекает раньше всех
    return sorted(GROQ_MODELS, key=lambda m: MODEL_COOLDOWNS.get(m, 0))

def check_initial_groq_model() -> str:
    global ACTIVE_MODEL
    for model_name in get_prioritized_models():
        try:
            ai_client.chat.completions.create(
                model=model_name,
                messages=[{"role": "user", "content": "hi"}],
                max_tokens=1,
            )
            MODEL_COOLDOWNS.pop(model_name, None)
            ACTIVE_MODEL = model_name
            return model_name
        except Exception as e:
            err_s = str(e).lower()
            if "429" in err_s or "rate_limit" in err_s:
                MODEL_COOLDOWNS[model_name] = time.time() + COOLDOWN_SEC
                continue
            if any(k in err_s for k in ["404", "does not exist", "decommissioned"]):
                MODEL_COOLDOWNS[model_name] = time.time() + 86400
                continue
            raise e
    raise RuntimeError("Все модели Groq временно в лимите 429")

def call_groq_with_fallback(messages: list, temperature: float = 0.9, frequency_penalty: float = 0.5, max_tokens: int = 350) -> str:
    global ACTIVE_MODEL
    last_err = None
    candidates = get_prioritized_models()
    for model_name in candidates:
        try:
            kwargs = {
                "model": model_name,
                "messages": messages,
                "temperature": temperature,
                "frequency_penalty": frequency_penalty,
                "max_tokens": max_tokens,
            }
            if "gpt-oss" in model_name:
                kwargs["reasoning_effort"] = "low"

            response = ai_client.chat.completions.create(**kwargs)
            raw = response.choices[0].message.content or ""
            clean = raw.split("</" + "think>")[-1].strip().replace("\n", " ")
            if not clean:
                last_err = RuntimeError(f"Модель {model_name} вернула пустой ответ")
                continue

            MODEL_COOLDOWNS.pop(model_name, None)
            if model_name != ACTIVE_MODEL:
                direction = "Вернулся на приоритетную модель" if GROQ_MODELS.index(model_name) < GROQ_MODELS.index(ACTIVE_MODEL) else "Переключился на резерв"
                print(f"[{now_str()}] [API Groq] {direction}: {model_name}", flush=True)
                ACTIVE_MODEL = model_name
            return fix_twitch_emotes(clean)
        except Exception as e:
            last_err = e
            err_s = str(e).lower()
            if "429" in err_s or "rate_limit" in err_s:
                MODEL_COOLDOWNS[model_name] = time.time() + COOLDOWN_SEC
                continue
            if any(k in err_s for k in ["404", "does not exist", "decommissioned"]):
                MODEL_COOLDOWNS[model_name] = time.time() + 86400
                continue
            raise e
    raise last_err

async def ensure_valid_chat_token(session: aiohttp.ClientSession) -> str:
    with open(TOKENS_FILE, "r", encoding="utf-8") as f:
        tokens = json.load(f)
    access_token = tokens["access_token"]
    val_url = "https://" + "id." + "twitch.tv" + "/oauth2/validate"
    async with session.get(val_url, headers={"Authorization": f"OAuth {access_token}"}) as resp:
        if resp.status == 200:
            data = await resp.json()
            if data.get("expires_in", 0) > 86400:
                return f"oauth:{access_token}"

    print(f"[{now_str()}] [Токен] Обновляю chat access_token...", flush=True)
    tok_url = "https://" + "id." + "twitch.tv" + "/oauth2/token"
    payload = {
        "grant_type": "refresh_token",
        "refresh_token": tokens["refresh_token"],
        "client_id": CHAT_TOKEN_CLIENT_ID,
        "client_secret": APP_CLIENT_SECRET,
    }
    async with session.post(tok_url, data=payload) as resp:
        new_data = await resp.json()
        if "access_token" in new_data:
            tokens["access_token"] = new_data["access_token"]
            if "refresh_token" in new_data:
                tokens["refresh_token"] = new_data["refresh_token"]
            with open(TOKENS_FILE, "w", encoding="utf-8") as f:
                json.dump(tokens, f, ensure_ascii=False, indent=2)
            print(f"[{now_str()}] [Токен] Успешно обновлён!", flush=True)
            return f"oauth:{tokens['access_token']}"
        print(f"[{now_str()}] [Токен ОШИБКА]: {new_data}", flush=True)
        return f"oauth:{access_token}"

async def get_app_access_token(session: aiohttp.ClientSession) -> str:
    url = "https://" + "id." + "twitch.tv" + "/oauth2/token"
    params = {
        "client_id": APP_CLIENT_ID,
        "client_secret": APP_CLIENT_SECRET,
        "grant_type": "client_credentials",
    }
    async with session.post(url, params=params) as resp:
        return (await resp.json())["access_token"]

async def get_stream_info(session: aiohttp.ClientSession, app_token: str, channel: str) -> tuple[bool, str, str]:
    url = "https://" + "api." + "twitch.tv" + f"/helix/streams?user_login={channel.lower()}"
    headers = {"Client-ID": APP_CLIENT_ID, "Authorization": f"Bearer {app_token}"}
    async with session.get(url, headers=headers) as resp:
        if resp.status == 401:
            raise PermissionError("Token expired")
        streams = (await resp.json()).get("data", [])
        if not streams:
            return False, "", ""
        st = streams[0]
        return True, st.get("game_name", ""), st.get("title", "")

async def check_can_chat_on_channel(session: aiohttp.ClientSession, app_token: str, chat_token_raw: str, channel_login: str) -> tuple[bool, str]:
    clean_token = chat_token_raw.replace("oauth:", "")
    val_url = "https://" + "id." + "twitch.tv" + "/oauth2/validate"
    async with session.get(val_url, headers={"Authorization": f"OAuth {clean_token}"}) as resp:
        bot_user_id = (await resp.json()).get("user_id")

    app_headers = {"Client-ID": APP_CLIENT_ID, "Authorization": f"Bearer {app_token}"}
    u_url = "https://" + "api." + "twitch.tv" + f"/helix/users?login={channel_login.lower()}"
    async with session.get(u_url, headers=app_headers) as resp:
        users = (await resp.json()).get("data", [])
        if not users:
            return False, "канал не найден"
        broadcaster_id = users[0]["id"]

    c_url = "https://" + "api." + "twitch.tv" + f"/helix/chat/settings?broadcaster_id={broadcaster_id}"
    async with session.get(c_url, headers=app_headers) as resp:
        settings = ((await resp.json()).get("data") or [{}])[0]

    if settings.get("subscriber_mode"):
        return False, "включен саб-мод"
    if settings.get("emote_mode"):
        return False, "включен режим только смайлов"

    if settings.get("follower_mode"):
        req_mins = settings.get("follower_mode_duration") or 0
        if not bot_user_id:
            return False, "не удалось проверить ID бота"
        user_headers = {"Client-ID": APP_CLIENT_ID, "Authorization": f"Bearer {clean_token}"}
        f_url = "https://" + "api." + "twitch.tv" + f"/helix/channels/followed?user_id={bot_user_id}&broadcaster_id={broadcaster_id}"
        async with session.get(f_url, headers=user_headers) as resp:
            followed = (await resp.json()).get("data", [])
            if not followed:
                return False, f"фолловер-мод (от {req_mins} мин), аккаунт НЕ подписан"
            followed_at = datetime.fromisoformat(followed[0]["followed_at"].replace("Z", "+00:00"))
            mins_followed = (datetime.now(followed_at.tzinfo) - followed_at).total_seconds() / 60.0
            if mins_followed < req_mins:
                return False, f"подписка оформлена, но нужно подождать ещё ~{int(req_mins - mins_followed) + 1} мин"
            return True, f"фолловер-мод (от {req_mins} мин) — подписка подтверждена!"

    return True, "чат открыт для всех"
