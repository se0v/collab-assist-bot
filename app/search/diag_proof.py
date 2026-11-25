import json
import logging

from ..config import config
from .instagram import BLOCKING_ERRORS, Instagram


def main():
    logging.basicConfig(level=logging.ERROR)
    ig = Instagram(config.ig_settings, config.ig_username, config.ig_password, config.ig_sessionid, config.ig_proxy)
    try:
        cl = ig.connect()
        headers = cl.private.headers
        print("Как бот представляется Instagram:")
        print("  User-Agent: ", headers.get("User-Agent"))
        print("  X-IG-App-ID:", headers.get("X-IG-App-ID"), "(у веб-версии instagram.com это 936619743392459)")
        print("  Устройство: ", cl.device_settings.get("manufacturer"), cl.device_settings.get("model"), "| Android", cl.device_settings.get("android_release"))
        print("  Device ID:  ", cl.android_device_id)
        print("  Прокси:     ", config.ig_proxy or "нет")

        def show(response, *args, **kwargs):
            print(f"  {response.request.method:4} {response.request.url[:100]}  ->  HTTP {response.status_code}")

        cl.private.hooks["response"].append(show)
        print("\nЗапросы, которые бот сейчас отправит:")
        params = {"search_surface": "account_serp", "timezone_offset": cl.timezone_offset, "query": "фен"}
        cl.private_request("fbsearch/account_serp/", params=params)
        params["search_surface"] = "clips_search_page"
        cl.private_request("fbsearch/reels_serp/", params=params)
        print("\nВ файле", config.ig_settings, "тоже записано это устройство:")
        data = json.loads(config.ig_settings.read_text(encoding="utf-8"))
        print("  device_settings:", data.get("device_settings"))
        print("  user_agent:     ", data.get("user_agent"))
    except BLOCKING_ERRORS as e:
        print("Instagram блокирует сессию:", type(e).__name__, e)
    except Exception as e:
        print("ошибка:", type(e).__name__, str(e)[:300])


if __name__ == "__main__":
    main()
