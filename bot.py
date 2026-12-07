"""
Телеграм-бот: массовая правка тегов и обложки у нескольких треков (до 10) сразу.

Можно менять: название, исполнителя, альбом, год, жанр, обложку.

Переменные окружения:
  BOT_TOKEN  — токен от BotFather (обязательно)
  LOCAL_API  — адрес локального Bot API сервера (необязательно, для файлов > 20 МБ)
  DATA_DIR   — папка для сохранённых обложек (необязательно, по умолчанию «data»)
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
from mutagen.id3 import APIC, ID3, ID3NoHeaderError, TALB, TCON, TDRC, TIT2, TPE1
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis
from mutagen.wave import WAVE
from PIL import Image, ImageOps

TOKEN = os.environ["BOT_TOKEN"]
LOCAL_API = os.getenv("LOCAL_API")
DATA_DIR = Path(os.getenv("DATA_DIR", "data"))
MAX_TRACKS = 10

AUDIO_EXT = {".mp3", ".m4a", ".mp4", ".m4b", ".aac", ".flac", ".ogg", ".oga",
             ".opus", ".wav", ".wma", ".aiff", ".aif", ".ape", ".wv", ".amr", ".mka"}

FIELDS = ("title", "artist", "album", "year", "genre")
PROMPT_NOUN = {
    "title": "новые названия",
    "artist": "исполнителей",
    "album": "названия альбомов",
    "year": "годы выпуска",
    "genre": "жанры",
}
FIELD_LABEL = {"title": "Название", "artist": "Исполнитель", "album": "Альбом",
               "year": "Год", "genre": "Жанр"}

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("musicbot")


# ───────────────────────── состояние ─────────────────────────
@dataclass
class Track:
    msg_id: int
    file_id: str
    name: str
    ext: str
    title: str | None
    performer: str | None
    duration: int | None
    edits: dict = field(default_factory=dict)   # field -> новое значение


@dataclass
class Session:
    tracks: list = field(default_factory=list)
    cover_embed: bytes | None = None
    cover_thumb: bytes | None = None
    awaiting: str | None = None      # "title" | "artist" | ... | "pair" | "cover"
    overflow: int = 0
    busy: bool = False
    panel_task: asyncio.Task | None = None


sessions: dict[int, Session] = {}
saved_covers: dict[int, tuple[bytes, bytes]] = {}


def get_session(uid: int) -> Session:
    return sessions.setdefault(uid, Session())


def cancel_panel(s: Session):
    if s.panel_task and not s.panel_task.done():
        s.panel_task.cancel()


# ───────────────────────── картинки ─────────────────────────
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


def load_saved_cover(uid: int):
    if uid in saved_covers:
        return saved_covers[uid]
    p = DATA_DIR / f"cover_{uid}.jpg"
    try:
        if p.exists():
            raw = p.read_bytes()
            saved_covers[uid] = (to_jpeg(raw, 1200), to_jpeg(raw, 320, 190_000))
            return saved_covers[uid]
    except Exception:
        log.exception("Не удалось загрузить сохранённую обложку")
    return None


def save_cover(uid: int, embed: bytes, thumb: bytes):
    saved_covers[uid] = (embed, thumb)
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        (DATA_DIR / f"cover_{uid}.jpg").write_bytes(embed)
    except Exception:
        log.warning("Не удалось сохранить обложку на диск (останется в памяти)")


def forget_cover(uid: int):
    saved_covers.pop(uid, None)
    try:
        (DATA_DIR / f"cover_{uid}.jpg").unlink(missing_ok=True)
    except Exception:
        pass


# ───────────────────────── теги: чтение ─────────────────────────
def _first(v):
    if isinstance(v, (list, tuple)):
        v = v[0] if v else None
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def read_tags(path: Path) -> dict:
    out = {k: None for k in FIELDS}
    out["duration"] = None
    out["bitrate"] = None
    try:
        f = mutagen.File(path, easy=True)
        if f is None:
            return out
        info = getattr(f, "info", None)
        if info is not None:
            if getattr(info, "length", None):
                out["duration"] = int(info.length)
            if getattr(info, "bitrate", None):
                out["bitrate"] = int(info.bitrate)
        tags = f.tags
        if tags is None:
            return out
        if isinstance(f, WAVE):
            ids = {"title": "TIT2", "artist": "TPE1", "album": "TALB",
                   "year": "TDRC", "genre": "TCON"}
            for k, fid in ids.items():
                fr = tags.get(fid)
                out[k] = _first(fr.text) if fr is not None else None
        else:
            keys = {"title": "title", "artist": "artist", "album": "album",
                    "year": "date", "genre": "genre"}
            for k, key in keys.items():
                out[k] = _first(tags.get(key))
        if out["year"]:
            out["year"] = out["year"][:4]
    except Exception:
        log.exception("read_tags")
    return out


def extract_cover(path: Path) -> bytes | None:
    try:
        f = mutagen.File(path)
        if isinstance(f, (MP3, WAVE)):
            if f.tags:
                pics = f.tags.getall("APIC")
                if pics:
                    return pics[0].data
        elif isinstance(f, FLAC):
            if f.pictures:
                return f.pictures[0].data
        elif isinstance(f, MP4):
            c = (f.tags or {}).get("covr")
            if c:
                return bytes(c[0])
        elif isinstance(f, (OggVorbis, OggOpus)):
            for b64 in f.get("metadata_block_picture", []):
                return Picture(base64.b64decode(b64)).data
    except Exception:
        log.exception("extract_cover")
    return None


# ───────────────────────── теги: запись ─────────────────────────
def _apply_id3(tags, meta: dict, cover: bytes | None):
    frames = {"title": TIT2, "artist": TPE1, "album": TALB, "year": TDRC, "genre": TCON}
    for key, cls in frames.items():
        v = meta.get(key)
        if v:
            tags.delall(cls.__name__)
            tags.add(cls(encoding=3, text=v))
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


def write_tags(path: Path, meta: dict, cover: bytes | None) -> bool:
    """Пишет теги внутрь файла. Формат определяется по содержимому файла."""
    meta = {k: v for k, v in meta.items() if v}
    if not meta and not cover:
        return True
    try:
        f = mutagen.File(path)
        if isinstance(f, MP3):
            try:
                tags = ID3(path)
            except ID3NoHeaderError:
                tags = ID3()
            _apply_id3(tags, meta, cover)
            tags.save(path, v2_version=3)
        elif isinstance(f, WAVE):
            if f.tags is None:
                f.add_tags()
            _apply_id3(f.tags, meta, cover)
            f.save()
        elif isinstance(f, FLAC):
            for k, v in meta.items():
                f["date" if k == "year" else k] = v
            if cover:
                f.clear_pictures()
                f.add_picture(_picture(cover))
            f.save()
        elif isinstance(f, MP4):
            if f.tags is None:
                f.add_tags()
            keys = {"title": "\xa9nam", "artist": "\xa9ART", "album": "\xa9alb",
                    "year": "\xa9day", "genre": "\xa9gen"}
            for k, v in meta.items():
                f[keys[k]] = [v]
            if cover:
                f["covr"] = [MP4Cover(cover, imageformat=MP4Cover.FORMAT_JPEG)]
            f.save()
        elif isinstance(f, (OggVorbis, OggOpus)):
            for k, v in meta.items():
                f["date" if k == "year" else k] = [v]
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


def short(s: str, n: int = 70) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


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


def cur_label(t: Track) -> str:
    title = t.title or Path(t.name).stem
    return f"{t.performer + ' — ' if t.performer else ''}{title}"


def new_label(t: Track) -> str | None:
    if not t.edits:
        return None
    artist = t.edits.get("artist") or t.performer
    title = t.edits.get("title") or t.title or Path(t.name).stem
    text = f"{artist + ' — ' if artist else ''}{title}"
    extra = []
    if t.edits.get("album"):
        extra.append(f"💿 {t.edits['album']}")
    if t.edits.get("year"):
        extra.append(f"📅 {t.edits['year']}")
    if t.edits.get("genre"):
        extra.append(f"🎼 {t.edits['genre']}")
    return text + (" · " + " · ".join(extra) if extra else "")


def has_changes(s: Session) -> bool:
    return bool(s.cover_embed) or any(t.edits for t in s.tracks)


def find_track(s: Session, msg_id: int) -> int | None:
    for i, t in enumerate(s.tracks):
        if t.msg_id == msg_id:
            return i
    return None


def numbered_list(s: Session) -> str:
    return "\n".join(f"{i}. {short(cur_label(t), 60)}" for i, t in enumerate(s.tracks, 1))


def btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


# ───────────────────────── панель ─────────────────────────
def panel_text(s: Session) -> str:
    lines = [f"Треков: {len(s.tracks)}/{MAX_TRACKS}"]
    for i, t in enumerate(s.tracks, 1):
        lines.append(f"{i}. {short(cur_label(t))}")
        nl = new_label(t)
        if nl:
            lines.append(f"    → {short(nl, 90)}")
    lines.append("")
    lines.append("Обложка: " + ("новая ✅" if s.cover_embed else "не меняю"))
    if s.overflow:
        lines.append(f"\n⚠️ {s.overflow} трек(ов) не добавлено — лимит {MAX_TRACKS}.")
    return "\n".join(lines)


def kb_main(uid: int, s: Session) -> InlineKeyboardMarkup:
    rows = [
        [btn("✏️ Название", "set:title"), btn("🎤 Исполнитель", "set:artist")],
        [btn("💿 Альбом", "set:album"), btn("📅 Год", "set:year"),
         btn("🎼 Жанр", "set:genre")],
        [btn("🔤 «Исполнитель - Название»", "set:pair")],
        [btn("🖼 Обложка", "cover")],
    ]
    if not s.cover_embed and load_saved_cover(uid):
        rows.append([btn("💾 Взять сохранённую обложку", "usesaved")])
    if s.cover_embed:
        rows.append([btn("❌ Не менять обложку", "nocover")])
    rows.append([btn("📋 Треки и теги", "tracks")])
    rows.append([btn("🚀 Применить", "run")])
    rows.append([btn("🗑 Сбросить всё", "clear")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def send_panel(message: Message, s: Session, uid: int):
    await message.answer(panel_text(s), reply_markup=kb_main(uid, s))


def schedule_panel(message: Message, s: Session, uid: int):
    """Показываем панель один раз после того, как пришла пачка файлов."""
    cancel_panel(s)

    async def later():
        await asyncio.sleep(1.5)
        await send_panel(message, s, uid)

    s.panel_task = asyncio.create_task(later())


def tracks_view(s: Session):
    text = ("Список треков.\n"
            "• Нажми на название — покажу теги и обложку из файла.\n"
            "• ⬆️ ⬇️ — изменить порядок.\n"
            "• ❌ — убрать трек из списка.")
    rows = []
    for i, t in enumerate(s.tracks, 1):
        rows.append([
            btn(short(f"{i}. {cur_label(t)}", 26), f"show:{t.msg_id}"),
            btn("⬆️", f"up:{t.msg_id}"),
            btn("⬇️", f"down:{t.msg_id}"),
            btn("❌", f"del:{t.msg_id}"),
        ])
    rows.append([btn("⬅️ Назад", "back")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


async def safe_edit(msg: Message, text: str, markup=None):
    try:
        await msg.edit_text(text, reply_markup=markup)
    except Exception:
        pass


# ───────────────────────── разбор присланного текста ─────────────────────────
SEP = re.compile(r"\s+[-–—]\s+")


def assign(s: Session, mode: str, lines: list[str]) -> str | None:
    """Раскладывает строки по трекам. Возвращает текст ошибки или None."""
    n = len(s.tracks)
    if len(lines) not in (1, n):
        return (f"Нужно либо 1 строка (для всех), либо ровно {n} строк — по одной на трек. "
                f"Сейчас строк: {len(lines)}. Пришли ещё раз.")
    if mode == "year":
        for ln in lines:
            if ln != "-" and not re.fullmatch(r"\d{4}", ln):
                return f"Год — это 4 цифры (например 2021). Не подходит: «{ln}». Пришли ещё раз."
    for i, t in enumerate(s.tracks):
        raw = (lines[i] if len(lines) == n else lines[0]).strip()
        if not raw or raw == "-":
            continue
        if mode == "pair":
            parts = SEP.split(raw, maxsplit=1)
            if len(parts) == 2:
                artist, title = parts[0].strip(), parts[1].strip()
                if artist and artist != "-":
                    t.edits["artist"] = artist
                if title and title != "-":
                    t.edits["title"] = title
            else:
                t.edits["title"] = raw
        else:
            t.edits[mode] = raw
    return None


# ───────────────────────── обработчики ─────────────────────────
dp = Dispatcher()


@dp.message(Command("start", "help"))
async def cmd_start(m: Message):
    await m.answer(
        "Привет! Пришли мне до 10 треков (любые аудиофайлы — как музыку или как файл).\n\n"
        "Дальше можно изменить:\n"
        "• ✏️ название, 🎤 исполнителя, 💿 альбом, 📅 год, 🎼 жанр\n"
        "• 🔤 сразу «Исполнитель - Название» одной строкой\n"
        "• 🖼 обложку (я её запомню для следующих раз)\n"
        "• 📋 порядок и состав списка, а также посмотреть теги и обложку из файла\n\n"
        "Потом нажми 🚀 Применить — и я пришлю треки обратно.\n"
        "/reset — начать заново")


@dp.message(Command("reset", "new"))
async def cmd_reset(m: Message):
    old = sessions.pop(m.from_user.id, None)
    if old:
        cancel_panel(old)
    await m.answer("Сбросила. Присылай новые треки 🎵")


async def add_track(m: Message, t: Track):
    uid = m.from_user.id
    s = get_session(uid)
    if s.busy:
        await m.answer("Подожди, я ещё обрабатываю предыдущую пачку.")
        return
    if len(s.tracks) >= MAX_TRACKS:
        s.overflow += 1
    else:
        # вставляем с сохранением порядка отправки (альбомы приходят вразнобой),
        # не ломая порядок, который задан вручную
        idx = len(s.tracks)
        while idx > 0 and s.tracks[idx - 1].msg_id > t.msg_id:
            idx -= 1
        s.tracks.insert(idx, t)
    schedule_panel(m, s, uid)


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
    uid = m.from_user.id
    s = get_session(uid)
    try:
        bio = await m.bot.download(file_id)
        raw = bio.read()
        s.cover_embed = await asyncio.to_thread(to_jpeg, raw, 1200)
        s.cover_thumb = await asyncio.to_thread(to_jpeg, raw, 320, 190_000)
    except Exception:
        log.exception("cover")
        await m.answer("Не получилось прочитать эту картинку 😕 Попробуй другую.")
        return
    save_cover(uid, s.cover_embed, s.cover_thumb)   # запоминаем на будущее
    if s.awaiting == "cover":
        s.awaiting = None
    await send_panel(m, s, uid)


@dp.message(F.photo)
async def on_photo(m: Message):
    await set_cover(m, m.photo[-1].file_id)


@dp.message(F.document & F.document.mime_type.startswith("image/"))
async def on_image_doc(m: Message):
    await set_cover(m, m.document.file_id)


@dp.message(F.text & ~F.text.startswith("/"))
async def on_text(m: Message):
    uid = m.from_user.id
    s = get_session(uid)
    mode = s.awaiting
    if mode not in FIELDS and mode != "pair":
        await m.answer("Сначала выбери в панели, что менять (или пришли треки).")
        return
    if not s.tracks:
        await m.answer("Сначала пришли треки.")
        return
    lines = [x.strip() for x in m.text.splitlines() if x.strip()]
    err = assign(s, mode, lines)
    if err:
        await m.answer(err)
        return
    s.awaiting = None
    await send_panel(m, s, uid)


# ───── кнопки панели ─────
@dp.callback_query(F.data.startswith("set:"))
async def cb_set(c: CallbackQuery):
    s = get_session(c.from_user.id)
    if not s.tracks:
        await c.answer("Сначала пришли треки", show_alert=True)
        return
    mode = c.data.split(":", 1)[1]
    if mode != "pair" and mode not in FIELDS:
        await c.answer()
        return
    s.awaiting = mode
    if mode == "pair":
        head = "Пришли по строке «Исполнитель - Название» на каждый трек (в порядке списка)."
    else:
        head = f"Пришли {PROMPT_NOUN[mode]} — по одной строке на трек, в порядке списка."
    extra = "«-» вместо значения — не менять. Одна строка — значение для всех треков."
    if mode == "year":
        extra += " Год — 4 цифры."
    await c.message.answer(f"{head}\n{extra}\n\n{numbered_list(s)}")
    await c.answer()


@dp.callback_query(F.data == "cover")
async def cb_cover(c: CallbackQuery):
    uid = c.from_user.id
    s = get_session(uid)
    s.awaiting = "cover"
    rows = []
    if load_saved_cover(uid):
        rows.append([btn("💾 Взять сохранённую", "usesaved"),
                     btn("🗑 Забыть сохранённую", "forgetcover")])
    await c.message.answer(
        "Пришли картинку (как фото или как файл). Я её запомню — в следующий раз "
        "можно будет взять одной кнопкой.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)
    await c.answer()


@dp.callback_query(F.data == "usesaved")
async def cb_usesaved(c: CallbackQuery):
    uid = c.from_user.id
    s = get_session(uid)
    saved = load_saved_cover(uid)
    if not saved:
        await c.answer("Сохранённой обложки нет", show_alert=True)
        return
    s.cover_embed, s.cover_thumb = saved
    s.awaiting = None
    await c.answer("Обложка выбрана")
    await send_panel(c.message, s, uid)


@dp.callback_query(F.data == "forgetcover")
async def cb_forgetcover(c: CallbackQuery):
    forget_cover(c.from_user.id)
    await c.answer("Сохранённая обложка удалена")


@dp.callback_query(F.data == "nocover")
async def cb_nocover(c: CallbackQuery):
    uid = c.from_user.id
    s = get_session(uid)
    s.cover_embed = s.cover_thumb = None
    await c.answer("Обложку не меняю")
    await send_panel(c.message, s, uid)


@dp.callback_query(F.data == "clear")
async def cb_clear(c: CallbackQuery):
    old = sessions.pop(c.from_user.id, None)
    if old:
        cancel_panel(old)
    await c.message.answer("Сбросила. Присылай новые треки 🎵")
    await c.answer()


# ───── список треков ─────
@dp.callback_query(F.data == "tracks")
async def cb_tracks(c: CallbackQuery):
    s = get_session(c.from_user.id)
    if not s.tracks:
        await c.answer("Треков пока нет", show_alert=True)
        return
    text, markup = tracks_view(s)
    await c.message.answer(text, reply_markup=markup)
    await c.answer()


@dp.callback_query(F.data == "back")
async def cb_back(c: CallbackQuery):
    uid = c.from_user.id
    s = get_session(uid)
    await safe_edit(c.message, panel_text(s), kb_main(uid, s))
    await c.answer()


async def refresh_tracks(c: CallbackQuery, s: Session):
    if not s.tracks:
        await safe_edit(c.message, "Список пуст. Присылай треки 🎵")
        return
    text, markup = tracks_view(s)
    await safe_edit(c.message, text, markup)


@dp.callback_query(F.data.regexp(r"^(up|down|del):\d+$"))
async def cb_move(c: CallbackQuery):
    s = get_session(c.from_user.id)
    if s.busy:
        await c.answer("Идёт обработка, подожди", show_alert=True)
        return
    action, raw = c.data.split(":")
    i = find_track(s, int(raw))
    if i is None:
        await c.answer("Этого трека уже нет в списке")
        await refresh_tracks(c, s)
        return
    if action == "up" and i > 0:
        s.tracks[i - 1], s.tracks[i] = s.tracks[i], s.tracks[i - 1]
    elif action == "down" and i < len(s.tracks) - 1:
        s.tracks[i + 1], s.tracks[i] = s.tracks[i], s.tracks[i + 1]
    elif action == "del":
        s.tracks.pop(i)
    await c.answer()
    await refresh_tracks(c, s)


@dp.callback_query(F.data.regexp(r"^show:\d+$"))
async def cb_show(c: CallbackQuery):
    s = get_session(c.from_user.id)
    i = find_track(s, int(c.data.split(":")[1]))
    if i is None:
        await c.answer("Этого трека уже нет в списке")
        return
    t = s.tracks[i]
    await c.answer("Читаю файл…")
    tmp = Path(tempfile.mkdtemp(prefix="musicbot_show_"))
    try:
        path = tmp / f"x{t.ext}"
        await c.bot.download(t.file_id, destination=path)
        tags = await asyncio.to_thread(read_tags, path)
        cover = await asyncio.to_thread(extract_cover, path)

        def v(x):
            return x if x else "—"

        dur = tags["duration"] or t.duration
        dur_s = f"{dur // 60}:{dur % 60:02d}" if dur else "—"
        text = (f"Трек {i + 1}: {short(t.name, 60)}\n\n"
                f"Название: {v(tags['title'])}\n"
                f"Исполнитель: {v(tags['artist'])}\n"
                f"Альбом: {v(tags['album'])}\n"
                f"Год: {v(tags['year'])}\n"
                f"Жанр: {v(tags['genre'])}\n"
                f"Длительность: {dur_s}")
        if tags["bitrate"]:
            text += f"\nБитрейт: {tags['bitrate'] // 1000} кбит/с"
        sent = False
        if cover:
            try:
                jpg = await asyncio.to_thread(to_jpeg, cover, 1280)
                await c.message.answer_photo(BufferedInputFile(jpg, "cover.jpg"),
                                             caption=text[:1024])
                sent = True
            except Exception:
                log.exception("Не удалось показать обложку")
        if not sent:
            await c.message.answer(text + ("" if cover else "\nОбложка: в файле нет"))
    except Exception as e:
        reason = str(e)
        if "too big" in reason.lower():
            reason = "файл слишком большой для Bot API (лимит 20 МБ на скачивание)"
        await c.message.answer(f"Не получилось прочитать файл: {reason[:200]}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ───── применение ─────
@dp.callback_query(F.data == "run")
async def cb_run(c: CallbackQuery):
    uid = c.from_user.id
    s = get_session(uid)
    if s.busy:
        await c.answer("Уже обрабатываю…")
        return
    if not s.tracks:
        await c.answer("Сначала пришли треки", show_alert=True)
        return
    if not has_changes(s):
        await c.answer("Задай, что менять: теги и/или обложку", show_alert=True)
        return
    await c.answer()
    cancel_panel(s)
    s.busy = True
    try:
        await process(c.message, c.bot, s, uid)
    finally:
        s.busy = False


async def process(msg: Message, bot: Bot, s: Session, uid: int):
    chat_id = msg.chat.id
    status = await msg.answer("Обрабатываю… ⏳")
    tmp = Path(tempfile.mkdtemp(prefix="musicbot_"))
    tracks = list(s.tracks)
    ok, no_tags, errors, failed = 0, [], [], []
    try:
        for i, t in enumerate(tracks):
            label = f"{i + 1}. {short(cur_label(t), 60)}"
            await safe_edit(status, f"Обрабатываю {i + 1} из {len(tracks)}: "
                                    f"{short(cur_label(t), 50)} ⏳")
            try:
                path = tmp / f"{i}{t.ext}"
                await bot.download(t.file_id, destination=path)

                tags = await asyncio.to_thread(read_tags, path)
                if not await asyncio.to_thread(write_tags, path, t.edits, s.cover_embed):
                    no_tags.append(label)

                title = t.edits.get("title") or tags["title"] or t.title or Path(t.name).stem
                performer = t.edits.get("artist") or tags["artist"] or t.performer
                dur = tags["duration"] or t.duration
                fname = safe_name(f"{performer} - {title}" if performer else title) + t.ext

                def thumb():
                    return BufferedInputFile(s.cover_thumb, "cover.jpg") if s.cover_thumb else None

                try:
                    await bot.send_audio(
                        chat_id, FSInputFile(path, filename=fname),
                        title=title, performer=performer,
                        duration=dur, thumbnail=thumb())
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
                failed.append(t)
            finally:
                for p in tmp.glob(f"{i}.*"):
                    p.unlink(missing_ok=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    report = [f"Готово: {ok} из {len(tracks)} ✅"]
    if no_tags:
        report.append("\nТеги внутри файла записать не удалось (название и обложка "
                      "в Telegram всё равно применены):\n" + "\n".join(no_tags))
    if errors:
        report.append("\n❌ Не обработаны (оставила их в списке — можно нажать «Применить» ещё раз):\n"
                      + "\n".join(errors))
    await safe_edit(status, "\n".join(report))

    # новая сессия; неудачные треки остаются, обложка сохранена отдельно
    new = Session()
    if failed:
        new.tracks = failed
        new.cover_embed, new.cover_thumb = s.cover_embed, s.cover_thumb
    sessions[uid] = new
    if failed:
        await send_panel(msg, new, uid)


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
