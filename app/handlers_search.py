import asyncio
import logging
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime

from aiogram import Router, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import BufferedInputFile, Message

from .config import config
from .search.instagram import Profile
from .search.query import SearchQuery
from .handlers_tz import generator, is_allowed
from .search import Instagram, SearchStopped, build_top_message, build_xlsx, parse_query, run_search

log = logging.getLogger(__name__)
router = Router()

ig_ready = (config.ig_username and config.ig_password) or config.ig_sessionid
ig = Instagram(config.ig_settings, config.ig_username, config.ig_password, config.ig_sessionid, config.ig_proxy) if ig_ready else None
lock = asyncio.Lock()


@dataclass
class SearchSession:
    query: SearchQuery
    profiles: list[Profile]
    rejected: set[str] = field(default_factory=set)
    message_ids: set[int] = field(default_factory=set)


sessions: dict[tuple[int, int], SearchSession] = {}


def session_key(message: Message):
    return (message.chat.id, message.from_user.id if message.from_user else 0)


async def publish(message: Message, session: SearchSession):
    result = await message.answer(build_top_message(session.profiles, session.query), disable_web_page_preview=True)
    session.message_ids = {result.message_id}
    if session.profiles:
        name = f"Блогеры_{'_'.join(session.query.terms)[:40]}_{datetime.now():%d.%m.%Y}.xlsx".replace(" ", "_")
        data = await asyncio.to_thread(build_xlsx, session.profiles, session.query)
        doc = await message.answer_document(BufferedInputFile(data, filename=name), caption="Ответьте на этот файл или список для корректировки, либо используйте /refine")
        session.message_ids.add(doc.message_id)
    else:
        hint = await message.answer("Для уточнения ответьте на список или используйте /refine.")
        session.message_ids.add(hint.message_id)


def is_search_reply(message: Message):
    session = sessions.get(session_key(message))
    return bool(session and message.reply_to_message and message.reply_to_message.message_id in session.message_ids)


HELP = """Поиск блогеров по нише.

Первая строка - ниша (слова или хештеги через запятую), дальше фильтры по желанию:
<code>/search уход за кожей, #косметика
подписчики 10к-100к
просмотры от 5к
лимит 30
исключить: психологов, коучей</code>
Можно также написать: отношения, лайфстайл, но без психологов.

Подписчики и просмотры можно задать так: <code>от 10к</code>, <code>до 1 млн</code>, <code>5000-50000</code>.
Просмотры - медиана по последним 12 рилсам.
Поиск идет медленно, чтобы Instagram не заблокировал аккаунт: обычно 5-10 минут"""

STOP_REASONS = {
    "LoginRequired": "Сессия Instagram временно недоступна. Обратитесь к администратору",
    "ChallengeRequired": "Сессия Instagram временно недоступна. Обратитесь к администратору",
}
SLOW_DOWN = "Необходимо притормозить. Показываю, что успел найти. Повторите поиск через 30-60 минут"


@router.message(Command("search"))
async def cmd_search(message: Message, command: CommandObject):
    if not is_allowed(message):
        return
    if ig is None:
        await message.answer("Поиск не настроен")
        return

    query = parse_query(command.args or "")
    if not query.terms:
        await message.answer(HELP)
        return
    if lock.locked():
        await message.answer("Уже идет другой поиск, дождитесь его окончания")
        return

    async with lock:
        status = await message.answer("Запускаю поиск..")

        async def progress(text: str):
            try:
                await status.edit_text(text)
            except TelegramBadRequest:
                pass

        note = ""
        try:
            profiles = await run_search(ig, query, progress, config.search_max_checks, assess=generator.assess_blogger)
        except SearchStopped as e:
            profiles = e.found
            note = STOP_REASONS.get(e.reason, SLOW_DOWN)
        except Exception:
            log.exception("search failed")
            await progress("Поиск нестабилен")
            return

        await progress("Поиск завершен")
        session = SearchSession(query, profiles)
        sessions[session_key(message)] = session
        await publish(message, session)
        if note:
            await message.answer(note)

@router.message(Command("refine"))
async def cmd_refine(message: Message, command: CommandObject):
    await refine(message, command.args or "")


@router.message(F.text, is_search_reply)
async def reply_refine(message: Message):
    await refine(message, message.text or "")


async def refine(message: Message, text: str):
    if not is_allowed(message):
        return
    session = sessions.get(session_key(message))
    if session is None or ig is None:
        await message.answer("Нет активного поиска. Начните с /search.")
        return
    if not text.strip():
        await message.answer("Напишите, например: /refine удали второго и найди ещё 3")
        return
    if lock.locked():
        await message.answer("Дождитесь окончания текущего поиска.")
        return
    async with lock:
        status = await message.answer("Обрабатываю уточнение..")

        async def progress(text):
            try:
                await status.edit_text(text)
            except TelegramBadRequest:
                pass

        try:
            action = await generator.search_feedback(text, session.query, session.profiles)
            if action.get("understood") is not True:
                await progress("Не понял уточнение. Укажите номера, исключения или количество новых блогеров.")
                return
            remove = action.get("remove", [])
            keep = action.get("keep")
            extra = action.get("extra", 0)
            exclude = action.get("exclude", [])
            n = len(session.profiles)
            if (not isinstance(remove, list) or (keep is not None and not isinstance(keep, list))
                    or any(type(i) is not int or not 1 <= i <= n for i in remove + (keep or []))
                    or type(extra) is not int or not 0 <= extra <= 100
                    or not isinstance(exclude, list) or any(not isinstance(x, str) or not x.strip() for x in exclude)):
                await progress("Некорректные номера или параметры. Список не изменён.")
                return
            query = deepcopy(session.query)
            query.exclude = list(dict.fromkeys(query.exclude + [x.strip() for x in exclude]))
            rejected = set(session.rejected)
            retained = []
            for i, p in enumerate(session.profiles, 1):
                if i in remove or (keep is not None and i not in keep):
                    rejected.add(str(p.pk))
                    continue
                if exclude:
                    verdict = await generator.assess_blogger(query.terms, p, exclude=query.exclude)
                    if verdict.get("relevant") is False:
                        rejected.add(str(p.pk))
                        continue
                    if verdict.get("relevant") is not True:
                        raise ValueError("invalid relevance verdict")
                retained.append(p)
            note = ""
            if extra and len(retained) < 100:
                search_query = deepcopy(query)
                search_query.limit = min(extra, 100 - len(retained))
                try:
                    new = await run_search(ig, search_query, progress, config.search_max_checks,
                                           assess=generator.assess_blogger,
                                           skip_ids=rejected | {str(p.pk) for p in session.profiles})
                except SearchStopped as e:
                    new = e.found
                    note = STOP_REASONS.get(e.reason, SLOW_DOWN)
                retained.extend(new)
            updated = SearchSession(query, retained, rejected)
            await publish(message, updated)
            sessions[session_key(message)] = updated
            await progress("Уточнение завершено")
            if note:
                await message.answer(note)
        except Exception:
            log.exception("search refinement failed")
            await progress("Не удалось обработать уточнение. Предыдущий список сохранён.")
