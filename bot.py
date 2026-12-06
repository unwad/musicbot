"""
Телеграм-бот: меняет название и/или обложку у нескольких треков (до 10) сразу.

Установка:   pip install aiogram mutagen pillow
Запуск:      BOT_TOKEN=123:ABC python music_bot.py
(Windows PowerShell:  $env:BOT_TOKEN="123:ABC"; python music_bot.py)

Необязательно, для файлов больше 20 МБ — локальный Bot API сервер:
             LOCAL_API=http://localhost:8081
"""
import asyncio
import base64
import io
import logging
import mimetypes
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import mutagen
from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.filters import Command
from aiogram.types import (BufferedInputFile, CallbackQuery, FSInputFile,
                           InlineKeyboardButton, InlineKeyboardMarkup, Message)
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, ID3NoHeaderError, TIT2
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis
from mutagen.wave import WAVE
from PIL import Image, ImageOps

TOKEN = os.environ["BOT_TOKEN"]
LOCAL_API = os.getenv("LOCAL_API")
MAX_TRACKS = 10

AUDIO_EXT = {".mp3", ".m4a", ".mp4", ".m4b", ".aac", ".flac", ".ogg", ".oga",
             ".opus", ".wav", ".wma", ".aiff", ".aif", ".ape", ".wv", ".amr", ".mka"}

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("musicbot")


# ───────────────────────── состояние пользователя ─────────────────────────
@dataclass
class Track:
    msg_id: int
    file_id: str
    name: str            # имя файла
    ext: str
    title: str | None    # название, которое прислал Telegram
    performer: str | None
    duration: int | None


@dataclass
class Session:
    tracks: list[Track] = field(default_factory=list)
    titles: list[str] | None = None      # новые названия (None = не менять)
    cover_embed: bytes | None = None     # обложка для записи в файл
    cover_thumb: bytes | None = None     # миниатюра для Telegram
    awaiting: str | None = None          # "title" | "cover"
    overflow: int = 0
    busy: bool = False
    panel_task: asyncio.Task | None = None


sessions: dict[int, Session] = {}


def get_session(uid: int) -> Session:
    return sessions.setdefault(uid, Session())


# ───────────────────────── работа с картинкой ─────────────────────────
def to_jpeg(data: bytes, max_side: int, max_bytes: int | None = None) -> bytes:
    img = Image.open(io.BytesIO(data))
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        bg = Image.new("RGB", img.size, (255, 255, 255))
        bg.paste(img, mask=img.split()[-1])
        img = bg
    else:
        img = img.convert("RGB")
    img.thumbnail((max_side, max_side))
    quality = 92
    while True:
        out = io.BytesIO()
        img.save(out, "JPEG", quality=quality, optimize=True)
        if not max_bytes or out.tell() <= max_bytes or quality <= 40:
            return out.getvalue()
        quality -= 10


# ───────────────────────── работа с тегами ─────────────────────────
def read_info(path: Path):
    title = artist = duration = None
    try:
        f = mutagen.File(path, easy=True)
        if f is not None:
            if f.tags:
                title = (f.tags.get("title") or [None])[0]
                artist = (f.tags.get("artist") or [None])[0]
            if f.info and getattr(f.info, "length", None):
                duration = int(f.info.length)
    except Exception:
        pass
    return title, artist, duration


def _apply_id3(tags, title, cover):
    if title:
        tags.delall("TIT2")
        tags.add(TIT2(encoding=3, text=title))
    if cover:
        tags.delall("APIC")
        tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover))


def _picture(cover: bytes) -> Picture:
    pic = Picture()
    pic.type = 3
    pic.mime = "image/jpeg"
    pic.desc = "Cover"
    pic.data = cover
    return pic


def write_tags(path: Path, title: str | None, cover: bytes | None) -> bool:
    """Пишет теги внутрь файла. Определяет формат по содержимому, а не по расширению."""
    if not title and not cover:
        return True
    try:
        f = mutagen.File(path)
        if isinstance(f, MP3):
            try:
                tags = ID3(path)
            except ID3NoHeaderError:
                tags = ID3()
            _apply_id3(tags, title, cover)
            tags.save(path, v2_version=3)
        elif isinstance(f, WAVE):
            if f.tags is None:
                f.add_tags()
            _apply_id3(f.tags, title, cover)
            f.save()
        elif isinstance(f, FLAC):
            if title:
                f["title"] = title
            if cover:
                f.clear_pictures()
                f.add_picture(_picture(cover))
            f.save()
        elif isinstance(f, MP4):
            if f.tags is None:
                f.add_tags()
            if title:
                f["\xa9nam"] = [title]
            if cover:
                f["covr"] = [MP4Cover(cover, imageformat=MP4Cover.FORMAT_JPEG)]
            f.save()
        elif isinstance(f, (OggVorbis, OggOpus)):
            if title:
                f["title"] = [title]
            if cover:
                f["metadata_block_picture"] = [
                    base64.b64encode(_picture(cover).write()).decode("ascii")]
            f.save()
        else:
            return False
        return True
    except Exception:
        log.exception("Не удалось записать теги в %s", path)
        return False


