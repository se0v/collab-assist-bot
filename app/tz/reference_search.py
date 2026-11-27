"""Independent diagnostic search; does not modify the bot's reference flow."""
import argparse
import asyncio
import json
import re
from urllib.parse import quote, urlsplit

from .reels import collect_media
from .web import WebReels, GRID_JS, grid_kind
from .links import REEL_URL


def tokens(text):
    text = re.sub(r'https?://\S+|@[\w.]+', ' ', text)
    return set(re.findall(r'[^\W_]+', text.casefold()))


def missing_words(query, caption):
    return sorted(tokens(query) - tokens(caption))


async def own_caption(session, code):
    # Fresh data for this navigation only; never use cached search captions.
    page = session.page
    session.reading = code
    session.found.clear()
    try:
        await page.goto(f'{session.base}/reel/{code}/', wait_until='domcontentloaded', timeout=45000)
        await page.wait_for_timeout(3500)
        await session._check_login()
        if code not in REEL_URL.findall(urlsplit(page.url).path):
            return '', 'unexpected URL'
        found = {}
        for raw in await page.eval_on_selector_all('script[type="application/json"]', 'els => els.map(e => e.textContent)'):
            try:
                collect_media(json.loads(raw), found)
            except (ValueError, TypeError, AttributeError):
                continue
        for source, reel in [('page JSON', found.get(code)), ('network JSON', session.found.get(code))]:
            if reel and reel.caption.strip():
                return reel.caption, source
        return '', 'no caption tied to shortcode'
    finally:
        session.reading = ''


async def search(web, query):
    accepted = []
    async with web.lock:
        async with web.open() as session:
            url = f'{session.base}/explore/search/keyword/?q={quote(query, safe="")}'
            print('SEARCH:', url, '\nREQUIRED:', sorted(tokens(query)), flush=True)
            page = session.page
            await page.goto(url, wait_until='domcontentloaded', timeout=45000)
            await page.wait_for_timeout(3000)
            await session._check_login()
            codes = {}
            for step in range(4):
                items = await page.eval_on_selector_all('main a[href*="/reel/"], main a[href*="/p/"]', GRID_JS)
                for item in items:
                    if grid_kind(item) != 'reel':
                        continue
                    for code in REEL_URL.findall(item.get('href') or ''):
                        codes.setdefault(code, None)
                if len(codes) >= 15 or step == 3:
                    break
                await page.mouse.wheel(0, 1800)
                await page.wait_for_timeout(2000)
                await session._check_login()
            candidates = list(codes)[:15]
            print('CANDIDATES:', candidates, flush=True)
            for i, code in enumerate(candidates, 1):
                link = f'{session.base}/reel/{code}/'
                caption, source = await own_caption(session, code)
                missing = missing_words(query, caption)
                ok = bool(caption.strip()) and not missing
                print(f'\n[{i}/{len(candidates)}] {link}\nSOURCE: {source}\nCAPTION: {caption!r}\nMISSING: {missing}\nRESULT: {"ACCEPT" if ok else "REJECT"}', flush=True)
                if ok:
                    accepted.append(link)
    print('\nSELECTED:', *accepted[:3], sep='\n', flush=True)
    return accepted[:3]


def main():
    from ..config import config
    parser = argparse.ArgumentParser()
    parser.add_argument('query')
    args = parser.parse_args()
    if not tokens(args.query):
        parser.error('empty query')
    web = WebReels(config.browser_dir, False, config.ref_slow_mo, config.ref_browser_channel)
    asyncio.run(search(web, args.query))


if __name__ == '__main__':
    main()
