from config import TARGET_CHANNEL
from services import load_memory, load_accounts, load_bot_style, call_groq_with_fallback

mem = load_memory(TARGET_CHANNEL)
accs = load_accounts() or [{"nick": "bot", "role": "joker", "role_prompt": ""}]
sample_chat = "user1: ну что там, опять вайпнулись?\nuser2: жестко конечно, босс вообще не прощает"

print(f"=== Тест мульти-ответов для #{TARGET_CHANNEL} ===\nКонтекст:\n{sample_chat}\n")

for acc in accs:
    nick = acc["nick"]
    role = acc.get("role", "joker")
    role_p = acc.get("role_prompt", "")
    style = load_bot_style(TARGET_CHANNEL, nick)
    lore = " ".join(mem.get("manual_lore", []) + mem.get("auto_lore", []))
    sys_p = f"Ты живой зритель в чате Twitch. {role_p} Факты о канале: {lore}. Ответь ОДНОЙ короткой репликой до 80 символов, с маленькой буквы, без точки в конце."
    try:
        ans = call_groq_with_fallback([
            {"role": "system", "content": sys_p},
            {"role": "user", "content": f"Чат:\n{sample_chat}\n\nТвоя короткая реплика:"},
        ], temperature=0.8)
        print(f"[{nick} | {role}] (эталонов: {len(style.get('good_examples', []))}): {ans}")
    except Exception as e:
        print(f"[{nick} | {role}] Ошибка: {e}")
