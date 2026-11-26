import asyncio
import json
import logging
import random
import re
import sys
import urllib.parse
from contextlib import asynccontextmanager
from pathlib import Path

from .links import REEL_URL
from .reels import Reel, collect_media

log = logging.getLogger(__name__)

BASE = "https://www.instagram.com"
OG_AUTHOR = re.compile(r"^(.+?) on Instagram", re.I)
OG_QUOTED = re.compile(r':\s*[«"“](.+?)[»"”]\.?\s*$', re.S)
OG_USER = re.compile(r"-\s*(\S+) on ", re.I)
REEL_LABELS = ("клип", "reel", "clip", "рилс", "видео", "video")
OTHER_LABELS = ("карусел", "carousel", "album", "альбом")
GRID_JS = """els => els.map(e => ({
    href: e.getAttribute('href'),
    labels: Array.from(e.querySelectorAll('[aria-label]')).map(x => x.getAttribute('aria-label')),
    alt: (e.querySelector('img') || {}).alt || ''
}))"""


def grid_kind(item: dict) -> str:
    labels = " ".join(item.get("labels") or []).lower()
    if "/reel/" in (item.get("href") or "") or any(w in labels for w in REEL_LABELS):
        return "reel"
    if any(w in labels for w in OTHER_LABELS):
        return "other"
    return "plain"


class WebLoginRequired(Exception):
    pass


class WebUnavailable(Exception):
    pass


