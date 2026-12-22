#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Music Playlist Bot — bot.py

import asyncio
import csv
import html
import io
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, Optional

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand, BufferedInputFile, CallbackQuery, FSInputFile, InputMediaPhoto, MenuButtonWebApp,
    Message, TelegramObject, WebAppInfo,
)

from builder import (
    broadcast, build_playlist, build_report, deadline_loop, fmt_local,
    get_deadline, parse_deadline, set_deadline,
)
from config import Config
from database import Database
from keyboards import Keyboards
from matching import (
    ParsedLine, is_too_long, item_statuses, parse_input, parse_max_duration, resolve_item,
)
from rich_ui import PLAYLIST_RICH_MAX, playlist_message, review_message
from spotify import (
    SpotifyClient, SpotifyError, SpotifyRateLimited, Track, format_duration,
)
from storage import SQLiteStorage
from webapp import start_webapp

# Логирование
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger(__name__)


# FSM состояния
class UserStates(StatesGroup):
    waiting_for_song = State()        # Ожидание песни / ссылки / списка
    reviewing = State()               # Выбор трека или проверка списка
    waiting_requery = State()         # Новый поисковый запрос для пункта
    waiting_delete_num = State()      # Ожидание номера песни для удаления
    admin_waiting_limit = State()     # Ожидание нового лимита от админа
    admin_waiting_deadline = State()  # Ожидание даты дедлайна
    admin_waiting_max_duration = State()  # Ожидание максимальной длины песни


# Команды (/admin и т.п.) не считаются вводом в диалоге
NOT_COMMAND = ~F.text.startswith("/")



# ─────────────────────────── HELPERS ───────────────────────────

def esc(value: Any) -> str:
    """Экранирует пользовательский текст для parse_mode=HTML."""
    return html.escape(str(value or ""), quote=False)


def short(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def build_progress_bar(current: int, maximum: int, length: int = 20) -> str:
    """Строит текстовый прогресс-бар."""
    if maximum == 0:
        return "░" * length
    current = min(current, maximum)
    filled = int(length * current / maximum)
    empty = length - filled
    percent = int(100 * current / maximum)
    bar = "💰" * filled + "░" * empty
    return f"{bar} {percent}%"


def song_line(i: int, song: dict) -> str:
    if song.get("spotify_uri"):
        return f"  {i}. 🎵 {esc(song['title'])} · {format_duration(song.get('duration_ms') or 0)}"
    return f"  {i}. 📝 {esc(song['title'])}"


async def safe_edit(message: Message, text: str, reply_markup=None) -> Message:
    """edit_text, а если сообщение нельзя изменить — отправить новое."""
    if message.photo or getattr(message, "rich_message", None) is not None:
        # Карточку с обложкой и rich-список нельзя превратить в текст — заменяем сообщение
        try:
            await message.delete()
        except TelegramBadRequest:
            pass
        return await message.answer(text, reply_markup=reply_markup, parse_mode="HTML",
                                    disable_web_page_preview=True)
    try:
        result = await message.edit_text(text, reply_markup=reply_markup, parse_mode="HTML")
        return result if isinstance(result, Message) else message
    except TelegramBadRequest as e:
        if "not modified" in str(e):
            return message
        return await message.answer(text, reply_markup=reply_markup, parse_mode="HTML")


NO_COVER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "no_cover.png")
ALBUM_TYPE = {"album": "Альбом", "single": "Сингл", "compilation": "Сборник"}
CAPTION_LIMIT = 1024


def track_caption(t: Track, header: str = "", variants: Optional[list[dict]] = None,
                  current: int = -1, max_sec: int = 0) -> str:
    """Подпись карточки трека: название, исполнитель, альбом, год, длительность, ссылка."""
    lines = [header, ""] if header else []
    lines.append(f"🎵 <b>{esc(t.name)}</b>")
    lines.append(f"👤 {esc(t.artists)}")
    album = f"💿 {ALBUM_TYPE.get(t.album_type, 'Альбом')}: {esc(short(t.album, 60))}"
    if t.year:
        album += f" ({t.year})"
    lines.append(album)
    lines.append(f"⏱ {t.duration}" + (" · 🅴 explicit" if t.explicit else ""))
    if is_too_long(t.duration_ms, max_sec):
        lines.append(f"⛔ Длиннее {format_duration(max_sec * 1000)} — добавить нельзя")
    lines.append(f'🔗 <a href="{html.escape(t.url)}">Открыть в Spotify</a>')
    base = "\n".join(lines)

    if not variants or len(variants) < 2:
        return base
    rows = ["", "<b>Все варианты:</b>"]
    for c, v in enumerate(variants):
        year = (v.get("release_date") or "")[:4]
        info = f"{format_duration(v['duration_ms'])}" + (f" · {year}" if year else "")
        if is_too_long(v["duration_ms"], max_sec):
            info += " ⛔"
        label = esc(short(f"{v['artists']} — {v['name']}", 42))
        rows.append(f"👉 <b>{c + 1}. {label}</b> · {info}" if c == current else f"{c + 1}. {label} · {info}")
    rows.append("")
    rows.append(f"<i>Кнопки 1–{len(variants)} — посмотреть другие варианты, затем «Выбрать».</i>")
    full = base + "\n".join(rows)
    # Лимит подписи считается по видимому тексту; HTML-теги его не занимают
    return full if len(re.sub(r"<[^>]+>", "", full)) <= CAPTION_LIMIT else base


async def send_rich(message: Message, rich_message, edit: bool) -> Message:
    """Отправляет rich-сообщение или правит существующее на месте."""
    if edit and getattr(message, "rich_message", None) is not None:
        try:
            result = await message.bot.edit_message_text(
                chat_id=message.chat.id, message_id=message.message_id, rich_message=rich_message,
            )
            return result if isinstance(result, Message) else message
        except TelegramBadRequest as e:
            if "not modified" in str(e):
                return message
            raise
    sent = await message.bot.send_rich_message(chat_id=message.chat.id, rich_message=rich_message)
    if edit:
        try:
            await message.delete()
        except TelegramBadRequest:
            pass
    return sent


# ─────────────────────────── MIDDLEWARE ──────────────────────────

class EnsureUserMiddleware(BaseMiddleware):
    """Регистрирует пользователя при любом обращении к боту."""

    def __init__(self, db: Database):
        self.db = db

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user")
        if user is not None and not user.is_bot:
            await self.db.ensure_user(user.id, user.username)
        return await handler(event, data)


# ─────────────────────────── HANDLERS ──────────────────────────

