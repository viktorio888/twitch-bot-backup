import json
import re

with open("/root/twitch-chatter/secrets.json", "r", encoding="utf-8") as _f:
    _SEC = json.load(_f)

APP_CLIENT_ID = _SEC["app_client_id"]
APP_CLIENT_SECRET = _SEC["app_client_secret"]
GROQ_API_KEY = _SEC["groq_api_key"]
CHAT_TOKEN_CLIENT_ID = APP_CLIENT_ID
TARGET_CHANNEL = "snowboy_gameboss"

# Известные чат-боты каналов (их сообщения не считаем за зрителей)
KNOWN_CHAT_BOTS = {
    "nightbot", "streamelements", "moobot", "wizebot", "fossabot",
    "jeetbot",          # погода/курсы валют в molle4ka
    "chatbot", "botrixoficial", "sery_bot", "wishlistbot",
}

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
    "без", "бери", "бот", "бота", "будем", "будет", "буду", "будут", "был", "была", "были", "было", "ведь", "весь", "взять", "видел", "вижу", "возьму", "вообще", "вот", "все", "всего", "всем", "всеми", "всех", "всё", "вчера", "где", "год", "года", "давай", "давать", "давно", "дает", "даже", "дают", "даёт", "два", "делает", "день", "для", "дней", "дня", "доброй", "думаю", "его", "ему", "если", "есть", "еще", "ещё", "забавно", "завтра", "зачем", "здесь", "знает", "знаете", "знаешь", "знаю", "идет", "идёт", "или", "каждом", "как", "какая", "какие", "какое", "какой", "когда", "кого", "кому", "красивый", "кто", "куда", "лет", "лишь", "лучше", "людей", "люди", "мало", "меня", "минут", "минуту", "мне", "много", "могу", "могут", "может", "можете", "можешь", "можно", "над", "надо", "нас", "него", "нельзя", "нет", "ним", "них", "новая", "новое", "новые", "новый", "ночи", "нужно", "один", "одна", "одни", "около", "она", "они", "оно", "очень", "перед", "перестанут", "планы", "погоди", "под", "подарил", "подожди", "подписок", "пожалуйста", "пока", "попутали", "потом", "похож", "похожа", "при", "привет", "принимать", "про", "просто", "раз", "раза", "сам", "сама", "самообучаемого", "свои", "свой", "сделать", "сегодня", "сейчас", "секунд", "скинул", "скоро", "слова", "слово", "смотрели", "смотреть", "сообществу", "спасибо", "спроси", "стал", "стала", "старый", "так", "такая", "такие", "таким", "таких", "такое", "такой", "там", "тебе", "тебя", "теперь", "тогда", "того", "тоже", "той", "только", "три", "тут", "уже", "утра", "хотя", "хочет", "хочу", "хуже", "часов", "человек", "человека", "через", "что", "чтобы", "этим", "этих", "это", "этого", "этом", "этому",
    "стрим", "стрима", "стриме", "стриму", "стримом", "стримах",
    "игра", "игры", "игре", "игру", "игрой", "играх", "играть", "играют",
    "сколько", "блин", "конечно", "красиво", "приветик", "приветика",
    "наступающим", "наступающего",
    "играл", "играла", "играли", "сказать", "красивее",
    "ахахахаха", "ахахахахаха",
    "каком", "городе", "вас", "вам", "девочки", "скажите", "курсе",
    "сказал", "сказала", "сказали", "говорит", "говорил"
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
