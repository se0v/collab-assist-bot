import asyncio
import copy
import json
from dataclasses import dataclass, field
from html import escape
from .tz.links import reel_codes
from .tz.generate import clean_request
import logging
import re
from datetime import datetime

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import BufferedInputFile, Message

from .config import config
from .tz import (
    TZ,
    DocDownloadError,
    ExampleStore,
    Generator,
    NotAProduct,
    apply_defaults,
    docx_to_text,
    WebReels,
    download_gdoc,
    find_references,
    gdoc_ids,
    render,
)

log = logging.getLogger(__name__)
router = Router()
generator = Generator(config.llm_base_url, config.llm_api_key, config.llm_model, config.llm_project)
store = ExampleStore(config.examples_dir)
web = WebReels(config.browser_dir, config.ref_headless, config.ref_slow_mo, config.ref_browser_channel)

HELP = """Напишите, для какого товара нужно ТЗ, например:
<code>ТЗ по выпрямителю</code>
<code>нужно ТЗ на фен Cosmolex, 3 насадки, ионизация, промокод HAIR10</code>

Чем больше деталей о товаре, тем точнее тезисы. Референсы бот подбирает сам, рилсы ищет в Instagram через браузер. Свои ссылки на рилсы можно добавить в то же сообщение, тогда бот использует только их.

База примеров: пришлите готовые ТЗ файлами .docx или ссылками на Google Документы (с доступом по ссылке). Бот будет писать новые ТЗ в их стиле.
/examples - список примеров, /delete 3 - удалить пример №3 (неактуальные примеры ТЗ важно удалять)

Поиск блогеров: /search"""

pending: dict[int, tuple[list[str], asyncio.Task]] = {}


def is_allowed(message: Message) -> bool:
    if not config.allowed_users:
        return True
    return message.from_user is not None and message.from_user.id in config.allowed_users


def make_filename(tz: TZ) -> str:
    parts = ["ТЗ", tz.brand, tz.product, datetime.now().strftime("%d.%m.%Y")]
    clean = [re.sub(r"[^\w\-.]+", "_", p).strip("_") for p in parts if p]
    return "_".join(clean) + ".docx"


async def add_example(data: bytes) -> str | None:
    text = await asyncio.to_thread(docx_to_text, data)
    if len(text) < 50:
        return None
    product = await generator.detect_product(text)
    store.add(product, text)
    return product


@router.message(CommandStart())
@router.message(Command("help"))
async def cmd_help(message: Message):
    if is_allowed(message):
        await message.answer(HELP)


@router.message(Command("id"))
async def cmd_id(message: Message):
    await message.answer(f"Ваш ID: <code>{message.from_user.id}</code>")


@router.message(Command("examples"))
async def cmd_examples(message: Message):
    if not is_allowed(message):
        return
    items = store.items()
    if not items:
        await message.answer("База примеров пуста. Пришлите ТЗ файлом .docx или ссылкой на Google Документ")
        return
    lines = [f"{i}. <b>{e.product}</b> - {e.text[:60].replace(chr(10), ' ')}..." for i, e in enumerate(items, start=1)]
    await message.answer("Примеры ТЗ:\n" + "\n".join(lines)[:3900])


@router.message(Command("delete"))
async def cmd_delete(message: Message, command: CommandObject):
    if not is_allowed(message):
        return
    if not command.args or not command.args.strip().isdigit():
        await message.answer("Укажите номер из /examples, например: <code>/delete 3</code>")
        return
    item = store.delete(int(command.args.strip()))
    if item is None:
        await message.answer("Нет примера с таким номером, посмотрите /examples")
    else:
        await message.answer(f"Удалил пример: {item.product}")


@router.message(F.document)
async def on_document(message: Message):
    if not is_allowed(message):
        return
    name = message.document.file_name or ""
    if not name.lower().endswith(".docx"):
        await message.answer("Примеры принимаю только в формате .docx")
        return
    try:
        file = await message.bot.download(message.document)
        product = await add_example(file.read())
    except Exception:
        log.exception("failed to add example %s", name)
        await message.answer(f"Не получилось прочитать {name}")
        return
    if product is None:
        await message.answer(f"В файле {name} почти нет текста, пропускаю")
    else:
        await message.answer(f"Добавил пример: <b>{product}</b> ({name})")