def register_handlers(dp: Dispatcher, db: Database, spotify: Optional[SpotifyClient]):
    kb = Keyboards()

    # ───────────── общие тексты ─────────────

    async def status_line() -> str:
        if await db.is_adding_closed():
            return "🔒 Приём песен закрыт"
        deadline = await get_deadline(db)
        if deadline and deadline > datetime.now(timezone.utc):
            return f"⏰ Приём песен до {fmt_local(deadline)}"
        return ""

    async def get_playlist_text(user_id: int) -> str:
        """Формирует текст плейлиста пользователя."""
        songs = await db.get_songs(user_id)
        limit = await db.get_limit()
        count = len(songs)

        if not songs:
            songs_text = "  🎵 Плейлист пуст. Добавьте первую песню!\n"
        else:
            songs_text = "\n".join(song_line(i, s) for i, s in enumerate(songs, 1)) + "\n"

        text = (
            f"🎵 <b>Ваш плейлист</b>\n\n"
            f"{songs_text}\n"
            f"📊 Прогресс: {count}/{limit}\n"
            f"{build_progress_bar(count, limit)}"
        )
        status = await status_line()
        if status:
            text += f"\n\n{status}"
        if len(text) > 4000:
            text = text[:3990] + "\n…"
        return text

    async def menu_text(user_id: int, header: str) -> str:
        songs = await db.get_songs(user_id)
        limit = await db.get_limit()
        text = f"{header}\n\n📊 Плейлист: {len(songs)}/{limit}\n{build_progress_bar(len(songs), limit)}"
        status = await status_line()
        if status:
            text += f"\n\n{status}"
        return text

    async def send_menu(message: Message, user_id: int, header: str, edit: bool = False):
        text = await menu_text(user_id, header)
        if edit:
            await safe_edit(message, text, kb.main_menu())
        else:
            await message.answer(text, reply_markup=kb.main_menu(), parse_mode="HTML")

    async def closed_guard_call(call: CallbackQuery) -> bool:
        if await db.is_adding_closed():
            await call.answer("🔒 Приём песен закрыт — плейлист уже собирается.", show_alert=True)
            return True
        return False

    # ───────────── /start, /help, /playlist ─────────────

    @dp.message(CommandStart())
    async def cmd_start(message: Message, state: FSMContext):
        await state.clear()
        user_id = message.from_user.id
        name = esc(message.from_user.first_name or "друг")
        limit = await db.get_limit()
        songs = await db.get_songs(user_id)
        count = len(songs)

        text = (
            f"🎵 Добро пожаловать, {name}!\n\n"
            f"Это GachiParty Music — твой помощник в повышении шансов на победу в Покер турнире!\n\n"
            f"Добавь песни для поднятия моджо, и в нужный момент тузик дойдет 🂡.\n"
            f"Можно присылать название, ссылку на трек Spotify или сразу список.\n\n"
            f"📊 Твой плейлист: {count}/{limit} песен\n"
            f"{build_progress_bar(count, limit)}"
        )
        status = await status_line()
        if status:
            text += f"\n\n{status}"
        text += "\n\nИспользуй кнопки ниже для управления плейлистом 👇"
        await message.answer(text, reply_markup=kb.main_menu(), parse_mode="HTML")

    @dp.message(Command("help"))
    async def cmd_help(message: Message):
        text = (
            "📖 <b>Помощь</b>\n\n"
            "➕ Добавить песни — пришли одним сообщением:\n"
            "  • одну песню: <i>Queen - Bohemian Rhapsody</i> → выбери трек из вариантов\n"
            "  • ссылку на трек Spotify — добавится сразу\n"
            f"  • список, каждая песня с новой строки (до {Config.BULK_MAX} за раз) → "
            "бот подберёт треки, а ты проверишь сводку\n\n"
            "📋 Мой плейлист — просмотр добавленных песен\n"
            "🗑 Удалить песню — удалить песню по номеру\n"
            "🗑🗑 Очистить плейлист — удалить все песни\n\n"
            "Аккаунт Spotify не нужен.\n\n"
            "Команды:\n"
            "/start — главное меню\n"
            "/help — эта справка\n"
            "/playlist — просмотр плейлиста"
        )
        await message.answer(text, parse_mode="HTML")

    async def show_playlist(message: Message, user_id: int, edit: bool,
                            focus_id: Optional[int] = None) -> None:
        """Мой плейлист: интерактивный rich-список, а если не вышло — обычный текст."""
        songs = await db.get_songs(user_id)
        if Config.RICH_UI and len(songs) <= PLAYLIST_RICH_MAX:
            try:
                rm = playlist_message(songs, await db.get_limit(), await status_line(),
                                      await db.is_adding_closed(), focus_id)
                await send_rich(message, rm, edit)
                return
            except (TelegramBadRequest, ValueError) as e:
                logger.warning("Rich-плейлист не отправился (%s) — показываю обычный", e)
        text = await get_playlist_text(user_id)
        if edit:
            await safe_edit(message, text, kb.playlist_actions())
        else:
            await message.answer(text, reply_markup=kb.playlist_actions(), parse_mode="HTML")

    @dp.message(Command("playlist"))
    async def cmd_playlist(message: Message, state: FSMContext):
        await state.clear()
        await show_playlist(message, message.from_user.id, edit=False)

    @dp.callback_query(F.data == "view_playlist")
    async def cb_view_playlist(call: CallbackQuery, state: FSMContext):
        await state.clear()
        await call.answer()
        await show_playlist(call.message, call.from_user.id, edit=True)

    @dp.callback_query(F.data.startswith("del:"))
    async def cb_delete_from_playlist(call: CallbackQuery, state: FSMContext):
        """Удаление кнопкой из rich-плейлиста."""
        if await closed_guard_call(call):
            return
        try:
            song_id = int(call.data.split(":")[1])
        except (ValueError, IndexError):
            await call.answer("⌛ Устаревшая кнопка", show_alert=True)
            return
        song = await db.get_song(song_id, call.from_user.id)
        if song is None:
            await call.answer("Эта песня уже удалена")
        else:
            await db.delete_song(song_id, call.from_user.id)
            await call.answer(f"🗑 Удалено: {short(song['title'], 150)}")
        await state.clear()
        await show_playlist(call.message, call.from_user.id, edit=True)

    # ───────────── добавление ─────────────

    @dp.callback_query(F.data == "add_song")
    async def cb_add_song(call: CallbackQuery, state: FSMContext):
        if await closed_guard_call(call):
            return
        user_id = call.from_user.id
        count = await db.count_songs(user_id)
        limit = await db.get_limit()

        if count >= limit:
            await call.answer(f"❌ Плейлист заполнен! Максимум {limit} песен.", show_alert=True)
            return

        await state.clear()
        await state.set_state(UserStates.waiting_for_song)
        remaining = limit - count
        max_sec = await db.get_max_duration()
        if spotify:
            how = (
                "Пришли одним сообщением:\n"
                "• название — <i>Queen - Bohemian Rhapsody</i>\n"
                "• или ссылку на трек Spotify\n"
                f"• или список — каждая песня с новой строки (до {min(remaining, Config.BULK_MAX)} за раз)"
            )
        else:
            how = (
                "Введите название песни и исполнителя (можно списком, каждая с новой строки):\n\n"
                "💡 Пример: Queen - Bohemian Rhapsody"
            )
        await safe_edit(
            call.message,
            f"🎵 <b>Добавление песен</b>\n\n{how}\n\n📊 Осталось мест: {remaining}/{limit}"
            + (f"\n⏱ Песни не длиннее {format_duration(max_sec * 1000)}" if max_sec and spotify else ""),
            kb.cancel_button(),
        )
        await call.answer()

    @dp.message(UserStates.waiting_for_song, F.text, NOT_COMMAND)
    async def process_song_input(message: Message, state: FSMContext):
        user_id = message.from_user.id
        if await db.is_adding_closed():
            await state.clear()
            await message.answer("🔒 Приём песен закрыт.")
            return

        lines = parse_input(message.text)
        if not lines:
            await message.answer("⚠️ Пустое сообщение. Пришли название песни или ссылку:")
            return

        limit = await db.get_limit()
        remaining = limit - await db.count_songs(user_id)
        if remaining <= 0:
            await state.clear()
            await message.answer(
                f"❌ Плейлист уже заполнен ({limit} песен)!\nУдалите песню, чтобы добавить новую.",
                reply_markup=kb.main_menu(),
            )
            return

        if spotify is None:
            await add_as_text(message, state, lines, remaining)
        elif len(lines) == 1:
            await handle_single(message, state, lines[0])
        else:
            await handle_bulk(message, state, lines, remaining)

    @dp.message(UserStates.waiting_for_song, NOT_COMMAND)
    async def process_song_non_text(message: Message):
        await message.answer("⚠️ Пришли название песни текстом или ссылку на трек.")

    async def add_as_text(message: Message, state: FSMContext, lines: list[ParsedLine], remaining: int):
        """Старый режим (Spotify не настроен): песни сохраняются как текст."""
        user_id = message.from_user.id
        existing = {s["title"].lower() for s in await db.get_songs(user_id)}
        to_add, dups = [], 0
        for line in lines:
            title = line.raw if not line.track_id else f"https://open.spotify.com/track/{line.track_id}"
            if title.lower() in existing:
                dups += 1
                continue
            if len(to_add) >= remaining:
                break
            existing.add(title.lower())
            to_add.append((title, None))
        await db.add_songs(user_id, to_add)
        await state.clear()
        text = f"✅ Добавлено: {len(to_add)}"
        if len(to_add) == 1:
            text = f"✅ Добавлено: {esc(to_add[0][0])}"
        if dups:
            text += f"\n🔁 Уже были в плейлисте: {dups}"
        if len(lines) - dups > len(to_add):
            text += f"\n✂️ Не хватило мест: {len(lines) - dups - len(to_add)}"
        await send_menu(message, user_id, text)

    async def resolve_line(line: ParsedLine) -> dict:
        if line.track_id:
            track = await spotify.get_track(line.track_id)
            return resolve_item(line, [track] if track else [], link=True)
        tracks = await spotify.search_tracks(line.query)
        return resolve_item(line, tracks, link=False)

    def spotify_error_text(e: Exception) -> str:
        if isinstance(e, SpotifyRateLimited):
            minutes = max(1, round(e.retry_after / 60))
            return f"⏳ Spotify временно ограничил запросы. Попробуй через ~{minutes} мин."
        return "⚠️ Spotify сейчас недоступен. Попробуй чуть позже."

    async def handle_single(message: Message, state: FSMContext, line: ParsedLine):
        try:
            item = await resolve_line(line)
        except SpotifyError as e:
            logger.warning("Spotify: %s", e)
            await message.answer(spotify_error_text(e), reply_markup=kb.cancel_button())
            return

        if item["link"]:
            if item["sel"] < 0:
                await message.answer(
                    "🤷 Не нашёл трек по этой ссылке. Проверь ссылку или пришли название:",
                    reply_markup=kb.cancel_button(),
                )
                return
            await save_items(message, state, message.from_user.id, [item], "single")
            return

        if not item["cands"]:
            await message.answer(
                f"🤷 Ничего не нашёл по «{esc(item['q'])}».\n"
                "Попробуй написать иначе (Исполнитель - Название) или пришли ссылку на трек:",
                reply_markup=kb.cancel_button(),
            )
            return

        await state.set_state(UserStates.reviewing)
        data = {"mode": "single", "items": [item]}
        await state.set_data(data)
        await send_card(message, data, 0, 0, edit=False)

    async def resolve_many(progress: Message, lines: list[ParsedLine], extra: list[dict] = None) -> tuple[list[dict], str]:
        """Ищет каждую строку, обновляя сообщение-прогресс. extra — доп. поля для пунктов."""
        items: list[dict] = []
        note = ""
        try:
            for i, line in enumerate(lines, 1):
                item = await resolve_line(line)
                if extra:
                    item.update(extra[i - 1])
                items.append(item)
                if i % 5 == 0 and i < len(lines):
                    await safe_edit(progress, f"🔍 Ищу в Spotify: {i}/{len(lines)}…")
                await asyncio.sleep(0.15)
        except SpotifyError as e:
            logger.warning("Spotify: %s", e)
            note = spotify_error_text(e)
            if items:
                note += f"\nОбработано {len(items)} из {len(lines)} — остальные пришли позже."
        return items, note

    async def handle_bulk(message: Message, state: FSMContext, lines: list[ParsedLine], remaining: int):
        notes = []
        cap = min(remaining, Config.BULK_MAX)
        if len(lines) > cap:
            dropped = len(lines) - cap
            lines = lines[:cap]
            why = f"осталось мест: {remaining}" if remaining <= Config.BULK_MAX \
                else f"за раз — до {Config.BULK_MAX}"
            notes.append(f"✂️ Взял первые {cap} ({why}). Ещё {dropped} не обработаны.")

        progress = await message.answer(f"🔍 Ищу в Spotify: 0/{len(lines)}…")
        items, note = await resolve_many(progress, lines)
        if note:
            notes.append(note)
        if not items:
            await safe_edit(progress, "\n".join(notes) or "⚠️ Ничего не получилось.", kb.cancel_button())
            return

        await state.set_state(UserStates.reviewing)
        await state.set_data({"mode": "add", "items": items, "note": "\n".join(notes)})
        await show_summary(progress, state, message.from_user.id, edit=True)

    async def show_summary(message: Message, state: FSMContext, user_id: int, edit: bool):
        data = await state.get_data()
        items, mode = data.get("items") or [], data.get("mode")
        songs = await db.get_songs(user_id)
        existing = {s["spotify_uri"] for s in songs if s.get("spotify_uri")}
        max_sec = await db.get_max_duration()
        statuses = item_statuses(items, existing, max_sec)

        if Config.RICH_UI:
            savable = sum(1 for st in statuses if st in ("ok", "warn"))
            remaining = (await db.get_limit() - len(songs)) if mode == "add" else None
            save_count = min(savable, max(remaining, 0)) if remaining is not None else savable
            try:
                rm = review_message(items, statuses, save_count, remaining,
                                    data.get("note") or "", data.get("focus"), max_sec)
                sent = await send_rich(message, rm, edit)
                # Старая сводка (если была другим сообщением) больше не нужна
                old_id = data.get("summary_msg_id")
                if old_id and old_id not in (sent.message_id, message.message_id):
                    try:
                        await message.bot.delete_message(message.chat.id, old_id)
                    except TelegramBadRequest:
                        pass
                await state.update_data(summary_msg_id=sent.message_id)
                return
            except (TelegramBadRequest, ValueError) as e:
                logger.warning("Rich-список не отправился (%s) — показываю обычный", e)

        lines = []
        for i, (it, st) in enumerate(zip(items, statuses), 1):
            if st == "none":
                lines.append(f"{i}. ❌ «{esc(short(it['q'], 60))}» — не найдено")
                continue
            t = it["cands"][it["sel"]]
            title = esc(short(f"{t['artists']} — {t['name']}", 70))
            dur = format_duration(t["duration_ms"])
            mark = {"ok": "✅", "warn": "⚠️", "dup": "🔁", "long": "⛔"}[st]
            year = (t.get("release_date") or "")[:4]
            lines.append(f"{i}. {mark} {title} · {dur}" + (f" · {year}" if year else ""))
            if st == "warn":
                lines.append(f"      ↳ запрос: «{esc(short(it['q'], 50))}»")

        savable = sum(1 for st in statuses if st in ("ok", "warn"))
        header = "📋 <b>Проверь список</b>"
        text = header + "\n\n" + "\n".join(lines)

        legend = []
        if "warn" in statuses:
            legend.append("⚠️ — проверь, тот ли трек")
        if "none" in statuses:
            legend.append("❌ — не найдено, не сохранится")
        if "dup" in statuses:
            legend.append("🔁 — уже есть в твоём плейлисте, не сохранится")
        if "long" in statuses:
            legend.append(f"⛔ — длиннее {format_duration(max_sec * 1000)}, не сохранится")
        if legend:
            text += "\n\n" + "\n".join(legend)
        text += (
            "\n\n👇 <b>Нажми на песню</b>, если бот нашёл не ту версию: откроется карточка, "
            "где можно выбрать другой вариант, поискать иначе или убрать песню из списка.\n"
            "Когда всё верно — «✅ Сохранить»."
        )

        save_count = savable
        if mode == "add":
            remaining = await db.get_limit() - len(songs)
            if savable > remaining:
                text += f"\n\n⚠️ Осталось мест: {remaining} — сохранятся первые {max(remaining, 0)}."
                save_count = max(remaining, 0)
        if data.get("note"):
            text += "\n\n" + data["note"]
        if len(text) > 4000:
            text = text[:3990] + "\n…"

        entries = []
        for n, (it, st) in enumerate(zip(items, statuses), 1):
            if st == "none":
                entries.append(f"❌ {n}. «{short(it['q'], 30)}» — найти иначе")
            else:
                t = it["cands"][it["sel"]]
                mark = {"ok": "✏️", "warn": "⚠️", "dup": "🔁", "long": "⛔"}[st]
                entries.append(f"{mark} {n}. {short(t['artists'] + ' — ' + t['name'], 40)}")
        markup = kb.summary(entries, save_count)
        if edit:
            await safe_edit(message, text, markup)
        else:
            await message.answer(text, reply_markup=markup, parse_mode="HTML")

    async def save_items(message: Message, state: FSMContext, user_id: int, items: list[dict],
                         mode: str, edit: bool = False):
        songs = await db.get_songs(user_id)
        existing = {s["spotify_uri"] for s in songs if s.get("spotify_uri")}
        none = dups = no_room = too_long = 0
        max_sec = await db.get_max_duration()
        saved: list[Track] = []

        if await db.is_adding_closed():
            await state.clear()
            await message.answer("🔒 Приём песен закрыт.")
            return
        remaining = await db.get_limit() - len(songs)
        to_add = []
        for it in items:
            if it["sel"] < 0:
                none += 1
                continue
            t = Track.from_dict(it["cands"][it["sel"]])
            if t.uri in existing:
                dups += 1
                continue
            if is_too_long(t.duration_ms, max_sec):
                too_long += 1
                continue
            if len(to_add) >= remaining:
                no_room += 1
                continue
            existing.add(t.uri)
            to_add.append((t.title, t))
            saved.append(t)
        await db.add_songs(user_id, to_add)
        await state.clear()

        if mode == "single" and (saved or dups or no_room or too_long):
            it = items[0]
            t = saved[0] if saved else Track.from_dict(it["cands"][it["sel"]])
            if saved:
                card_head, header = "✅ <b>Добавлено в твой плейлист</b>", f"✅ Добавлено: {esc(t.title)}"
            elif dups:
                card_head = header = "🔁 <b>Этот трек уже есть в твоём плейлисте</b>"
            elif too_long:
                card_head = header = (
                    f"⛔ <b>Не добавлено: песня длиннее {format_duration(max_sec * 1000)}</b>"
                )
            else:
                card_head = header = "❌ <b>Плейлист уже заполнен</b>"
            await show_final_card(message, t, card_head, edit=edit)
            await send_menu(message, user_id, header)
            return
        else:
            header = f"✅ Сохранено: {len(saved)}"
            if dups:
                header += f"\n🔁 Пропущено дублей: {dups}"
            if none:
                header += f"\n❌ Не найдено: {none}"
            if too_long:
                header += f"\n⛔ Длиннее {format_duration(max_sec * 1000)}: {too_long}"
            if no_room:
                header += f"\n✂️ Не хватило мест: {no_room}"
        await send_menu(message, user_id, header, edit=edit)

    # ───────────── выбор / исправление пунктов ─────────────

    async def load_items(call: CallbackQuery, state: FSMContext) -> Optional[dict]:
        data = await state.get_data()
        if not data.get("items"):
            await call.answer("⌛ Этот список устарел — начни заново.", show_alert=True)
            return None
        return data

    @dp.callback_query(F.data.startswith("pk:"))
    async def cb_pick(call: CallbackQuery, state: FSMContext):
        data = await load_items(call, state)
        if data is None:
            return
        try:
            _, i, c = call.data.split(":")
            i, c = int(i), int(c)
            item = data["items"][i]
            item["cands"][c]
        except (ValueError, IndexError, KeyError):
            await call.answer("⌛ Устаревшая кнопка", show_alert=True)
            return
        if data.get("mode") == "single":
            max_sec = await db.get_max_duration()
            if is_too_long(item["cands"][c]["duration_ms"], max_sec):
                # Карточка остаётся: можно выбрать версию короче или искать иначе
                await call.answer(
                    f"⛔ Песня длиннее {format_duration(max_sec * 1000)}. "
                    "Выбери версию короче или другую песню.", show_alert=True)
                return
        item["sel"], item["confirmed"] = c, True
        await state.set_state(UserStates.reviewing)
        await state.update_data(items=data["items"], focus=i)
        await call.answer()
        if data.get("mode") == "single":
            await save_items(call.message, state, call.from_user.id, data["items"], "single", edit=True)
        else:
            await show_summary(call.message, state, call.from_user.id, edit=True)

    async def send_photo_or_text(message: Message, photo: str, caption: str, markup) -> Message:
        try:
            return await message.answer_photo(
                FSInputFile(NO_COVER) if photo == NO_COVER else photo,
                caption=caption, parse_mode="HTML", reply_markup=markup,
            )
        except TelegramBadRequest as e:
            # Telegram не смог скачать обложку — показываем карточку текстом
            logger.warning("Обложка не отправилась (%s), карточка без фото", e)
            return await message.answer(caption, parse_mode="HTML", reply_markup=markup,
                                        disable_web_page_preview=True)

    async def send_card(message: Message, data: dict, i: int, current: int, edit: bool) -> Message:
        """Карточка варианта трека с обложкой. edit — заменить сообщение бота."""
        item = data["items"][i]
        single = data.get("mode") == "single"
        header = (f"🔍 Запрос: «{esc(short(item['q'], 80))}»" if single
                  else f"✏️ <b>Пункт {i + 1}</b>: «{esc(short(item['q'], 80))}»")

        if not item["cands"]:
            text = (header + "\n\n🤷 Ничего не найдено. Нажми «Искать иначе» и напиши "
                    "запрос по-другому или пришли ссылку на трек.")
            markup = kb.not_found(i, single)
            return await safe_edit(message, text, markup) if edit else \
                await message.answer(text, reply_markup=markup, parse_mode="HTML")

        current = max(0, min(current, len(item["cands"]) - 1))
        t = Track.from_dict(item["cands"][current])
        caption = track_caption(t, header, item["cands"], current, await db.get_max_duration())
        markup = kb.track_card(i, len(item["cands"]), current, single,
                               selected=-1 if single else item["sel"])
        photo = t.image or NO_COVER

        if edit and message.photo:
            media = FSInputFile(NO_COVER) if photo == NO_COVER else photo
            try:
                await message.edit_media(
                    InputMediaPhoto(media=media, caption=caption, parse_mode="HTML"),
                    reply_markup=markup,
                )
                return message
            except TelegramBadRequest as e:
                if "not modified" in str(e):
                    return message
                logger.warning("Не удалось сменить карточку (%s), отправляю заново", e)
        if edit:
            try:
                await message.delete()
            except TelegramBadRequest:
                pass
        return await send_photo_or_text(message, photo, caption, markup)

    async def show_final_card(message: Message, t: Track, header: str, edit: bool):
        """Итоговая карточка (без кнопок) — остаётся в чате как запись о добавлении."""
        caption = track_caption(t, header)
        if edit and message.photo:
            try:
                await message.edit_caption(caption=caption, parse_mode="HTML", reply_markup=None)
                return
            except TelegramBadRequest as e:
                if "not modified" in str(e):
                    return
        elif edit:
            await safe_edit(message, caption, None)
            return
        await send_photo_or_text(message, t.image or NO_COVER, caption, None)

    @dp.callback_query(F.data.startswith("nv:"))
    async def cb_navigate(call: CallbackQuery, state: FSMContext):
        data = await load_items(call, state)
        if data is None:
            return
        try:
            _, i, c = call.data.split(":")
            i, c = int(i), int(c)
            data["items"][i]["cands"][c]
        except (ValueError, IndexError, KeyError):
            await call.answer("⌛ Устаревшая кнопка", show_alert=True)
            return
        await call.answer()
        await send_card(call.message, data, i, c, edit=True)

    @dp.callback_query(F.data.startswith("fx:"))
    async def cb_fix(call: CallbackQuery, state: FSMContext):
        data = await load_items(call, state)
        if data is None:
            return
        try:
            i = int(call.data.split(":")[1])
            data["items"][i]
        except (ValueError, IndexError):
            await call.answer("⌛ Устаревшая кнопка", show_alert=True)
            return
        await state.set_state(UserStates.reviewing)
        await call.answer()
        await send_card(call.message, data, i, max(data["items"][i]["sel"], 0), edit=True)

    @dp.callback_query(F.data.startswith("rq:"))
    async def cb_requery(call: CallbackQuery, state: FSMContext):
        data = await load_items(call, state)
        if data is None:
            return
        try:
            i = int(call.data.split(":")[1])
            item = data["items"][i]
        except (ValueError, IndexError):
            await call.answer("⌛ Устаревшая кнопка", show_alert=True)
            return
        await state.set_state(UserStates.waiting_requery)
        await state.update_data(rq_idx=i)
        prompt = (
            f"✏️ Как искать «{esc(item['q'])}»?\n\n"
            "Напиши иначе — например <i>Исполнитель - Название</i> — или пришли ссылку на трек Spotify."
        )
        markup = kb.requery(single=data.get("mode") == "single")
        if getattr(call.message, "rich_message", None) is not None:
            # Rich-список остаётся на месте и обновится после нового поиска
            await call.message.answer(prompt, reply_markup=markup, parse_mode="HTML")
        else:
            await safe_edit(call.message, prompt, markup)
        await call.answer()

    @dp.message(UserStates.waiting_requery, F.text, NOT_COMMAND)
    async def process_requery(message: Message, state: FSMContext):
        data = await state.get_data()
        items, i = data.get("items") or [], data.get("rq_idx")
        if i is None or i >= len(items):
            await state.clear()
            await send_menu(message, message.from_user.id, "⌛ Список устарел — начни заново.")
            return
        lines = parse_input(message.text)
        if not lines:
            await message.answer("⚠️ Пришли название или ссылку:")
            return
        try:
            new_item = await resolve_line(lines[0])
        except SpotifyError as e:
            await message.answer(spotify_error_text(e))
            return
        if not new_item["cands"]:
            await message.answer(
                f"🤷 Ничего не нашёл по «{esc(new_item['q'])}». Попробуй ещё раз:",
                reply_markup=kb.requery(single=data.get("mode") == "single"),
                parse_mode="HTML",
            )
            return
        items[i] = new_item
        await state.set_state(UserStates.reviewing)
        await state.update_data(items=items, rq_idx=None)

        if new_item["link"]:
            new_item["confirmed"] = True
            if data.get("mode") == "single":
                await save_items(message, state, message.from_user.id, items, "single")
            else:
                await state.update_data(items=items, focus=i)
                await show_summary(message, state, message.from_user.id, edit=False)
            return
        if data.get("mode") != "single" and data.get("summary_msg_id"):
            # Rich-список: новый список с раскрытым пунктом, старый удаляется
            await state.update_data(focus=i)
            await show_summary(message, state, message.from_user.id, edit=False)
            return
        await send_card(message, {**data, "items": items}, i, 0, edit=False)

    @dp.message(UserStates.waiting_requery, NOT_COMMAND)
    async def process_requery_non_text(message: Message):
        await message.answer("⚠️ Пришли запрос текстом или ссылку на трек.")

    @dp.message(UserStates.reviewing, NOT_COMMAND)
    async def process_text_while_reviewing(message: Message):
        await message.answer(
            "👆 Сначала заверши выбор в сообщении выше: нажми нужный вариант, "
            "«✅ Сохранить» или «❌ Отмена»."
        )

    @dp.callback_query(F.data.startswith("rm:"))
    async def cb_remove_item(call: CallbackQuery, state: FSMContext):
        data = await load_items(call, state)
        if data is None:
            return
        try:
            i = int(call.data.split(":")[1])
            data["items"].pop(i)
        except (ValueError, IndexError):
            await call.answer("⌛ Устаревшая кнопка", show_alert=True)
            return
        await call.answer("Убрано из списка")
        if not data["items"]:
            await state.clear()
            await send_menu(call.message, call.from_user.id, "📭 Список пуст — ничего не сохранено.", edit=True)
            return
        await state.set_state(UserStates.reviewing)
        await state.update_data(items=data["items"], focus=None)
        await show_summary(call.message, state, call.from_user.id, edit=True)

    @dp.callback_query(F.data == "bk")
    async def cb_back_to_summary(call: CallbackQuery, state: FSMContext):
        data = await load_items(call, state)
        if data is None:
            return
        await state.set_state(UserStates.reviewing)
        await show_summary(call.message, state, call.from_user.id, edit=True)
        await call.answer()

    @dp.callback_query(F.data == "sv")
    async def cb_save(call: CallbackQuery, state: FSMContext):
        data = await load_items(call, state)
        if data is None:
            return
        await call.answer()
        await save_items(call.message, state, call.from_user.id, data["items"],
                         data.get("mode") or "add", edit=True)

    # ───────────── удаление ─────────────

    @dp.callback_query(F.data == "delete_song")
    async def cb_delete_song(call: CallbackQuery, state: FSMContext):
        if await closed_guard_call(call):
            return
        songs = await db.get_songs(call.from_user.id)
        if not songs:
            await call.answer("❌ Плейлист уже пуст!", show_alert=True)
            return
        if Config.RICH_UI and len(songs) <= PLAYLIST_RICH_MAX:
            # В rich-плейлисте у каждой песни своя кнопка «Удалить»
            await state.clear()
            await call.answer("Раскрой песню и нажми «🗑 Удалить»")
            await show_playlist(call.message, call.from_user.id, edit=True)
            return

        songs_list = "\n".join(song_line(i, s) for i, s in enumerate(songs, 1))
        if len(songs_list) > 3500:
            songs_list = songs_list[:3500] + "\n…"
        await state.set_state(UserStates.waiting_delete_num)
        await safe_edit(
            call.message,
            f"🗑 <b>Удаление песни</b>\n\nВаш плейлист:\n{songs_list}\n\n"
            f"Введите номер песни для удаления (1–{len(songs)}):",
            kb.cancel_button(),
        )
        await call.answer()

    @dp.message(UserStates.waiting_delete_num, NOT_COMMAND)
    async def process_delete_num(message: Message, state: FSMContext):
        user_id = message.from_user.id
        if await db.is_adding_closed():
            await state.clear()
            await message.answer("🔒 Приём песен закрыт.")
            return
        songs = await db.get_songs(user_id)
        try:
            num = int((message.text or "").strip())
            if not (1 <= num <= len(songs)):
                raise ValueError
        except ValueError:
            await message.answer(f"⚠️ Введите число от 1 до {len(songs)}:")
            return

        song = songs[num - 1]
        await db.delete_song(song["id"], user_id)
        await state.clear()
        await send_menu(message, user_id, f"✅ Удалено: {esc(song['title'])}")

    @dp.callback_query(F.data == "clear_playlist")
    async def cb_clear_playlist(call: CallbackQuery):
        if await closed_guard_call(call):
            return
        await safe_edit(
            call.message,
            "⚠️ <b>Вы уверены?</b>\nЭто удалит ВСЕ песни из вашего плейлиста!",
            kb.confirm_clear(),
        )
        await call.answer()

    @dp.callback_query(F.data == "confirm_clear")
    async def cb_confirm_clear(call: CallbackQuery):
        if await closed_guard_call(call):
            return
        await db.clear_playlist(call.from_user.id)
        await send_menu(call.message, call.from_user.id, "🗑 Плейлист очищен.", edit=True)
        await call.answer("✅ Плейлист очищен")

    @dp.callback_query(F.data == "back_to_menu")
    async def cb_back_menu(call: CallbackQuery, state: FSMContext):
        await state.clear()
        name = esc(call.from_user.first_name or "друг")
        await send_menu(call.message, call.from_user.id, f"🎵 Главное меню, {name}!", edit=True)
        await call.answer()

    @dp.callback_query(F.data == "cancel")
    async def cb_cancel(call: CallbackQuery, state: FSMContext):
        await state.clear()
        await send_menu(call.message, call.from_user.id, "❌ Отменено.", edit=True)
        await call.answer()

    # ═══════════════ ADMIN HANDLERS ════════════════

    def is_admin(user_id: int) -> bool:
        return user_id in Config.ADMIN_IDS

    async def admin_panel() -> tuple[str, Any]:
        limit = await db.get_limit()
        stats = await db.get_global_stats()
        closed = await db.is_adding_closed()
        order_mode = await db.get_setting("order_mode", "roundrobin")
        deadline = await get_deadline(db)
        playlist_url = await db.get_setting("playlist_url")

        if deadline:
            dl_text = fmt_local(deadline)
            if await db.get_setting("deadline_done") == "1":
                dl_text += " (прошёл)"
        else:
            dl_text = "не задан"
        max_sec = await db.get_max_duration()
        max_text = format_duration(max_sec * 1000) if max_sec else "без лимита"
        search_ok = "✅" if spotify else "❌"
        build_ok = "✅" if spotify and spotify.can_edit_playlists else "❌"

        text = (
            "🔐 <b>Панель администратора</b>\n\n"
            f"👥 Пользователей: {stats['users']}\n"
            f"🎵 Песен: {stats['songs']}" + (f" (из них старых текстом: {stats['legacy']})" if stats['legacy'] else "") + "\n"
            f"⏱ Длительность: {format_duration(stats['duration_ms'], long=True)}\n"
            f"📊 Лимит плейлиста: {limit}\n"
            f"⏱ Макс. длина песни: {max_text}\n"
            f"⏰ Дедлайн: {dl_text}\n"
            f"📥 Приём песен: {'закрыт 🔒' if closed else 'открыт'}\n"
            f"🎧 Spotify: поиск {search_ok} · сборка плейлиста {build_ok}\n"
            f"🔗 Плейлист: {esc(playlist_url) if playlist_url else 'ещё не создан'}\n\n"
            "Выберите действие:"
        )
        return text, kb.admin_menu(closed, order_mode, max_text)

    @dp.message(Command("admin"))
    async def cmd_admin(message: Message, state: FSMContext):
        if not is_admin(message.from_user.id):
            await message.answer("🚫 Нет доступа.")
            return
        await state.clear()
        text, markup = await admin_panel()
        await message.answer(text, reply_markup=markup, parse_mode="HTML",
                             disable_web_page_preview=True)

    async def admin_only(call: CallbackQuery) -> bool:
        if not is_admin(call.from_user.id):
            await call.answer("🚫 Нет доступа")
            return False
        return True

    @dp.callback_query(F.data == "admin_back")
    async def admin_back(call: CallbackQuery, state: FSMContext):
        if not await admin_only(call):
            return
        await state.clear()
        text, markup = await admin_panel()
        await safe_edit(call.message, text, markup)
        await call.answer()

    @dp.callback_query(F.data == "admin_view_all")
    async def admin_view_all(call: CallbackQuery):
        if not await admin_only(call):
            return
        all_data = await db.get_all_playlists()
        limit = await db.get_limit()
        if not all_data:
            await call.answer("📭 Плейлистов нет", show_alert=True)
            return

        text = "📋 <b>Все плейлисты</b>\n\n"
        for user_data in all_data:
            uname = f"@{user_data['username']}" if user_data["username"] else f"id:{user_data['user_id']}"
            songs = user_data["songs_full"]
            bar = build_progress_bar(len(songs), limit, 10)
            text += f"👤 {esc(uname)} ({len(songs)}/{limit}) {bar}\n"
            for i, s in enumerate(songs, 1):
                text += song_line(i, s) + "\n"
            text += "\n"

        if len(text) > 4000:
            text = text[:3900] + "\n… (список слишком длинный, используйте экспорт)"
        await safe_edit(call.message, text, kb.admin_back())
        await call.answer()

    @dp.callback_query(F.data == "admin_export")
    async def admin_export(call: CallbackQuery):
        if not await admin_only(call):
            return
        await call.answer("📤 Генерирую CSV...")

        all_data = await db.get_all_playlists()
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow([
            "user_id", "username", "song_number", "song_title",
            "spotify_uri", "spotify_url", "duration", "added_at",
        ])
        for user_data in all_data:
            for i, song in enumerate(user_data["songs_full"], 1):
                writer.writerow([
                    user_data["user_id"],
                    user_data["username"] or "",
                    i,
                    song["title"],
                    song.get("spotify_uri") or "",
                    song.get("spotify_url") or "",
                    format_duration(song["duration_ms"]) if song.get("duration_ms") else "",
                    song["added_at"],
                ])

        csv_bytes = output.getvalue().encode("utf-8-sig")
        now = datetime.now(Config.TIMEZONE)
        await call.message.answer_document(
            BufferedInputFile(csv_bytes, filename=f"playlists_{now.strftime('%Y%m%d_%H%M%S')}.csv"),
            caption=f"📊 Экспорт плейлистов от {now.strftime('%d.%m.%Y %H:%M')}",
        )

    @dp.callback_query(F.data == "admin_set_limit")
    async def admin_set_limit(call: CallbackQuery, state: FSMContext):
        if not await admin_only(call):
            return
        limit = await db.get_limit()
        await state.set_state(UserStates.admin_waiting_limit)
        await safe_edit(
            call.message,
            f"⚙️ <b>Изменение лимита</b>\n\nТекущий лимит: {limit} песен\n\nВведите новое значение (1–200):",
            kb.cancel_button(),
        )
        await call.answer()

    @dp.message(UserStates.admin_waiting_limit, NOT_COMMAND)
    async def process_admin_limit(message: Message, state: FSMContext):
        if not is_admin(message.from_user.id):
            return
        try:
            new_limit = int((message.text or "").strip())
            if not (1 <= new_limit <= 200):
                raise ValueError
        except ValueError:
            await message.answer("⚠️ Введите число от 1 до 200:")
            return
        await db.set_limit(new_limit)
        await state.clear()
        text, markup = await admin_panel()
        await message.answer(f"✅ Лимит изменён на {new_limit} песен!\n\n" + text,
                             reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True)

    # ── Максимальная длина песни ──
    @dp.callback_query(F.data == "adm_maxdur")
    async def adm_max_duration(call: CallbackQuery, state: FSMContext):
        if not await admin_only(call):
            return
        max_sec = await db.get_max_duration()
        current = format_duration(max_sec * 1000) if max_sec else "без лимита"
        await state.set_state(UserStates.admin_waiting_max_duration)
        await safe_edit(
            call.message,
            f"⏱ <b>Максимальная длина песни</b>\n\nСейчас: {current}\n\n"
            "Пришлите минуты или минуты:секунды, например <code>5</code> или <code>5:30</code> "
            "(от 0:30 до 60:00). <code>0</code> — без ограничения.\n\n"
            "Песни длиннее нельзя будет добавить ни в боте, ни в Mini App. "
            "Уже добавленные останутся.",
            kb.admin_max_duration(bool(max_sec)),
        )
        await call.answer()

    async def apply_max_duration(seconds: int) -> str:
        await db.set_max_duration(seconds)
        if not seconds:
            return "✅ Ограничение длины песни снято."
        text = f"✅ Максимальная длина песни: {format_duration(seconds * 1000)}."
        longer = await db.count_longer_than(seconds)
        if longer:
            text += f"\nℹ️ Уже добавлено песен длиннее: {longer}. Они остались в плейлистах."
        return text

    @dp.message(UserStates.admin_waiting_max_duration, NOT_COMMAND)
    async def process_admin_max_duration(message: Message, state: FSMContext):
        if not is_admin(message.from_user.id):
            return
        seconds = parse_max_duration(message.text or "")
        if seconds is None:
            await message.answer(
                "⚠️ Не понял. Пришлите, например, <code>5</code> или <code>5:30</code> "
                "(от 0:30 до 60:00), <code>0</code> — без ограничения.", parse_mode="HTML")
            return
        done = await apply_max_duration(seconds)
        await state.clear()
        text, markup = await admin_panel()
        await message.answer(done + "\n\n" + text, reply_markup=markup, parse_mode="HTML",
                             disable_web_page_preview=True)

    @dp.callback_query(F.data == "adm_maxdur_clear")
    async def adm_max_duration_clear(call: CallbackQuery, state: FSMContext):
        if not await admin_only(call):
            return
        done = await apply_max_duration(0)
        await state.clear()
        text, markup = await admin_panel()
        await safe_edit(call.message, done + "\n\n" + text, markup)
        await call.answer()

    @dp.callback_query(F.data == "admin_stats")
    async def admin_stats(call: CallbackQuery):
        if not await admin_only(call):
            return
        stats = await db.get_global_stats()
        limit = await db.get_limit()
        counts = await db.get_user_counts()
        full = sum(1 for c in counts.values() if c["total"] >= limit)
        empty = sum(1 for c in counts.values() if c["total"] == 0)
        text = (
            "📈 <b>Статистика бота</b>\n\n"
            f"👥 Всего пользователей: {stats['users']}\n"
            f"   ├ заполнили лимит: {full}\n"
            f"   └ без песен: {empty}\n"
            f"🎵 Всего песен в базе: {stats['songs']}\n"
            f"   ├ найдено в Spotify: {stats['linked']}\n"
            f"   └ текстом: {stats['legacy']}\n"
            f"⏱ Длительность плейлиста: {format_duration(stats['duration_ms'], long=True)}\n"
            f"📊 Текущий лимит: {limit} песен\n"
            f"📅 Дата генерации: {datetime.now(Config.TIMEZONE).strftime('%d.%m.%Y %H:%M')}"
        )
        await safe_edit(call.message, text, kb.admin_back())
        await call.answer()

    # ── Сборка плейлиста ──
    @dp.callback_query(F.data == "adm_build")
    async def adm_build(call: CallbackQuery):
        if not await admin_only(call):
            return
        await call.answer("⏳ Собираю…")
        msg = await safe_edit(call.message, "⏳ Собираю плейлист в Spotify…")
        try:
            rep = await build_playlist(db, spotify)
        except Exception as e:  # noqa: BLE001
            logger.exception("Сборка плейлиста")
            await safe_edit(msg, f"❌ Не удалось собрать плейлист:\n{esc(e)}", kb.admin_back())
            return
        await safe_edit(msg, build_report(rep), kb.admin_back())

    # ── Дедлайн ──
    @dp.callback_query(F.data == "adm_deadline")
    async def adm_deadline(call: CallbackQuery, state: FSMContext):
        if not await admin_only(call):
            return
        deadline = await get_deadline(db)
        current = fmt_local(deadline) if deadline else "не задан"
        tz_name = getattr(Config.TIMEZONE, "key", str(Config.TIMEZONE))
        await state.set_state(UserStates.admin_waiting_deadline)
        await safe_edit(
            call.message,
            f"📅 <b>Дедлайн приёма песен</b>\n\nСейчас: {current}\n\n"
            f"Пришлите дату и время ({esc(tz_name)}), например: <code>25.12.2026 19:00</code>\n\n"
            "• За сутки до дедлайна бот напомнит тем, кто не добрал лимит.\n"
            "• В момент дедлайна закроет приём, соберёт плейлист в Spotify и пришлёт ссылку админам.",
            kb.admin_deadline(bool(deadline)),
        )
        await call.answer()

    @dp.message(UserStates.admin_waiting_deadline, NOT_COMMAND)
    async def process_admin_deadline(message: Message, state: FSMContext):
        if not is_admin(message.from_user.id):
            return
        dt = parse_deadline(message.text or "")
        if dt is None:
            await message.answer("⚠️ Не понял дату. Формат: <code>25.12.2026 19:00</code>", parse_mode="HTML")
            return
        if dt <= datetime.now(timezone.utc):
            await message.answer("⚠️ Эта дата уже прошла. Пришлите дату в будущем:")
            return
        await set_deadline(db, dt)
        await db.set_setting("adding_closed", "0")
        await state.clear()
        text, markup = await admin_panel()
        await message.answer(f"✅ Дедлайн: {fmt_local(dt)}. Приём песен открыт.\n\n" + text,
                             reply_markup=markup, parse_mode="HTML", disable_web_page_preview=True)

    @dp.callback_query(F.data == "adm_dl_clear")
    async def adm_dl_clear(call: CallbackQuery, state: FSMContext):
        if not await admin_only(call):
            return
        await state.clear()
        await set_deadline(db, None)
        text, markup = await admin_panel()
        await safe_edit(call.message, "🗑 Дедлайн убран.\n\n" + text, markup)
        await call.answer()

    @dp.callback_query(F.data == "adm_toggle_close")
    async def adm_toggle_close(call: CallbackQuery):
        if not await admin_only(call):
            return
        closed = await db.is_adding_closed()
        await db.set_setting("adding_closed", "0" if closed else "1")
        text, markup = await admin_panel()
        await safe_edit(call.message, text, markup)
        await call.answer("🔓 Приём открыт" if closed else "🔒 Приём закрыт")

    @dp.callback_query(F.data == "adm_order")
    async def adm_order(call: CallbackQuery):
        if not await admin_only(call):
            return
        mode = await db.get_setting("order_mode", "roundrobin")
        new_mode = "shuffle" if mode == "roundrobin" else "roundrobin"
        await db.set_setting("order_mode", new_mode)
        text, markup = await admin_panel()
        await safe_edit(call.message, text, markup)
        await call.answer(
            "🔀 Треки будут перемешаны" if new_mode == "shuffle"
            else "🔁 По одной песне от каждого по кругу"
        )


