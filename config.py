import json
import re

with open("/root/twitch-chatter/secrets.json", "r", encoding="utf-8") as _f:
    _SEC = json.load(_f)

APP_CLIENT_ID = _SEC["app_client_id"]
APP_CLIENT_SECRET = _SEC["app_client_secret"]
GROQ_API_KEY = _SEC["groq_api_key"]
CHAT_TOKEN_CLIENT_ID = APP_CLIENT_ID
TARGET_CHANNEL = "snowboy_gameboss"

TOKENS_FILE = "/root/twitch-chatter/tokens.json"

OFFLINE_CHECK = 300
ONLINE_CHECK = 600
CONTEXT_SIZE = 12
MIN_NEW_MSGS = 3
MAX_MSG_AGE_SEC = 240
DEBUG_CONTEXT = True

GROQ_MODELS = [
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
]

STOP_WORDS = {
    "без", "бот", "бота", "будем", "будет", "буду", "будут", "был", "была", "были", "было", "ведь", "весь", "видел", "вижу", "вообще", "вот", "все", "всем", "всех", "всё", "вчера", "где", "давай", "дает", "даже", "даёт", "два", "делает", "для", "думаю", "его", "ему", "если", "есть", "еще", "ещё", "завтра", "зачем", "здесь", "знает", "знаю", "идет", "идёт", "или", "каждом", "как", "какая", "какие", "какое", "какой", "когда", "кого", "кому", "кто", "куда", "лишь", "мало", "меня", "мне", "много", "могу", "могут", "может", "можно", "над", "надо", "нас", "него", "нельзя", "нет", "ним", "них", "нужно", "один", "одна", "одни", "очень", "перед", "под", "пока", "потом", "при", "привет", "про", "просто", "раз", "сам", "сама", "самообучаемого", "свои", "свой", "сделать", "сегодня", "сейчас", "стал", "стала", "так", "такая", "такие", "такое", "такой", "там", "тебе", "тебя", "тогда", "той", "только", "три", "тут", "уже", "хотя", "хочет", "хочу", "через", "что", "чтобы", "это"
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

RX_NON_TEXT = re.compile(r"[^а-яА-ЯёЁa-zA-Z0-9_\s.,!?@:\-]")
RX_LATIN = re.compile(r"^[a-zA-Z]")
RX_MENTION = re.compile(r"@\w+")
RX_WORDS = re.compile(r"\b[а-яА-ЯёЁ]{3,}\b")
RX_MSG_ID = re.compile(r"msg-id=([^;\s]+)")

RX_URL = re.compile(r"https?://\S+")
