import logging
import random
import re
import urllib.parse
from dataclasses import dataclass, field

from .examples import STOP, words
from .generate import Generator
from .links import clean_url, decorated_url
from .model import TZ
from .reels import Reel
from .web import WebLoginRequired, WebReels, WebUnavailable

log = logging.getLogger(__name__)

FILLER = {"для", "под", "при", "над", "без", "или", "все", "его", "ее"}
LIST_MARKS = re.compile(r"(?:\bарт\.|\bартикул|\bозон\s*\d|\bwb\s*\d|\bзолотое яблоко\s*\d)", re.I)
MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
TAGS_AND_URLS = re.compile(r"(?:https?://\S+|[#@][\w.]+)")
MIN_WORDS = 4
POOL_SIZE = 15
MAX_CAPTION_READS = 10
SCROLLS = 3


@dataclass
class Refs:
    urls: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def summary(self) -> str:
        if self.urls:
            return " ".join([f"Референсы: {len(self.urls)} из поиска Instagram."] + self.notes)
        return " ".join(["Референсы не добавил."] + self.notes + ["Добавьте ссылки на рилсы в запрос или повторите позже."])


def stems(tz: TZ) -> list[str]:
    result = []
    for text in [tz.product] + tz.references_keywords:
        for w in words(text):
            if len(w) >= 3 and w not in STOP and w not in FILLER:
                result.append(w if len(w) <= 4 else w[:-2])
    return list(dict.fromkeys(result))


def mentions(caption: str, topic: list[str]) -> bool:
    tokens = words(caption)
    return any(t.startswith(stem) for stem in topic for t in tokens)


def views_ok(reel: Reel, min_views: int) -> bool:
    return reel.views == 0 or reel.views >= min_views


def text_of(reel: Reel) -> str:
    return f"{reel.caption} {reel.hint}"


def plain_words(text: str) -> list[str]:
    text = TAGS_AND_URLS.sub(" ", MD_LINK.sub(r"\1", text))
    return [w for w in words(text) if len(w) >= 3]


def has_substance(reel: Reel) -> bool:
    return not reel.caption or len(plain_words(reel.caption)) >= MIN_WORDS


def thesis_stems(theses: list[str]) -> set[str]:
    result = set()
    for text in theses:
        for w in words(text):
            if len(w) >= 4 and w not in STOP and w not in FILLER:
                result.add(w[:-2] if len(w) > 5 else w)
    return result


def overlap(reel: Reel, stems_: set[str]) -> int:
    tokens = plain_words(text_of(reel))
    return sum(1 for stem in stems_ if any(t.startswith(stem) for t in tokens))


def looks_like_list(reel: Reel) -> bool:
    return len(LIST_MARKS.findall(reel.caption)) >= 2


def build_pool(
    reels: list[Reel], min_views: int, topic: list[str], need: int, theses: list[str] | None = None,
) -> list[Reel]:
    usable = [
        r for r in reels
        if r.video is not False and views_ok(r, min_views) and not looks_like_list(r) and has_substance(r)
    ]
    points = thesis_stems(theses or [])
    exact = [r for r in usable if mentions(text_of(r), topic)]
    exact.sort(key=lambda r: (overlap(r, points), r.views), reverse=True)
    rest = [r for r in usable if r not in exact and r.caption]
    ordered = exact + (rest if len(exact) < need else [])
    per_author: dict[str, int] = {}
    pool = []
    for r in ordered:
        if r.author and per_author.get(r.author, 0) >= 2:
            continue
        per_author[r.author] = per_author.get(r.author, 0) + 1
        pool.append(r)
    return pool[:POOL_SIZE]


def log_stats(reels: list[Reel], pool: list[Reel], min_views: int, topic: list[str]):
    not_video = sum(1 for r in reels if r.video is False)
    low = sum(1 for r in reels if r.video is not False and not views_ok(r, min_views))
    exact = sum(1 for r in reels if r.video is not False and views_ok(r, min_views) and mentions(text_of(r), topic))
    log.info(
        "references: кандидатов %d, с подписью %d, не рилсы %d, мало просмотров %d, упоминают товар %d, в списке для LLM %d",
        len(reels), sum(1 for r in reels if r.caption), not_video, low, exact, len(pool),
    )
    log.info("references: слова темы: %s", ", ".join(topic))


async def collect_candidates(session, tz: TZ, need: int, min_views: int, progress) -> list[Reel]:
    topic = stems(tz)
    queries = tz.references_queries[:3] or [tz.product]
    pages = [(f"Ищу рилсы: «{q}»..", f"{session.base}/explore/search/keyword/?q={urllib.parse.quote(q)}") for q in queries]
    tags = list(dict.fromkeys(tz.references_tags[:3] + [tz.product.replace(" ", "").lower()]))
    pages += [(f"Смотрю хештег #{t}..", f"{session.base}/explore/tags/{urllib.parse.quote(t)}/") for t in tags[:2]]

    def ready() -> bool:
        exact = [r for r in session.found.values() if r.video is not False and mentions(text_of(r), topic)]
        return len(exact) >= need * 2

    for title, url in pages:
        await progress(title)
        await session.collect(url, SCROLLS)
        if ready():
            break

    await progress("Читаю подписи рилсов..")
    unchecked = [r for r in session.found.values() if r.video is not False and not r.caption]
    unchecked.sort(key=lambda r: not mentions(text_of(r), topic))
    for reel in unchecked[:MAX_CAPTION_READS]:
        await session.read_caption(reel)
    return list(session.found.values())


async def find_references(
    web: WebReels, generator: Generator, tz: TZ, progress, min_views: int, count: int, tail: bool = True,
) -> Refs:
    refs = Refs()
    reels: list[Reel] = []
    try:
        async with web.lock:
            async with web.open() as session:
                reels = await collect_candidates(session, tz, count, min_views, progress)
    except WebLoginRequired:
        refs.notes.append("Браузер не вошел в Instagram: выполните python -m app.tz.web login.")
        return refs
    except WebUnavailable as e:
        refs.notes.append(f"Браузер не запустился ({e}).")
        return refs
    except Exception:
        log.exception("references browser failed")
        refs.notes.append("Поиск в браузере упал, подробности в логе.")

    topic = stems(tz)
    pool = build_pool(reels, min_views, topic, count, tz.theses)
    log_stats(reels, pool, min_views, topic)
    if not pool:
        if reels:
            refs.notes.append("Рилсы нашлись, но подходящих по подписи нет.")
        return refs

    lines = [
        f"{i}. @{r.author or '?'} - {(r.caption or r.hint)[:350]} (просмотров: {r.views or 'неизвестно'})"
        for i, r in enumerate(pool, start=1)
    ]
    for line in lines:
        log.info("references: кандидат %s", line)
    order = await generator.pick_refs(tz.product, ", ".join(tz.references_queries or [tz.product]), lines, count, tz.theses)
    log.info("references: LLM выбрал номера %s", "не сработал" if order is None else order)
    picked = pool[:count] if order is None else [pool[i] for i in order][:count]
    rng = random.Random()
    refs.urls = [decorated_url(r.code, rng) if tail else clean_url(r.code) for r in picked]
    return refs