# ────────────────────── MAIN ──────────────────────────

async def create_spotify(db: Database) -> Optional[SpotifyClient]:
    if not Config.spotify_enabled():
        logger.warning("⚠️ SPOTIFY_CLIENT_ID/SECRET не заданы — песни сохраняются текстом, как раньше")
        return None

    # Spotify может выдать новый refresh token — храним актуальный в базе.
    # Если в переменных окружения задан новый токен, он важнее сохранённого.
    env_rt = Config.SPOTIFY_REFRESH_TOKEN
    if env_rt and env_rt != await db.get_setting("spotify_rt_env"):
        await db.set_setting("spotify_rt_env", env_rt)
        await db.set_setting("spotify_rt", None)
        refresh_token = env_rt
    else:
        refresh_token = await db.get_setting("spotify_rt") or env_rt

    async def save_refresh_token(token: str):
        await db.set_setting("spotify_rt", token)

    client = SpotifyClient(
        Config.SPOTIFY_CLIENT_ID, Config.SPOTIFY_CLIENT_SECRET,
        refresh_token=refresh_token, market=Config.SPOTIFY_MARKET,
        on_refresh_token=save_refresh_token, proxy=Config.SPOTIFY_PROXY,
    )
    try:
        await client.check_app_auth()
        logger.info("🎧 Spotify: поиск подключён")
    except Exception as e:  # noqa: BLE001
        logger.error("❌ Spotify: не удалось авторизоваться (%s) — проверьте CLIENT_ID/SECRET", e)
    if client.can_edit_playlists:
        try:
            me = await client.get_me()
            logger.info("🎧 Spotify: плейлисты будут создаваться в аккаунте %s", me.get("display_name") or me.get("id"))
        except Exception as e:  # noqa: BLE001
            logger.error("❌ Spotify: refresh token не работает (%s)", e)
    else:
        logger.warning("⚠️ SPOTIFY_REFRESH_TOKEN не задан — сборка плейлиста недоступна")
    return client


