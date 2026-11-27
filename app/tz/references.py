import logging
import os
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
    usable = [r for r in reels if r.video is not False and views_ok(r, min_views)]
    points = thesis_stems(theses or [])
    usable.sort(key=lambda r: (mentions(text_of(r), topic), overlap(r, points), r.views), reverse=True)
    return usable[:POOL_SIZE]


def log_stats(reels: list[Reel], pool: list[Reel], min_views: int, topic: list[str]):
    not_video = sum(1 for r in reels if r.video is False)
    low = sum(1 for r in reels if r.video is not False and not views_ok(r, min_views))
    exact = sum(1 for r in reels if r.video is not False and views_ok(r, min_views) and mentions(text_of(r), topic))
    log.info(
        "references: кандидатов %d, с подписью %d, не рилсы %d, мало просмотров %d, упоминают товар %d, в списке для LLM %d",
        len(reels), sum(1 for r in reels if r.caption), not_video, low, exact, len(pool),
    )
    log.info("references: слова темы: %s", ", ".join(topic))


async def collect_candidates(session, tz: TZ, generator: Generator, progress):
    plan = await generator.reference_plan(tz.product)
    queries = list(dict.fromkeys([tz.product] + [q for q in plan.get("queries", []) if isinstance(q, str) and q.strip()]))[:7]
    tags = [t for t in plan.get("tags", []) if isinstance(t, str) and re.fullmatch(r"[\w]+", t)][:2]
    pages = [(q, f"{session.base}/explore/search/keyword/?q={urllib.parse.quote(q)}") for q in queries]
    pages += [(f"#{t}", f"{session.base}/explore/tags/{urllib.parse.quote(t)}/") for t in tags]
    log.info("references: точный план для %s: %s", tz.product, [q for q, _ in pages])
    for title, url in pages:
        before = set(session.found)
        await progress(f"Ищу рилсы: {title}..")
        await session.collect(url, SCROLLS)
        yield [r for code, r in session.found.items() if code not in before]


async def find_references(
    web: WebReels, generator: Generator, tz: TZ, progress, min_views: int, count: int, tail: bool = True, *, excluded_codes: set[str] | None = None, feedback: str = "",
) -> Refs:
    refs = Refs()
    approved = []
    target = tz.product + ("\nДополнительные критерии отбора: " + feedback if feedback else "")
    excluded_codes = excluded_codes or set()
    use_vision = os.getenv("REF_USE_VISION", "0").strip().lower() in {"1", "true", "yes", "on"}
    log.info("references: mode=%s", "vision" if use_vision else "caption_only")
    try:
        async with web.lock:
            async with web.open() as session:
                seen = set()
                async for batch in collect_candidates(session, tz, generator, progress):
                    if len(approved) >= count or len(seen) >= 45:
                        break
                    pool = [r for r in batch if r.video is not False and r.code not in seen and r.code not in excluded_codes]
                    pool.sort(key=lambda r: (views_ok(r, min_views), bool(r.caption or r.hint), r.views), reverse=True)
                    attempts_before = len(seen)
                    for offset in range(0, len(pool), 20):
                        if len(seen) - attempts_before >= 6 or len(seen) >= 45 or len(approved) >= count:
                            break
                        group = pool[offset:offset+20]
                        rejected = await generator.screen_captions(target, group)
                        log.info("references: предварительно исключены %s", sorted(rejected))
                        for reel in group:
                            if reel.code in rejected or reel.code in seen:
                                continue
                            if len(seen) >= 45 or len(seen) - attempts_before >= 6 or len(approved) >= count:
                                break
                            seen.add(reel.code)
                            i = len(seen)
                            await progress(f"Проверяю {'кадры' if use_vision else 'описание'} рилса {i}/45..")
                            try:
                                # Match only the exact product phrase in this Reel's own caption.
                                if not reel.caption:
                                    await session.read_caption(reel)
                                product_words = re.findall(r"[^\W_]+", tz.product.lower(), flags=re.UNICODE)
                                caption_words = re.findall(r"[^\W_]+", reel.caption.lower(), flags=re.UNICODE)
                                phrase_found = (
                                    len(product_words) >= 2
                                    and any(
                                        caption_words[i:i + len(product_words)] == product_words
                                        or caption_words[i:i + len(product_words)] == list(reversed(product_words))
                                        for i in range(len(caption_words) - len(product_words) + 1)
                                    )
                                )
                                if not phrase_found:
                                    log.info("references: %s отклонён — нет точной фразы %r в описании", reel.code, tz.product)
                                    continue
                                if use_vision:
                                    frames = await session.capture_frames(reel)
                                    if len(frames) != 3:
                                        log.warning("references: %s insufficient frames", reel.code)
                                        continue
                                    log.info("references: %s sending frames to vision", reel.code)
                                    verdict = await generator.assess_reel(target, reel.caption, frames)
                                else:
                                    if not reel.caption:
                                        await session.read_caption(reel)
                                    if not reel.caption.strip():
                                        continue
                                    # Ignore handles, hashtags and URLs when checking for Russian text.
                                    plain = TAGS_AND_URLS.sub(" ", reel.caption)
                                    if not re.search(r"[А-Яа-яЁё]{2,}", plain):
                                        continue
                                    verdict = await generator.assess_caption_only(target, reel.caption)
                                quality = verdict.get("quality")
                                log.info("references: %s views=%s likes=%s verdict=%s", reel.code, reel.views, reel.likes, verdict)
                                if verdict.get("relevant") is not True or type(quality) not in (int, float) or not 6 <= quality <= 10:
                                    continue
                                # Unknown engagement is neutral, not a rejection.
                                metrics = []
                                if reel.views:
                                    metrics.append(min(reel.views / max(min_views * 5, 1), 1))
                                if reel.likes is not None:
                                    metrics.append(min(reel.likes / 300, 1))
                                    if reel.views:
                                        metrics.append(min(reel.likes / reel.views / .02, 1))
                                score = .75 * quality / 10 + .25 * (sum(metrics) / len(metrics) if metrics else .5)
                                if reel.author and sum(r.author == reel.author for _, r in approved) >= 2:
                                    continue
                                approved.append((score, reel))
                            except WebLoginRequired:
                                raise
                            except Exception:
                                log.warning("references: failed to verify %s", reel.code, exc_info=True)
    except WebLoginRequired:
        refs.notes.append("Браузер не вошел в Instagram: выполните python -m app.tz.web login.")
    except WebUnavailable as e:
        refs.notes.append(f"Браузер не запустился ({e}).")
    except Exception:
        log.exception("references browser failed")
        refs.notes.append("Поиск в браузере упал, подробности в логе.")
    rng = random.Random()
    authors = {}
    for _, reel in sorted(approved, key=lambda item: item[0], reverse=True):
        if len(refs.urls) >= count:
            break
        if reel.author and authors.get(reel.author, 0) >= 2:
            continue
        authors[reel.author] = authors.get(reel.author, 0) + 1
        refs.urls.append(decorated_url(reel.code, rng) if tail else clean_url(reel.code))
    if not refs.urls:
        refs.notes.append("Нет роликов, подтвержденных анализом кадров; проверьте лог." if use_vision else "Нет роликов, подтвержденных по описанию; проверьте лог.")
    return refs