# ───────────────────────── вспомогательное ─────────────────────────
def safe_name(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|\r\n]+', " ", s).strip()[:120] or "track"


def is_audio_doc(m: Message) -> bool:
    d = m.document
    if not d:
        return False
    return (d.mime_type or "").startswith("audio/") or \
        Path(d.file_name or "").suffix.lower() in AUDIO_EXT


def guess_ext(file_name: str | None, mime: str | None) -> str:
    ext = Path(file_name or "").suffix.lower()
    if ext:
        return ext
    return mimetypes.guess_extension(mime or "") or ".mp3"


def kb(s: Session) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✏️ Названия", callback_data="title"),
         InlineKeyboardButton(text="🖼 Обложка", callback_data="cover")],
        [InlineKeyboardButton(text="🚀 Применить", callback_data="run")],
        [InlineKeyboardButton(text="🗑 Сбросить всё", callback_data="clear")],
    ])


def panel_text(s: Session) -> str:
    lines = [f"Треков: {len(s.tracks)}/{MAX_TRACKS}"]
    for i, t in enumerate(s.tracks, 1):
        new = None
        if s.titles:
            new = s.titles[i - 1] if len(s.titles) == len(s.tracks) else s.titles[0]
            if new == "-":
                new = None
        cur = f"{t.performer + ' — ' if t.performer else ''}{t.title or Path(t.name).stem}"
        lines.append(f"{i}. {cur}" + (f"  →  {new}" if new else ""))
    lines.append("")
    lines.append("Названия: " + ("заданы ✅" if s.titles else "не меняю"))
    lines.append("Обложка: " + ("задана ✅" if s.cover_embed else "не меняю"))
    if s.overflow:
        lines.append(f"\n⚠️ {s.overflow} трек(ов) не добавлено — лимит {MAX_TRACKS}.")
    return "\n".join(lines)


async def send_panel(message: Message, s: Session):
    await message.answer(panel_text(s), reply_markup=kb(s))


def schedule_panel(message: Message, s: Session):
    """Показываем панель один раз после того, как пришла пачка файлов."""
    if s.panel_task and not s.panel_task.done():
        s.panel_task.cancel()

    async def later():
        await asyncio.sleep(1.5)
        await send_panel(message, s)

    s.panel_task = asyncio.create_task(later())


# ───────────────────────── обработчики ─────────────────────────
dp = Dispatcher()


@dp.message(Command("start", "help"))
async def cmd_start(m: Message):
    await m.answer(
        "Привет! Пришли мне до 10 треков (любые аудиофайлы — как музыку или как файл).\n\n"
        "Дальше можно:\n"
        "• ✏️ задать новые названия\n"
        "• 🖼 прислать новую обложку (картинкой)\n"
        "• 🚀 применить — и я пришлю треки обратно\n\n"
        "/reset — начать заново")


@dp.message(Command("reset", "new"))
async def cmd_reset(m: Message):
    sessions.pop(m.from_user.id, None)
    await m.answer("Сбросила. Присылай новые треки 🎵")


async def add_track(m: Message, t: Track):
    s = get_session(m.from_user.id)
    if s.busy:
        await m.answer("Подожди, я ещё обрабатываю предыдущую пачку.")
        return
    if len(s.tracks) >= MAX_TRACKS:
        s.overflow += 1
    else:
        s.tracks.append(t)
        s.tracks.sort(key=lambda x: x.msg_id)
    schedule_panel(m, s)


@dp.message(F.audio)
async def on_audio(m: Message):
    a = m.audio
    await add_track(m, Track(
        msg_id=m.message_id, file_id=a.file_id,
        name=a.file_name or f"track_{m.message_id}",
        ext=guess_ext(a.file_name, a.mime_type),
        title=a.title, performer=a.performer, duration=a.duration))


@dp.message(F.document & F.func(is_audio_doc))
async def on_audio_doc(m: Message):
    d = m.document
    await add_track(m, Track(
        msg_id=m.message_id, file_id=d.file_id,
        name=d.file_name or f"track_{m.message_id}",
        ext=guess_ext(d.file_name, d.mime_type),
        title=None, performer=None, duration=None))


async def set_cover(m: Message, file_id: str):
    s = get_session(m.from_user.id)
    try:
        bio = await m.bot.download(file_id)
        raw = bio.read()
        s.cover_embed = await asyncio.to_thread(to_jpeg, raw, 1200)
        s.cover_thumb = await asyncio.to_thread(to_jpeg, raw, 320, 190_000)
    except Exception:
        log.exception("cover")
        await m.answer("Не получилось прочитать эту картинку 😕 Попробуй другую.")
        return
    s.awaiting = None
    await send_panel(m, s)


@dp.message(F.photo)
async def on_photo(m: Message):
    await set_cover(m, m.photo[-1].file_id)


@dp.message(F.document & F.document.mime_type.startswith("image/"))
async def on_image_doc(m: Message):
    await set_cover(m, m.document.file_id)


