#!/usr/bin/env python3
import sys, os, json, re, datetime

BASE = "/root/twitch-chatter"
CFG = os.path.join(BASE, "config.py")
CH_DIR = os.path.join(BASE, "channels")

def get_target_channel():
    try:
        txt = open(CFG, encoding="utf-8").read()
        m = re.search(r'^TARGET_CHANNEL\s*=\s*["\']([^"\']+)["\']', txt, re.M)
        return m.group(1).lower() if m else ""
    except Exception:
        return ""

def list_channels():
    if not os.path.isdir(CH_DIR):
        return []
    return sorted(d for d in os.listdir(CH_DIR) if os.path.isdir(os.path.join(CH_DIR, d)))

def fmt_time(ts):
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")

def main():
    args = [a for a in sys.argv[1:] if a not in ("-r", "--raw")]
    raw = any(a in ("-r", "--raw") for a in sys.argv[1:])
    chans = list_channels()
    ch = (args[0] if args else get_target_channel()).strip().lower()
    if not ch:
        print("Не удалось определить канал. Укажи: botmem <канал>")
        print("Доступные каналы: " + (", ".join(chans) or "нет"))
        return 1

    print(f"=== Каналы в памяти ({len(chans)}): {' '.join(chans) or 'нет'} ===")
    print(f"Канал: {ch}")
    path = os.path.join(CH_DIR, ch, "memory.json")
    print(f"Файл:  {path}")

    if not os.path.exists(path):
        print("Файла памяти ещё нет.")
        print("Почему: память сохраняется при старте/выходе бота, раз в ~10 сообщений или при новом факте (auto_lore).")
        print("Если канал недавно переключён / мало сообщений — файл появится позже.")
        d = os.path.dirname(path)
        if os.path.isdir(d):
            files = sorted(os.listdir(d))
            print(f"В папке канала ({d}): {files or 'пусто'}")
        else:
            print(f"Папка канала ещё не создана: {d}")
        return 0

    st = os.stat(path)
    print(f"Размер: {st.st_size} байт | Изменён: {fmt_time(st.st_mtime)}")
    if raw:
        try:
            print(open(path, encoding="utf-8").read())
        except Exception as e:
            print("Ошибка чтения:", e)
        return 0

    try:
        data = json.load(open(path, encoding="utf-8"))
    except Exception as e:
        print(f"Ошибка чтения JSON: {e}")
        print("Сырой фрагмент:")
        print(open(path, encoding="utf-8", errors="replace").read()[:2000])
        return 1

    print(f"Ключи: {', '.join(sorted(data.keys()))}")

    def show_list(key, title, max_items=10):
        arr = data.get(key) or []
        print(f"\n--- {title} ({len(arr)}) ---")
        if not arr:
            print("  (пусто)")
            return
        for x in arr[-max_items:]:
            if isinstance(x, dict):
                ctx = (x.get("context") or "").replace("\n", " ")[:60]
                rep = (x.get("reply") or "").replace("\n", " ")[:100]
                line = f"  • {rep}"
                if ctx:
                    line += f"   ⟵ {ctx}"
                print(line)
            else:
                print(f"  • {x}")

    def show_counter(key, title, top=15):
        d = data.get(key) or {}
        print(f"\n--- {title} ({len(d)}) ---")
        if not d:
            print("  (пусто)")
            return
        for k, v in sorted(d.items(), key=lambda kv: (-kv[1] if isinstance(kv[1], (int, float)) else 0))[:top]:
            print(f"  {k}: {v}")

    show_list("manual_lore", "manual_lore (ручные факты)", 20)
    show_list("auto_lore", "auto_lore (авто-факты)", 20)
    show_list("good_examples", "good_examples (удачные реплики)", 10)
    show_counter("slang", "slang (топ-15)", 15)
    show_counter("regulars", "regulars (топ-10)", 10)

    vn = data.get("viewer_notes") or {}
    print(f"\n--- viewer_notes ({len(vn)}) ---")
    if not vn:
        print("  (пусто)")
    else:
        for k, v in list(vn.items()):
            print(f"  {k}: {v}")

    known = {"manual_lore", "auto_lore", "good_examples", "slang", "regulars", "viewer_notes"}
    extra = [k for k in data.keys() if k not in known]
    if extra:
        print(f"\n--- прочие ключи: {', '.join(extra)} ---")
        for k in extra:
            v = data[k]
            print(f"  {k}: {str(v)[:200]}")

    return 0

if __name__ == "__main__":
    sys.exit(main() or 0)
