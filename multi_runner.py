import asyncio
from proxy_manager import refresh_working_proxies
asyncio.run(refresh_working_proxies(force=True))
import json, os, subprocess, sys, time

BASE = "/root/twitch-chatter"
PY = os.path.join(BASE, "venv/bin/python")
BOT = os.path.join(BASE, "bot.py")
ACCS = json.load(open(os.path.join(BASE, "accounts.json"), encoding="utf-8"))

# Очищаем файл межпроцессной синхронизации при старте
sync_path = "/tmp/twitch_group_sync.json"
json.dump({"last_post_ts": 0.0, "min_gap": 45, "recent_phrases": []}, open(sync_path, "w"))

procs = []
try:
    for idx, acc in enumerate(ACCS):
        env = os.environ.copy()
        env["BOT_SINGLE_INDEX"] = str(idx)
        env["BOT_IS_LEADER"] = "1" if idx == 0 else "0"
        p = subprocess.Popen([PY, "-u", BOT], env=env)
        procs.append((acc["nick"], p))
        time.sleep(3)

    while True:
        time.sleep(10)
        for i, (nick, p) in enumerate(procs):
            if p.poll() is not None:
                print(f"[Менеджер] Перезапуск процесса {nick}...", flush=True)
                env = os.environ.copy()
                env["BOT_SINGLE_INDEX"] = str(i)
                env["BOT_IS_LEADER"] = "1" if i == 0 else "0"
                procs[i] = (nick, subprocess.Popen([PY, "-u", BOT], env=env))
except KeyboardInterrupt:
    for _, p in procs:
        p.terminate()
