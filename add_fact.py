import json
import os
import re
import sys

with open("/root/twitch-chatter/config.py", encoding="utf-8") as f:
    m = re.search(r"TARGET_CHANNEL\s*=\s*['\"]([^'\"]+)['\"]", f.read())
    ch = m.group(1).lower()

d = f"/root/twitch-chatter/channels/{ch}"
os.makedirs(d, exist_ok=True)
mp = f"{d}/memory.json"

if os.path.exists(mp):
    with open(mp, encoding="utf-8") as f:
        mem = json.load(f)
else:
    mem = {"slang": {}, "good_examples": [], "manual_lore": [], "auto_lore": []}

mem["manual_lore"] = [x for x in mem.get("manual_lore", []) if "такого-то города" not in x]

for item in sys.argv[1:]:
    if item not in mem["manual_lore"]:
        mem["manual_lore"].append(item)
        print(f"Добавлено в #{ch}: {item}")

with open(mp, "w", encoding="utf-8") as f:
    json.dump(mem, f, ensure_ascii=False, indent=2)
