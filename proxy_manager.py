import asyncio
import fcntl
import json
import os
import time
import aiohttp
from aiohttp_socks import ProxyConnector

PROXY_FEED_URL = "".join(["https:/", "/raw.githubusercontent", ".com/monosans/proxy-list/main/proxies_pretty.json"])
CACHE_FILE = "/tmp/twitch_working_socks5.json"
ALLOWED_COUNTRIES = {
    "US", "CA", "DE", "NL", "GB", "FR", "FI", "SE", "PL", "CZ", "AT", "CH",
    "ES", "IT", "NO", "DK", "BE", "IE", "LV", "LT", "EE", "RO", "BG", "HU", "PT", "LU", "RU", "RS", "UA"
}

async def _test_single_proxy(proxy_url: str, sem: asyncio.Semaphore) -> tuple[float, str] | None:
    async with sem:
        t0 = time.monotonic()
        try:
            connector = ProxyConnector.from_url(proxy_url, rdns=True)
            timeout = aiohttp.ClientTimeout(total=4.0, connect=2.5)
            val_url = "https://" + "id." + "twitch.tv/oauth2/validate"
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

    raw_list = []
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as s:
            async with s.get(PROXY_FEED_URL) as r:
                if r.status == 200:
                    raw_list = await r.json(content_type=None)
    except Exception as e:
        print(f"[Proxy] Не удалось скачать лист monosans: {e}", flush=True)

    candidates = []
    for item in raw_list:
        proto = item.get("protocol", "")
        if proto != "socks5":
            continue
        if item.get("username") or item.get("password"):
            continue
        if float(item.get("timeout", 99)) > 2.5:
            continue
        cc = ((item.get("geolocation") or {}).get("country") or {}).get("iso_code", "")
        if cc not in ALLOWED_COUNTRIES:
            continue
        host, port = item.get("host"), item.get("port")
        if host and port:
            candidates.append(f"{proto}://{host}:{port}")

    # Приоритет отдаём socks5, затем socks4 и http
    candidates.sort(key=lambda u: 0 if u.startswith("socks5://") else (1 if u.startswith("socks4://") else 2))
    candidates = candidates[:200]

    sem = asyncio.Semaphore(60)
    results = await asyncio.gather(*[_test_single_proxy(u, sem) for u in candidates])
    alive = sorted([r for r in results if r is not None], key=lambda x: x[0])
    top_proxies = [u for _, u in alive[:30]]

    if top_proxies:
        with open(CACHE_FILE, "a+", encoding="utf-8") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0); f.truncate()
            json.dump({"updated_at": now, "proxies": top_proxies}, f, indent=2)
            fcntl.flock(f, fcntl.LOCK_UN)
        print(f"[Proxy] Найдено {len(top_proxies)} живых быстрых прокси (monosans). Лучший пинг: {alive[0][0]}с", flush=True)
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
