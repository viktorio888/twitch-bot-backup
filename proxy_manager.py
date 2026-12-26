import asyncio
import fcntl
import json
import os
import random
import re
import time
import aiohttp
from aiohttp_socks import ProxyConnector

_GH = "https:/" + "/raw.githubusercontent" + ".com"
PROXY_SOURCES = [
    f"{_GH}/TheSpeedX/PROXY-List/master/socks5.txt",
    f"{_GH}/hookzof/socks5_list/master/proxy.txt",
    f"{_GH}/vakhov/fresh-proxy-list/master/socks5.txt",
    f"{_GH}/monosans/proxy-list/main/proxies/socks5.txt",
]

CACHE_FILE = "/tmp/twitch_working_socks5.json"
ACCOUNTS_FILE = "/root/twitch-chatter/accounts.json"
RX_IP_PORT = re.compile(r"(?:socks5://)?(\d{1,3}(?:\.\d{1,3}){3}:\d{2,5})")

async def _fetch_source(session: aiohttp.ClientSession, url: str) -> list[str]:
    found = []
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as r:
            if r.status == 200:
                txt = await r.text()
                for m in RX_IP_PORT.findall(txt):
                    found.append(f"socks5://{m}")
    except Exception:
        pass
    return found

async def _test_single_proxy(proxy_url: str, sem: asyncio.Semaphore) -> tuple[float, str] | None:
    async with sem:
        t0 = time.monotonic()
        try:
            connector = ProxyConnector.from_url(proxy_url, rdns=True)
            timeout = aiohttp.ClientTimeout(total=4.0, connect=2.5)
            val_url = "https:/" + "/id." + "twitch.tv/oauth2/validate"
            async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
                async with session.get(val_url) as resp:
                    txt = await resp.text()
                    if resp.status == 401 and "Invalid OAuth token" in txt:
                        rtt = round(time.monotonic() - t0, 3)
                        return (rtt, proxy_url)
        except Exception:
            pass
    return None

async def refresh_working_proxies(force: bool = False) -> list[str]:
    now = time.time()
    if not force and os.path.exists(CACHE_FILE):
        try:
            data = json.load(open(CACHE_FILE, encoding="utf-8"))
            if now - data.get("updated_at", 0) < 1800 and data.get("proxies"):
                return data["proxies"]
        except Exception:
            pass

    async with aiohttp.ClientSession() as s:
        lists = await asyncio.gather(*[_fetch_source(s, u) for u in PROXY_SOURCES])

    unique_candidates = list({p for sub in lists for p in sub})
    random.shuffle(unique_candidates)
    # Проверяем до 400 случайных свежих кандидатов из всех 4 источников за ~6-8 секунд
    candidates = unique_candidates[:400]

    sem = asyncio.Semaphore(100)
    results = await asyncio.gather(*[_test_single_proxy(u, sem) for u in candidates])
    alive = sorted([r for r in results if r is not None], key=lambda x: x[0])
    top_proxies = [u for _, u in alive[:30]]

    if top_proxies:
        with open(CACHE_FILE, "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0); f.truncate()
            json.dump({"updated_at": now, "proxies": top_proxies}, f, indent=2)
            fcntl.flock(f, fcntl.LOCK_UN)
        print(f"[Proxy] Из {len(unique_candidates)} узлов (4 листа) найдено {len(top_proxies)} чистых SOCKS5 для Twitch. Лучший пинг: {alive[0][0]}с", flush=True)
    else:
        print(f"[Proxy] Проверено {len(candidates)} из {len(unique_candidates)} узлов — живых под Twitch сейчас 0", flush=True)
    return top_proxies

def get_proxy_for_account(acc_index: int) -> str | None:
    try:
        if os.path.exists(ACCOUNTS_FILE):
            accs = json.load(open(ACCOUNTS_FILE, encoding="utf-8"))
            if 0 <= acc_index < len(accs) and accs[acc_index].get("proxy"):
                return accs[acc_index]["proxy"]
        if os.path.exists(CACHE_FILE):
            data = json.load(open(CACHE_FILE, encoding="utf-8"))
            plist = data.get("proxies", [])
            if plist:
                return plist[acc_index % len(plist)]
    except Exception:
        pass
    return None

def mark_proxy_bad(bad_proxy: str):
    try:
        if not bad_proxy or not os.path.exists(CACHE_FILE):
            return
        with open(CACHE_FILE, "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0)
            data = json.load(f)
            plist = [p for p in data.get("proxies", []) if p != bad_proxy]
            data["proxies"] = plist
            f.seek(0); f.truncate()
            json.dump(data, f, indent=2)
            fcntl.flock(f, fcntl.LOCK_UN)
    except Exception:
        pass

if __name__ == "__main__":
    res = asyncio.run(refresh_working_proxies(force=True))
    print("Топ-5 проверенных SOCKS5:", res[:5])
