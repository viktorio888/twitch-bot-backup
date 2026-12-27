import asyncio
import fcntl
import json, os, subprocess, sys, time, signal

def _sigterm(signum, frame):
    print("[Менеджер] SIGTERM: выхожу, боты продолжают работать", flush=True)
    sys.exit(0)
signal.signal(signal.SIGTERM, _sigterm)

BASE = "/root/twitch-chatter"
PY = os.path.join(BASE, "venv/bin/python")
BOT = os.path.join(BASE, "bot.py")
ACCS = json.load(open(os.path.join(BASE, "accounts.json"), encoding="utf-8"))

# Очищаем файл межпроцессной синхронизации при старте
sync_path = "/tmp/twitch_group_sync.json"
json.dump({"last_post_ts": 0.0, "min_gap": 45, "recent_phrases": []}, open(sync_path, "w"))

def _bot_alive(idx: int) -> bool:
    """True, если лок /tmp/twitch_bot_<idx>.lock держит живой процесс bot.py."""
    lock_path = f"/tmp/twitch_bot_{idx}.lock"
    if not os.path.exists(lock_path):
        return False
    try:
        with open(lock_path, "r+") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(f, fcntl.LOCK_UN)
                return False
            except IOError:
                return True
    except Exception:
        return False

def _spawn(idx: int, nick: str):
    env = os.environ.copy()
    env["BOT_SINGLE_INDEX"] = str(idx)
    env["BOT_IS_LEADER"] = "1" if idx == 0 else "0"
    return subprocess.Popen([PY, "-u", BOT], env=env, start_new_session=True)

procs = []
try:
    for idx, acc in enumerate(ACCS):
        nick = acc["nick"]
        if _bot_alive(idx):
            print(f"[Менеджер] {nick} уже запущен (lock), усыновляю — не спавню дубль", flush=True)
            procs.append((nick, None))
            continue
        p = _spawn(idx, nick)
        procs.append((nick, p))
        time.sleep(3)

    while True:
        time.sleep(10)
        for i, (nick, p) in enumerate(procs):
            if p is None:
                if not _bot_alive(i):
                    print(f"[Менеджер] {nick} умер (был усыновлён), перезапускаю...", flush=True)
                    procs[i] = (nick, _spawn(i, nick))
            elif p.poll() is not None:
                print(f"[Менеджер] Перезапуск процесса {nick}...", flush=True)
                procs[i] = (nick, _spawn(i, nick))
except KeyboardInterrupt:
    print("[Менеджер] Ctrl+C / SIGINT: останавливаю всех ботов", flush=True)
    for _, p in procs:
        if p is not None:
            p.terminate()