async def backfill_covers(db: Database, spotify: Optional[SpotifyClient]) -> None:
    """Догружает обложки и альбомы для песен, сохранённых старой версией бота."""
    if spotify is None:
        return
    rows = await db.get_songs_without_cover()
    if not rows:
        return
    logger.info("🖼 Догружаю обложки для %s песен…", len(rows))
    cache: dict[str, Optional[Track]] = {}
    done = missing = 0
    for row in rows:
        track_id = row["spotify_uri"].rsplit(":", 1)[-1]
        try:
            if track_id not in cache:
                cache[track_id] = await spotify.get_track(track_id)
                await asyncio.sleep(0.2)
        except SpotifyRateLimited as e:
            logger.warning("🖼 Spotify ограничил запросы — продолжу при следующем запуске (%s)", e)
            break
        except SpotifyError as e:
            logger.warning("🖼 Не удалось получить трек %s: %s", track_id, e)
            continue
        track = cache[track_id]
        if track is None:
            missing += 1
            # Помечаем, чтобы не спрашивать снова при каждом запуске
            await db.update_song_meta(row["id"], Track(
                id=track_id, uri=row["spotify_uri"], name="", artists="", album="",
                duration_ms=0, url="",
            ))
            continue
        await db.update_song_meta(row["id"], track)
        done += 1
    logger.info("🖼 Обложки: обновлено %s, не найдено в Spotify %s", done, missing)