@dataclass
class ReferenceSession:
    tz: TZ
    excluded: set[str] = field(default_factory=set)
    feedback: str = ""
    message_id: int = 0
    busy: bool = False
    strict_search: bool | None = None


reference_sessions: dict[tuple[int, int], ReferenceSession] = {}


def reference_key(message: Message):
    return (message.chat.id, message.from_user.id)


async def send_reference_doc(message: Message, session: ReferenceSession):
    data = await asyncio.to_thread(render, session.tz)
    lines = [f"Референсы: {len(session.tz.references)}"]
    lines += [f"{i}. {escape(url)}" for i, url in enumerate(session.tz.references, 1)]
    lines.append("Ответьте на этот файл или используйте /refs для правок.")
    caption = "\n".join(lines)
    if len(caption) > 1000:
        caption = f"Референсы: {len(session.tz.references)}. Номера соответствуют порядку в ТЗ. /refs — правки."
    sent = await message.answer_document(BufferedInputFile(data, filename=make_filename(session.tz)), caption=caption)
    session.message_id = sent.message_id


@router.message(Command("refs"))
async def cmd_refs(message: Message, command: CommandObject):
    if is_allowed(message):
        await refine_references(message, command.args or "")


def is_reference_reply(message: Message):
    session = reference_sessions.get(reference_key(message)) if message.from_user else None
    return bool(session and message.reply_to_message and message.reply_to_message.message_id == session.message_id)


@router.message(F.text, is_reference_reply)
async def reply_refs(message: Message):
    if is_allowed(message):
        await refine_references(message, message.text or "")


async def refine_references(message: Message, text: str):
    session = reference_sessions.get(reference_key(message))
    if not session or not text.strip():
        await message.answer("Сначала создайте ТЗ. Пример: /refs удали второй и найди ещё три")
        return
    if session.busy:
        await message.answer("Предыдущая правка ещё выполняется.")
        return
    session.busy = True
    status = None
    try:
        status = await message.answer("Уточняю референсы..")
        more_request = re.fullmatch(
            r"(?:еще|ещё)(?:\s+(\d+))?",
            text.strip(),
            re.IGNORECASE
        )

        if more_request:
            count = (
                int(more_request.group(1))
                if more_request.group(1)
                else config.ref_count
            )

            action = {
                "remove": [],
                "keep": None,
                "add": count,
                "criteria": ""
            }
        else:
            action = await generator._ask_twice(
                'Разбери правку списка референсов. Верни JSON: {"remove": [номера с 1], "keep": null или [номера с 1], "add": число новых роликов, "criteria": "новые критерии поиска или пустая строка"}. Замена означает удаление и поиск такого же количества новых. Удаление само по себе не означает поиск. Не меняй текст ТЗ. Если запрос неясен, верни {"unclear": true}.',
                json.dumps({"product": session.tz.product, "references": session.tz.references, "request": text}, ensure_ascii=False))
        if action.get("unclear") or not all(k in action for k in ("remove", "keep", "add", "criteria")):
            raise ValueError("unclear feedback")
        old = session.tz.references
        remove, keep, count, criteria = (action[k] for k in ("remove", "keep", "add", "criteria"))
        for indices in (remove, keep if keep is not None else []):
            if not isinstance(indices, list) or any(type(i) is not int or not 1 <= i <= len(old) for i in indices):
                raise ValueError("invalid reference index")
        if type(count) is not int or not 0 <= count <= 20 or not isinstance(criteria, str):
            raise ValueError("invalid feedback")
        updated = copy.deepcopy(session)
        updated.tz.references = [url for i, url in enumerate(old, 1) if i not in remove and (keep is None or i in keep)]
        updated.excluded.update(code for url in old for code in reel_codes(url))
        if criteria.strip():
            updated.feedback = (updated.feedback + "\n" + criteria.strip()).strip()[-4000:]
        if count:
            async def progress(t):
                try:
                    await status.edit_text(t)
                except TelegramBadRequest:
                    pass
            refs = await find_references(web, generator, updated.tz, progress, config.ref_min_views, count, config.ref_tail, excluded_codes=updated.excluded, feedback=updated.feedback, strict_search=updated.strict_search)
            updated.tz.references.extend(refs.urls)
            if len(refs.urls) < count:
                await message.answer(f"Найдено новых: {len(refs.urls)} из {count}.")
        updated.busy = False
        await send_reference_doc(message, updated)
        reference_sessions[reference_key(message)] = updated
        await status.edit_text("Референсы обновлены. Текст ТЗ сохранён.")
    except Exception:
        log.exception("reference feedback failed")
        await message.answer("Не удалось обработать правку. Уточните номера и действие. Предыдущий список сохранён.")
    finally:
        session.busy = False



