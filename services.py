import fcntl
import time
import re
import json
import os

def _atomic_write_json(path: str, data):
    """Пишем во временный файл с pid и атомарно заменяем. Без лока:
    читатель видит либо старую, либо новую версию, но никогда полузаписанный JSON."""
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as tf:
            json.dump(data, tf, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        try: os.unlink(tmp)
        except Exception: pass
        raise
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
_GS = "/tmp/twitch_group_sync.json"
def _get_cds():
    try:
        with open(_GS, "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_SH); f.seek(0)
            d = json.load(f); fcntl.flock(f, fcntl.LOCK_UN)
            return d.get("model_cooldowns", {})
    except Exception: return {}

def _set_shared_model(m: str):
    try:
        with open(_GS, "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX); f.seek(0)
            try: d = json.load(f)
            except Exception: d = {}
            d["active_model"] = m
            f.seek(0); f.truncate(); json.dump(d, f); f.flush(); fcntl.flock(f, fcntl.LOCK_UN)
    except Exception: pass

def _set_cd(k, ts):
    try:
        with open(_GS, "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX); f.seek(0)
            try: d = json.load(f)
            except Exception: d = {}
            c = d.setdefault("model_cooldowns", {})
            c.pop(k, None) if ts <= 0 else c.update({k: ts})
            f.seek(0); f.truncate(); json.dump(d, f); f.flush(); fcntl.flock(f, fcntl.LOCK_UN)
    except Exception: pass

MODEL_COOLDOWNS = {}
COOLDOWN_SEC = 300  # 30 минут отдыха для модели при 429

def _load_groq_keys() -> list[str]:
    try:
        sec = json.load(open("/root/twitch-chatter/secrets.json", encoding="utf-8"))
        ks = sec.get("groq_api_keys") or [sec.get("groq_api_key", GROQ_API_KEY)]
        return [k for k in ks if k]
    except Exception:
        return [GROQ_API_KEY]

_GROQ_BASE = "https://" + "api." + "groq.com" + "/openai/v1"
ai_clients = [OpenAI(api_key=k, base_url=_GROQ_BASE) for k in _load_groq_keys()]
ai_client = ai_clients[0]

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
    if "regulars" in mem:
        mem["regulars"] = dict(Counter(mem["regulars"]).most_common(30))
    mem["good_examples"] = mem["good_examples"][-10:]
    mem["auto_lore"] = mem.get("auto_lore", [])[-15:]
    _atomic_write_json(get_memory_path(channel), mem)

RX_BAD_WORDS = re.compile(
    r"\b(пидор\w*|пидар\w*|педик\w*|гомик\w*|негр\w*|нигер\w*|нигг\w*|хач\w*|чурк\w*|жид\w*|даун\w*|аутист\w*|хохл\w*|хохол\w*|кацап\w*|москал\w*|"
    r"nigg\w*|fagg\w*|fag\b|retard\w*|kike\w*|chink\w*|tranny\w*|kys\b)\b",
    re.IGNORECASE
)

LEET_MAP = str.maketrans({
    "0": "о", "1": "и", "3": "е", "4": "а", "6": "б", "@": "а", "$": "s"
})

RX_SOFT_MAT = re.compile(r"\b(бля\w*|сук\w*|хуй\w*|хуе\w*|пизд\w*|еба\w*|ёба\w*|наху\w*|поху\w*|залуп\w*)\b", re.IGNORECASE)
TRASH_CHANNELS = {"bayanist", "mochikooke"}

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
        wl = w.lower()
        if wl in EMOTE_MAP:
            token = EMOTE_MAP[wl]
        else:
            # Сохраняем оригинальный регистр: кастомные эмоуты (snowbo5Snow, kiarao3Rave),
            # ники и аббревиатуры (MK1, X_TRIX_1) ломаются от .lower()
            token = w
        if not fixed or fixed[-1].lower() != token.lower():
            fixed.append(token)
    res = " ".join(fixed)
    if len(res) > 110:
        res = res[:110].rsplit(" ", 1)[0]
    return res

def get_prioritized_models() -> list[str]:
    now = time.time()
    cds = _get_cds()
    n_keys = max(1, len(ai_clients))
    ready = [m for m in GROQ_MODELS if any(now >= cds.get(f"{k}:{m}", 0) for k in range(n_keys))]
    if ready:
        return ready
    # Если все пары ключ:модель в кулдауне — пробуем модель с самым ранним истечением
    return sorted(GROQ_MODELS, key=lambda m: min(cds.get(f"{k}:{m}", 0) for k in range(n_keys)))

def check_initial_groq_model() -> str:
    global ACTIVE_MODEL
    ACTIVE_MODEL = get_prioritized_models()[0]
    return ACTIVE_MODEL

def call_groq_with_fallback(messages: list, temperature: float = 0.9, frequency_penalty: float = 0.5, max_tokens: int = 120) -> str:
    global ACTIVE_MODEL
    last_err = None
    candidates = get_prioritized_models()
    pairs = [(k_i, m) for m in candidates for k_i in range(len(ai_clients))]
    cds0 = _get_cds()
    pairs.sort(key=lambda x: cds0.get(f"{x[0]}:{x[1]}", 0))
    for k_i, model_name in pairs:
        if time.time() < cds0.get(f"{k_i}:{model_name}", 0):
            continue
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

            response = ai_clients[k_i].chat.completions.create(**kwargs)
            raw = response.choices[0].message.content or ""
            clean = raw.split("</" + "think>")[-1].strip().replace("\n", " ")
            if not clean:
                last_err = RuntimeError(f"Модель {model_name} вернула пустой ответ")
                continue

            _set_cd(f"{k_i}:{model_name}", 0)
            if model_name != ACTIVE_MODEL:
                direction = "Вернулся на приоритетную модель" if GROQ_MODELS.index(model_name) < GROQ_MODELS.index(ACTIVE_MODEL) else "Переключился на резерв"
                pass
                ACTIVE_MODEL = model_name
            _set_shared_model(model_name)
            return fix_twitch_emotes(clean)
        except Exception as e:
            last_err = e
            err_s = str(e).lower()
            if "429" in err_s or "rate_limit" in err_s:
                _set_cd(f"{k_i}:{model_name}", time.time() + COOLDOWN_SEC)
                continue
            if any(k in err_s for k in ["404", "does not exist", "decommissioned"]):
                _set_cd(f"{k_i}:{model_name}", time.time() + 86400)
                continue
            raise e
    raise last_err or RuntimeError("Все модели и ключи Groq в кулдауне")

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
        if resp.status != 200:
            raise RuntimeError(f"Twitch API status {resp.status}")
        try:
            data = await resp.json()
        except Exception as e:
            raise RuntimeError(f"Twitch API не-JSON: {e}")
        streams = data.get("data", [])
        if not streams:
            return False, "", ""
        st = streams[0]
        return True, st.get("game_name", ""), st.get("title", "")

async def check_can_chat_on_channel(session: aiohttp.ClientSession, app_token: str, chat_token_raw: str, channel_login: str) -> tuple[bool, str]:
    clean_token = chat_token_raw.replace("oauth:", "")
    val_url = "https://" + "id." + "twitch.tv" + "/oauth2/validate"
    async with session.get(val_url, headers={"Authorization": f"OAuth {clean_token}"}) as resp:
        _vdata = await resp.json()
        bot_user_id = _vdata.get("user_id")
        tok_client_id = _vdata.get("client_id") or APP_CLIENT_ID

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
        user_headers = {"Client-ID": tok_client_id, "Authorization": f"Bearer {clean_token}"}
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


ACCOUNTS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "accounts.json")

def load_accounts() -> list[dict]:
    if not os.path.exists(ACCOUNTS_FILE):
        return []
    lock_path = ACCOUNTS_FILE + ".lock"
    try:
        with open(lock_path, "a") as lf:
            fcntl.flock(lf, fcntl.LOCK_SH)
            try:
                with open(ACCOUNTS_FILE, encoding="utf-8") as f:
                    return json.load(f)
            finally:
                fcntl.flock(lf, fcntl.LOCK_UN)
    except Exception:
        return []

def update_account_atomic(nick: str, updates: dict):
    lock_path = ACCOUNTS_FILE + ".lock"
    with open(lock_path, "a") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            with open(ACCOUNTS_FILE, encoding="utf-8") as f:
                accs = json.load(f)
            for x in accs:
                if x.get("nick") == nick:
                    x.update(updates)
            _atomic_write_json(ACCOUNTS_FILE, accs)
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)

def save_accounts(accs: list[dict]):
    _atomic_write_json(ACCOUNTS_FILE, accs)

def get_bot_style_path(channel: str, nick: str) -> str:
    bdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "channels", channel.lower(), "bots")
    os.makedirs(bdir, exist_ok=True)
    return os.path.join(bdir, f"{nick.lower()}.json")

def load_bot_style(channel: str, nick: str) -> dict:
    bp = get_bot_style_path(channel, nick)
    if os.path.exists(bp):
        try:
            d = json.load(open(bp, encoding="utf-8"))
            d.setdefault("good_examples", [])
            return d
        except Exception:
            pass
    return {"good_examples": []}

def save_bot_style(channel: str, nick: str, style_data: dict):
    bp = get_bot_style_path(channel, nick)
    style_data["good_examples"] = style_data.get("good_examples", [])[-12:]
    _atomic_write_json(bp, style_data)

async def refresh_account_token(session: aiohttp.ClientSession, acc: dict) -> str:
    nick = acc["nick"]
    if acc.get("source") == "tokengenerator":
        url = "https://" + "twitchtokengenerator.com" + f"/api/refresh/{acc['refresh_token']}"
        async with session.get(url, timeout=15) as resp:
            data = await resp.json()
            if data.get("success") and data.get("token"):
                acc["access_token"] = data["token"]
                if data.get("refresh"):
                    acc["refresh_token"] = data["refresh"]
                update_account_atomic(nick, {"access_token": acc["access_token"], "refresh_token": acc["refresh_token"]})
                return acc["access_token"]
            raise RuntimeError(f"Ошибка обновления токена {nick}: {data}")
    else:
        url = "https://" + "id.twitch.tv" + "/oauth2/token"
        payload = {
            "grant_type": "refresh_token",
            "refresh_token": acc["refresh_token"],
            "client_id": acc["client_id"],
            "client_secret": acc["client_secret"],
        }
        async with session.post(url, data=payload, timeout=15) as resp:
            data = await resp.json()
            if "access_token" in data:
                acc["access_token"] = data["access_token"]
                if "refresh_token" in data:
                    acc["refresh_token"] = data["refresh_token"]
                update_account_atomic(nick, {"access_token": acc["access_token"], "refresh_token": acc["refresh_token"]})
                if os.path.exists(TOKENS_FILE):
                    td = json.load(open(TOKENS_FILE, encoding="utf-8"))
                    td["access_token"] = acc["access_token"]
                    td["refresh_token"] = acc["refresh_token"]
                    json.dump(td, open(TOKENS_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
                return acc["access_token"]
            raise RuntimeError(f"Ошибка OAuth {nick}: {data}")