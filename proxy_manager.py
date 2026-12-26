import asyncio
import fcntl
import json
import os
import time
import aiohttp
from aiohttp_socks import ProxyConnector

PROXY_FEED_URL = "https://cdn." + "jsdelivr.net/gh/proxifly/free-proxy-list@main/proxies/protocols/socks5/data.json"
CACHE_FILE = "/tmp/twitch_working_socks5.json"
ALLOWED_COUNTRIES = {
    "US", "CA", "DE", "NL", "GB", "FR", "FI", "SE", "PL", "CZ", "AT", "CH",
    "ES", "IT", "NO", "DK", "BE", "IE", "LV", "LT", "EE", "RO", "BG", "HU", "PT", "LU"
}

async def _test_single_proxy(proxy_url: str, sem: asyncio.Semaphore) -> tuple[float, str] | None:
    async with sem:
        t0 = time.monotonic()
        try:
            connector = ProxyConnector.from_url(proxy_url, rdns=True)
            timeout = aiohttp.ClientTimeout(total=4.5, connect=3.0)
            async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
                # Проверяем реальную доступность Twitch Auth/API и скорость ответа через SOCKS5
                async with session.get("https://id." + "twitch.tv/oauth2/validate") as resp:
                    if resp.status in (200, 401):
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

    raw_list = []
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as s:
            async with s.get(PROXY_FEED_URL) as r:
                if r.status == 200:
                    raw_list = await r.json(content_type=None)
    except Exception as e:
        print(f"[Proxy] Не удалось скачать лист proxifly: {e}", flush=True)

    candidates = []
    for item in raw_list:
        cc = (item.get("geolocation") or {}).get("country", "")
        p_url = item.get("proxy", "")
        if cc in ALLOWED_COUNTRIES and p_url.startswith("socks5://"):
            candidates.append(p_url)

    # Ограничиваем первичный прогон до 250 свежих кандидатов EU/US/CA, чтобы чек занимал ~5-8 сек
    candidates = candidates[:250]
    sem = asyncio.Semaphore(60)
    results = await asyncio.gather(*[_test_single_proxy(u, sem) for u in candidates])
    alive = sorted([r for r in results if r is not None], key=lambda x: x[0])
    top_proxies = [u for _, u in alive[:25]]

    if top_proxies:
        with open(CACHE_FILE, "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0); f.truncate()
            json.dump({"updated_at": now, "proxies": top_proxies}, f, indent=2)
            fcntl.flock(f, fcntl.LOCK_UN)
        print(f"[Proxy] Найдено {len(top_proxies)} живых быстрых SOCKS5 (EU/US/CA). Лучший пинг: {alive[0][0]}с", flush=True)
    return top_proxies

def get_proxy_for_account(acc_index: int) -> str | None:
    try:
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
    print("Топ-5 живых прокси:", res[:5])