@router.message(F.text | F.caption)
async def on_text(message: Message):
    if not is_allowed(message):
        return
    text = (message.text or message.caption or "").strip()
    if not text or text.startswith("/"):
        return

    if re.fullmatch(
        r"(?:еще|ещё)(?:\s+(\d+))?",
        text,
        re.IGNORECASE
    ):
        await refine_references(message, text)
        return

    uid = message.from_user.id
    if uid in pending:
        parts, task = pending[uid]
        task.cancel()
        parts.append(text)
    else:
        parts = [text]
    pending[uid] = (parts, asyncio.create_task(process_later(message, uid)))


async def import_gdocs(message: Message, ids: list[str]):
    status = await message.answer(f"Загружаю документы: {len(ids)}..")
    added, failed = [], 0
    for doc_id in ids:
        try:
            product = await add_example(await download_gdoc(doc_id))
        except DocDownloadError:
            failed += 1
            continue
        except Exception:
            log.exception("failed to import gdoc %s", doc_id)
            failed += 1
            continue
        if product:
            added.append(product)
        else:
            failed += 1
    lines = [f"Добавлено примеров: {len(added)}"] + [f"- {p}" for p in added]
    if failed:
        lines.append(f"Не удалось открыть: {failed}. Проверьте, что доступ открыт всем, у кого есть ссылка")
    await status.edit_text("\n".join(lines))


async def process_later(message: Message, uid: int):
    try:
        await asyncio.sleep(config.merge_window)
    except asyncio.CancelledError:
        return

    parts, _ = pending.pop(uid, ([], None))
    text = "\n".join(parts)

    ids = gdoc_ids(text)
    if ids:
        await import_gdocs(message, ids)
        return

    status = await message.answer("Пишу ТЗ..")

    async def progress(t: str):
        try:
            await status.edit_text(t)
        except TelegramBadRequest:
            pass

    try:
        examples = store.pick(text, config.examples_per_request)
        tz = apply_defaults(await generator.generate(text, examples), config.default_brand)
        product_request = re.split(r"[,;\n]", clean_request(text), maxsplit=1)[0]
        strict_search = len(re.findall(r"[^\W_]+", product_request)) >= 2
        caption = ""
        if not tz.references and config.ref_search:
            try:
                refs = await find_references(
                    web, generator, tz, progress, config.ref_min_views, config.ref_count, config.ref_tail,
                    strict_search=strict_search,
                )
                tz.references = refs.urls
                caption = refs.summary()
            except Exception:
                log.exception("references failed")
                caption = "Референсы не добавились из-за ошибки, подробности в логе."
        session = ReferenceSession(tz, strict_search=strict_search)
        await send_reference_doc(message, session)
        reference_sessions[reference_key(message)] = session
        if caption:
            await message.answer(escape(caption))
        await status.delete()
    except NotAProduct:
        await status.edit_text("Не понял, для какого товара нужно ТЗ. Пример: <code>ТЗ по выпрямителю</code>")
    except Exception:
        log.exception("failed to build tz")
        await status.edit_text("Не получилось собрать ТЗ, попробуйте еще раз")