async def main():
    db = Database(Config.DB_PATH)
    os.makedirs(os.path.dirname(Config.DB_PATH) or ".", exist_ok=True)
    await db.init()

    spotify = await create_spotify(db)

    bot = Bot(token=Config.BOT_TOKEN)
    dp = Dispatcher(storage=SQLiteStorage(Config.DB_PATH))
    dp.message.outer_middleware(EnsureUserMiddleware(db))
    dp.callback_query.outer_middleware(EnsureUserMiddleware(db))

    register_handlers(dp, db, spotify)

    try:
        await bot.set_my_commands([
            BotCommand(command="start", description="Главное меню"),
            BotCommand(command="playlist", description="Мой плейлист"),
            BotCommand(command="help", description="Помощь"),
        ])
    except Exception:  # noqa: BLE001
        logger.warning("Не удалось установить список команд")

    web_runner = None
    if Config.WEBAPP_URL:
        try:
            web_runner = await start_webapp(db, spotify, Config.BOT_TOKEN, Config.WEBAPP_PORT)
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
                text="🎧 Плейлист", web_app=WebAppInfo(url=Config.WEBAPP_URL + "/"),
            ))
            logger.info("🎧 Mini App: %s", Config.WEBAPP_URL)
        except Exception:  # noqa: BLE001
            logger.exception("❌ Mini App не запустился — бот работает без него")
    else:
        logger.info("ℹ️ WEBAPP_URL не задан — Mini App выключен")

    kb = Keyboards()
    watcher = asyncio.create_task(deadline_loop(bot, db, spotify, kb.main_menu))
    backfill = asyncio.create_task(backfill_covers(db, spotify))

    logger.info("🎵 Music Playlist Bot запускается...")
    try:
        await dp.start_polling(bot, skip_updates=True)
    finally:
        watcher.cancel()
        backfill.cancel()
        if web_runner:
            await web_runner.cleanup()
        if spotify:
            await spotify.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