@dp.message(F.text & ~F.text.startswith("/"))
async def on_text(m: Message):
    s = get_session(m.from_user.id)
    if s.awaiting != "title":
        await m.answer("Сначала нажми «✏️ Названия» в панели (или пришли треки).")
        return
    lines = [x.strip() for x in m.text.splitlines() if x.strip()]
    if not s.tracks:
        await m.answer("Сначала пришли треки.")
        return
    if len(lines) not in (1, len(s.tracks)):
        await m.answer(f"Нужно либо 1 строка (для всех), либо ровно {len(s.tracks)} строк — "
                       f"по одной на трек. Сейчас строк: {len(lines)}. Пришли ещё раз.")
        return
    s.titles = lines
    s.awaiting = None
    await send_panel(m, s)


@dp.callback_query(F.data == "title")
async def cb_title(c: CallbackQuery):
    s = get_session(c.from_user.id)
    if not s.tracks:
        await c.answer("Сначала пришли треки", show_alert=True)
        return
    s.awaiting = "title"
    await c.message.answer(
        "Пришли новые названия одним сообщением — по строке на трек, в том порядке, "
        "как в списке выше.\n«-» вместо названия — оставить старое.\n"
        "Одна строка — это название для всех треков.")
    await c.answer()


@dp.callback_query(F.data == "cover")
async def cb_cover(c: CallbackQuery):
    get_session(c.from_user.id).awaiting = "cover"
    await c.message.answer("Пришли картинку (можно как фото или как файл).")
    await c.answer()


@dp.callback_query(F.data == "clear")
async def cb_clear(c: CallbackQuery):
    sessions.pop(c.from_user.id, None)
    await c.message.answer("Сбросила. Присылай новые треки 🎵")
    await c.answer()


@dp.callback_query(F.data == "run")
async def cb_run(c: CallbackQuery):
    s = get_session(c.from_user.id)
    if s.busy:
        await c.answer("Уже обрабатываю…")
        return
    if not s.tracks:
        await c.answer("Сначала пришли треки", show_alert=True)
        return
    if not s.titles and not s.cover_embed:
        await c.answer("Задай новые названия и/или обложку", show_alert=True)
        return
    await c.answer()
    s.busy = True
    try:
        await process(c.message, c.bot, s)
    finally:
        s.busy = False


# ───────────────────────── основная обработка ─────────────────────────
async def process(msg: Message, bot: Bot, s: Session):
    chat_id = msg.chat.id
    status = await msg.answer("Обрабатываю… ⏳")
    tmp = Path(tempfile.mkdtemp(prefix="musicbot_"))
    ok, errors, no_tags = 0, [], []
    try:
        for i, t in enumerate(s.tracks):
            label = f"{i + 1}. {t.title or t.name}"
            try:
                path = tmp / f"{i}{t.ext}"
                await bot.download(t.file_id, destination=path)

                new_title = None
                if s.titles:
                    raw = s.titles[i] if len(s.titles) == len(s.tracks) else s.titles[0]
                    new_title = None if raw == "-" else raw

                tag_title, tag_artist, dur = await asyncio.to_thread(read_info, path)
                if not await asyncio.to_thread(write_tags, path, new_title, s.cover_embed):
                    no_tags.append(label)

                title = new_title or t.title or tag_title or Path(t.name).stem
                performer = t.performer or tag_artist
                fname = safe_name(f"{performer} - {title}" if performer else title) + t.ext

                def thumb():
                    return BufferedInputFile(s.cover_thumb, "cover.jpg") if s.cover_thumb else None

                try:
                    await bot.send_audio(
                        chat_id, FSInputFile(path, filename=fname),
                        title=title, performer=performer,
                        duration=dur or t.duration, thumbnail=thumb())
                except Exception:
                    log.warning("send_audio не прошёл, отправляю как документ: %s", label)
                    await bot.send_document(
                        chat_id, FSInputFile(path, filename=fname), thumbnail=thumb())
                ok += 1
            except Exception as e:
                log.exception("Ошибка на треке %s", label)
                reason = str(e)
                if "too big" in reason.lower():
                    reason = "файл слишком большой для Bot API (лимит 20 МБ на скачивание)"
                errors.append(f"{label} — {reason[:150]}")
            finally:
                for p in tmp.glob(f"{i}.*"):
                    p.unlink(missing_ok=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    report = [f"Готово: {ok} из {len(s.tracks)} ✅"]
    if no_tags:
        report.append("\nТеги внутри файла записать не удалось (название и обложка "
                      "в Telegram всё равно применены):\n" + "\n".join(no_tags))
    if errors:
        report.append("\n❌ Не обработаны:\n" + "\n".join(errors))
    await status.edit_text("\n".join(report))

    sessions[msg.chat.id] = Session()   # чистая сессия для следующей пачки


async def main():
    if LOCAL_API:
        api = TelegramAPIServer.from_base(LOCAL_API, is_local=True)
        session = AiohttpSession(api=api, timeout=600)
    else:
        session = AiohttpSession(timeout=600)
    bot = Bot(TOKEN, session=session)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