def short(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    return (parts.path + ("?" + urllib.parse.unquote(parts.query) if parts.query else ""))[:90]


class Session:
    def __init__(self, page, base: str, debug_dir: Path):
        self.page = page
        self.base = base
        self.debug_dir = debug_dir
        self.found: dict[str, Reel] = {}
        self.reading = ""
        self.shots = 0
        self.caption_reads = set()
        page.on("response", self._on_response)

    def _add(self, reels: dict[str, Reel]) -> int:
        new = 0
        for code, reel in reels.items():
            if code not in self.found:
                self.found[code] = reel
                new += 1
            else:
                old = self.found[code]
                old.views = old.views or reel.views
                if old.likes is None:
                    old.likes = reel.likes
                old.author = old.author or reel.author
                old.caption = old.caption or reel.caption
                old.hint = old.hint or reel.hint
                old.video = old.video if old.video is not None else reel.video
        return new

    async def _on_response(self, response):
        try:
            if "json" not in response.headers.get("content-type", ""):
                return
            payload = await response.json()
        except Exception:
            return
        found: dict[str, Reel] = {}
        collect_media(payload, found)
        if self.reading:
            found = {c: r for c, r in found.items() if c == self.reading}
        if found:
            log.info("Браузер: ответ %s, рилсов в нем: %d", short(response.url), len(found))
            self._add(found)

    async def _check_login(self):
        if "/accounts/login" in self.page.url or "/challenge" in self.page.url:
            raise WebLoginRequired(self.page.url)

    async def collect(self, url: str, scrolls: int = 3) -> int:
        before = len(self.found)
        log.info("Браузер: открываю %s", short(url))
        await self.page.goto(url, wait_until="domcontentloaded", timeout=45000)
        await self.page.wait_for_timeout(3000)
        await self._check_login()
        for i in range(1, scrolls + 1):
            log.info("Браузер: прокручиваю страницу %d из %d", i, scrolls)
            await self.page.mouse.wheel(0, 1800)
            await self.page.wait_for_timeout(random.randint(1500, 2500))
        embedded = await self.page.eval_on_selector_all(
            'script[type="application/json"]', "els => els.map(e => e.textContent)"
        )
        for text in embedded:
            try:
                data = json.loads(text)
            except ValueError:
                continue
            found: dict[str, Reel] = {}
            collect_media(data, found)
            self._add(found)
        items = await self.page.eval_on_selector_all('a[href*="/reel/"], a[href*="/p/"]', GRID_JS)
        kinds = [grid_kind(i) for i in items]
        log.info(
            "Браузер: в сетке %d ссылок: рилсов по значку %d, каруселей %d, без значка %d",
            len(items), kinds.count("reel"), kinds.count("other"), kinds.count("plain"),
        )
        has_icons = "reel" in kinds
        for item, kind in zip(items, kinds):
            if kind == "other" or (kind == "plain" and has_icons):
                continue
            for code in REEL_URL.findall(item.get("href") or ""):
                reel = Reel(code, hint=(item.get("alt") or "").replace("\n", " "))
                reel.video = True if kind == "reel" else None
                self._add({code: reel})
        gained = len(self.found) - before
        log.info("Браузер: на странице новых рилсов: %d, всего: %d", gained, len(self.found))
        if gained <= 1:
            await self.snapshot(url)
        return gained

    async def snapshot(self, url: str):
        self.debug_dir.mkdir(parents=True, exist_ok=True)
        name = re.sub(r"[^\w]+", "_", urllib.parse.unquote(short(url)))[:60]
        path = self.debug_dir / f"{name}.png"
        try:
            await self.page.screenshot(path=str(path))
            log.info("Браузер: страница почти пустая, скриншот: %s", path)
        except Exception:
            log.warning("screenshot failed", exc_info=True)

    async def read_caption(self, reel: Reel):
        self.caption_reads.add(reel.code)
        log.info("Браузер: читаю подпись рилса %s", reel.code)
        self.reading = reel.code
        try:
            await self.page.goto(f"{self.base}/reel/{reel.code}/", wait_until="domcontentloaded", timeout=45000)
            await self.page.wait_for_timeout(random.randint(2200, 3200))
            await self._check_login()
            source = ""
            if not reel.caption:
                embedded = await self.page.eval_on_selector_all(
                    'script[type="application/json"]', "els => els.map(e => e.textContent)"
                )
                for text in embedded:
                    try:
                        data = json.loads(text)
                    except ValueError:
                        continue
                    found: dict[str, Reel] = {}
                    collect_media(data, found)
                    if reel.code in found:
                        self._add({reel.code: found[reel.code]})
                if reel.caption:
                    source = "json"
            if not reel.caption:
                texts = await self.page.evaluate(
                    """() => ({
                        h1: Array.from(document.querySelectorAll('h1')).map(e => e.innerText),
                        og: (document.querySelector('meta[property="og:description"]') || {}).content || '',
                        title: document.title || '',
                        url: location.href
                    })"""
                )
                text = ""
                for value in texts["h1"]:
                    if len(value) > len(text):
                        text = value
                source = "h1" if text else ""
                if not text:
                    quoted = OG_QUOTED.search(texts["og"]) or OG_QUOTED.search(texts["title"])
                    if quoted:
                        text, source = quoted.group(1), "og"
                reel.caption = text.replace("\n", " ").strip()
                if not reel.author:
                    match = OG_AUTHOR.match(texts["title"]) or OG_USER.search(texts["og"])
                    reel.author = match.group(1).strip() if match else ""
                if reel.video is None:
                    reel.video = "/reel/" in texts["url"] or None
            log.info(
                "Браузер: подпись рилса %s (%s): %s",
                reel.code, source or "не найдена", (reel.caption[:70] or "-"),
            )
            if not reel.caption and self.shots < 2:
                self.shots += 1
                await self.snapshot(f"{self.base}/reel/{reel.code}/")
        finally:
            self.reading = ""


    async def capture_frames(self, reel: Reel) -> list[bytes]:
        # Read only the requested reel, not adjacent feed videos.
        if reel.code not in REEL_URL.findall(self.page.url):
            if reel.code not in self.caption_reads:
                await self.read_caption(reel)
            else:
                await self.page.goto(f"{self.base}/reel/{reel.code}/", wait_until="domcontentloaded", timeout=45000)
                await self._check_login()
        self.reading = reel.code
        try:
            if reel.code not in REEL_URL.findall(self.page.url):
                raise RuntimeError(f"unexpected reel URL: {self.page.url}")
            await self.page.locator("video:visible").first.wait_for(timeout=12000)
            videos = self.page.locator("video:visible")
            # Select the dominant visible video, not preloaded adjacent reels.
            candidates = []
            for i in range(await videos.count()):
                item = videos.nth(i)
                area = await item.evaluate("v => { const r=v.getBoundingClientRect(); return Math.max(0,Math.min(r.right,innerWidth)-Math.max(r.left,0))*Math.max(0,Math.min(r.bottom,innerHeight)-Math.max(r.top,0)); }")
                if area > 0:
                    candidates.append((area, i))
            candidates.sort(reverse=True)
            if not candidates or (len(candidates)>1 and candidates[1][0] >= candidates[0][0]*.8):
                raise RuntimeError(f"ambiguous visible videos: {candidates}")
            video = videos.nth(candidates[0][1])
            await video.evaluate("v => v.pause()")
            for _ in range(20):
                if await video.evaluate("v => v.readyState >= 2 && Number.isFinite(v.duration) && v.duration > 0"):
                    break
                await self.page.wait_for_timeout(500)
            else:
                raise RuntimeError("video metadata not ready")
            frames = []
            for fraction in (.15, .5, .85):
                await video.evaluate("""(v, fraction) => new Promise((resolve, reject) => {
                    const target = v.duration * fraction;
                    const timer = setTimeout(() => reject(Error('seek timeout')), 8000);
                    const done = () => { clearTimeout(timer); resolve(); };
                    if (Math.abs(v.currentTime - target) < .05 && v.readyState >= 2) return done();
                    v.addEventListener('seeked', done, {once: true});
                    v.currentTime = target;
                })""", fraction)
                await self.page.wait_for_timeout(300)
                frames.append(await video.screenshot(type="jpeg", quality=70, timeout=5000))
            log.info("Браузер: %s получено кадров: %d", reel.code, len(frames))
            return frames
        finally:
            self.reading = ""


class WebReels:
    def __init__(
        self,
        profile_dir: Path,
        headless: bool = False,
        slow_mo: int = 250,
        channel: str = "",
        base: str = BASE,
    ):
        self.profile_dir = profile_dir
        self.headless = headless
        self.slow_mo = slow_mo
        self.channel = channel
        self.base = base
        self.lock = asyncio.Lock()

    @asynccontextmanager
    async def open(self):
        try:
            from playwright.async_api import async_playwright
        except ImportError as e:
            raise WebUnavailable("playwright не установлен") from e
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        async with async_playwright() as pw:
            try:
                context = await pw.chromium.launch_persistent_context(
                    str(self.profile_dir),
                    headless=self.headless,
                    slow_mo=self.slow_mo,
                    channel=self.channel or None,
                    viewport={"width": 1280, "height": 900},
                    locale="ru-RU",
                    timezone_id="Europe/Moscow",
                )
            except Exception as e:
                raise WebUnavailable(str(e).splitlines()[0]) from e
            try:
                page = context.pages[0] if context.pages else await context.new_page()
                yield Session(page, self.base, self.profile_dir.parent / "debug")
            finally:
                await context.close()


async def login(web: WebReels):
    async with web.open() as session:
        await session.page.goto(f"{web.base}/accounts/login/")
        print("Войдите в Instagram в открывшемся окне. Когда увидите ленту, вернитесь сюда и нажмите Enter.")
        await asyncio.to_thread(input)
    print("Сессия сохранена в", web.profile_dir)


async def search(web: WebReels, query: str):
    async with web.open() as session:
        await session.collect(f"{web.base}/explore/search/keyword/?q={urllib.parse.quote(query)}")
        reels = list(session.found.values())
        print(f"\nНайдено рилсов: {len(reels)}")
        for reel in reels[:5]:
            if not reel.caption:
                await session.read_caption(reel)
        for reel in reels:
            print(f"  {reel.url}  просмотров: {reel.views or '?'}  @{reel.author or '?'}  {reel.caption[:70]}")


def main():
    from ..config import config

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    web = WebReels(config.browser_dir, config.ref_headless, config.ref_slow_mo, config.ref_browser_channel)
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "login":
        web.headless = False
        asyncio.run(login(web))
    elif command == "search" and len(sys.argv) > 2:
        asyncio.run(search(web, " ".join(sys.argv[2:])))
    else:
        print("python -m app.tz.web login\npython -m app.tz.web search фен")


if __name__ == "__main__":
    main()
