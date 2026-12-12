#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Music Playlist Bot — bot.py

import asyncio
import csv
import html
import io
import logging
import os
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, Optional

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand, BufferedInputFile, CallbackQuery, Message, TelegramObject,
)

from builder import (
    broadcast, build_playlist, build_report, deadline_loop, fmt_local,
    get_deadline, parse_deadline, set_deadline,
)
from config import Config
from database import Database
from keyboards import Keyboards
from matching import CONFIDENT, ParsedLine, parse_input, pick_best
from spotify import (
    SpotifyClient, SpotifyError, SpotifyRateLimited, Track, format_duration,
)
from storage import SQLiteStorage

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


# Команды (/admin и т.п.) не считаются вводом в диалоге
NOT_COMMAND = ~F.text.startswith("/")

STATUS_MARK = {"ok": "", "warn": "⚠️", "none": "❌", "dup": "🔁"}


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
    try:
        result = await message.edit_text(text, reply_markup=reply_markup, parse_mode="HTML")
        return result if isinstance(result, Message) else message
    except TelegramBadRequest as e:
        if "not modified" in str(e):
            return message
        return await message.answer(text, reply_markup=reply_markup, parse_mode="HTML")


def resolve_item(line: ParsedLine, tracks: list[Track], link: bool) -> dict:
    """Пункт черновика: варианты (лучший первым) и выбранный вариант."""
    if link:
        return {
            "q": tracks[0].title if tracks else line.raw,
            "query": line.query, "link": True,
            "cands": [t.to_dict() for t in tracks],
            "sel": 0 if tracks else -1, "score": 1.0,
        }
    best, score = pick_best(line.query, tracks)
    if best > 0:
        tracks = [tracks[best]] + tracks[:best] + tracks[best + 1:]
    return {
        "q": line.raw, "query": line.query, "link": False,
        "cands": [t.to_dict() for t in tracks],
        "sel": 0 if tracks else -1, "score": score,
    }


def item_statuses(items: list[dict], existing_uris: set) -> list[str]:
    seen = set(existing_uris)
    result = []
    for it in items:
        if it["sel"] < 0:
            result.append("none")
            continue
        uri = it["cands"][it["sel"]]["uri"]
        if uri in seen:
            result.append("dup")
            continue
        seen.add(uri)
        weak = not it.get("link") and not it.get("confirmed") and it["score"] < CONFIDENT
        result.append("warn" if weak else "ok")
    return result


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

    async def get_playlist_text(user_id: int) -> tuple[str, bool]:
        """Формирует текст плейлиста пользователя."""
        songs = await db.get_songs(user_id)
        limit = await db.get_limit()
        count = len(songs)
        legacy = sum(1 for s in songs if not s.get("spotify_uri"))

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
        if legacy:
            text += (
                f"\n\n📝 — добавлены текстом ({legacy} шт.) и не попадут в плейлист Spotify. "
                f"Нажми «🔗 Найти в Spotify старые песни»."
            )
        status = await status_line()
        if status:
            text += f"\n\n{status}"
        if len(text) > 4000:
            text = text[:3990] + "\n…"
        return text, legacy > 0

    async def menu_text(user_id: int, header: str) -> tuple[str, bool]:
        songs = await db.get_songs(user_id)
        limit = await db.get_limit()
        legacy = sum(1 for s in songs if not s.get("spotify_uri"))
        text = f"{header}\n\n📊 Плейлист: {len(songs)}/{limit}\n{build_progress_bar(len(songs), limit)}"
        status = await status_line()
        if status:
            text += f"\n\n{status}"
        return text, legacy > 0

    async def send_menu(message: Message, user_id: int, header: str, edit: bool = False):
        text, has_legacy = await menu_text(user_id, header)
        if edit:
            await safe_edit(message, text, kb.main_menu(has_legacy))
        else:
            await message.answer(text, reply_markup=kb.main_menu(has_legacy), parse_mode="HTML")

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
        has_legacy = any(not s.get("spotify_uri") for s in songs)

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
        await message.answer(text, reply_markup=kb.main_menu(has_legacy), parse_mode="HTML")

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

    @dp.message(Command("playlist"))
    async def cmd_playlist(message: Message, state: FSMContext):
        await state.clear()
        text, has_legacy = await get_playlist_text(message.from_user.id)
        await message.answer(text, reply_markup=kb.playlist_actions(has_legacy), parse_mode="HTML")

    @dp.callback_query(F.data == "view_playlist")
    async def cb_view_playlist(call: CallbackQuery, state: FSMContext):
        await state.clear()
        text, has_legacy = await get_playlist_text(call.from_user.id)
        await safe_edit(call.message, text, kb.playlist_actions(has_legacy))
        await call.answer()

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
            f"🎵 <b>Добавление песен</b>\n\n{how}\n\n📊 Осталось мест: {remaining}/{limit}",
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
        await state.set_data({"mode": "single", "items": [item]})
        await message.answer(
            f"🔍 «{esc(item['q'])}» — выбери трек:",
            reply_markup=kb.candidates(0, item["cands"], single=True),
            parse_mode="HTML",
        )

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
        statuses = item_statuses(items, existing)

        lines = []
        for i, (it, st) in enumerate(zip(items, statuses), 1):
            if st == "none":
                lines.append(f"{i}. ❌ «{esc(short(it['q'], 60))}» — не найдено")
                continue
            t = it["cands"][it["sel"]]
            title = esc(short(f"{t['artists']} — {t['name']}", 70))
            dur = format_duration(t["duration_ms"])
            mark = {"ok": "✅", "warn": "⚠️", "dup": "🔁"}[st]
            lines.append(f"{i}. {mark} {title} · {dur}")
            if st == "warn":
                lines.append(f"      ↳ запрос: «{esc(short(it['q'], 50))}»")

        savable = sum(1 for st in statuses if st in ("ok", "warn"))
        header = "🔗 <b>Старые песни → Spotify</b>" if mode == "relink" else "📋 <b>Проверь список</b>"
        text = header + "\n\n" + "\n".join(lines)

        legend = []
        if "warn" in statuses:
            legend.append("⚠️ — проверь, тот ли трек")
        if "none" in statuses:
            legend.append("❌ — не найдено, не сохранится")
        if "dup" in statuses:
            legend.append("🔁 — уже есть в твоём плейлисте, не сохранится")
        if legend:
            text += "\n\n" + "\n".join(legend)
        text += "\n\nНажми номер, чтобы выбрать другой трек или исправить запрос."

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

        markup = kb.summary([STATUS_MARK[s] for s in statuses], save_count)
        if edit:
            await safe_edit(message, text, markup)
        else:
            await message.answer(text, reply_markup=markup, parse_mode="HTML")

    async def save_items(message: Message, state: FSMContext, user_id: int, items: list[dict],
                         mode: str, edit: bool = False):
        songs = await db.get_songs(user_id)
        existing = {s["spotify_uri"] for s in songs if s.get("spotify_uri")}
        none = dups = no_room = 0
        saved: list[Track] = []

        if mode in ("add", "single"):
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
                if len(to_add) >= remaining:
                    no_room += 1
                    continue
                existing.add(t.uri)
                to_add.append((t.title, t))
                saved.append(t)
            await db.add_songs(user_id, to_add)
        else:  # relink
            for it in items:
                if it["sel"] < 0:
                    none += 1
                    continue
                t = Track.from_dict(it["cands"][it["sel"]])
                if t.uri in existing:
                    dups += 1
                    continue
                existing.add(t.uri)
                await db.link_song(it["song_id"], user_id, t)
                saved.append(t)

        await state.clear()

        if mode == "single" and len(saved) == 1:
            header = f"✅ Добавлено: {esc(saved[0].title)} · {saved[0].duration}"
        elif mode == "single" and dups:
            header = "🔁 Этот трек уже есть в твоём плейлисте."
        elif mode == "single" and no_room:
            header = "❌ Плейлист уже заполнен."
        else:
            verb = "Найдено в Spotify" if mode == "relink" else "Сохранено"
            header = f"✅ {verb}: {len(saved)}"
            if dups:
                header += f"\n🔁 Пропущено дублей: {dups}"
            if none:
                header += f"\n❌ Не найдено: {none}" + (" (остались текстом)" if mode == "relink" else "")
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
        item["sel"], item["confirmed"] = c, True
        await state.set_state(UserStates.reviewing)
        await state.update_data(items=data["items"])
        await call.answer()
        if data.get("mode") == "single":
            await save_items(call.message, state, call.from_user.id, data["items"], "single", edit=True)
        else:
            await show_summary(call.message, state, call.from_user.id, edit=True)

    async def show_item(message: Message, data: dict, i: int, edit: bool):
        item = data["items"][i]
        single = data.get("mode") == "single"
        if item["cands"]:
            text = (
                f"✏️ <b>Пункт {i + 1}</b>: «{esc(item['q'])}»\n\nВыбери правильный трек "
                f"или нажми «Искать иначе»:"
            )
        else:
            text = (
                f"✏️ <b>Пункт {i + 1}</b>: «{esc(item['q'])}»\n\n🤷 Ничего не найдено. "
                f"Нажми «Искать иначе» и напиши запрос по-другому или пришли ссылку."
            )
        markup = kb.candidates(i, item["cands"], single=single, selected=item["sel"])
        if edit:
            await safe_edit(message, text, markup)
        else:
            await message.answer(text, reply_markup=markup, parse_mode="HTML")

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
        await show_item(call.message, data, i, edit=True)
        await call.answer()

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
        await safe_edit(
            call.message,
            f"✏️ Как искать «{esc(item['q'])}»?\n\n"
            "Напиши иначе — например <i>Исполнитель - Название</i> — или пришли ссылку на трек Spotify.",
            kb.requery(single=data.get("mode") == "single"),
        )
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
        if "song_id" in items[i]:
            new_item["song_id"] = items[i]["song_id"]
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
                await state.update_data(items=items)
                await show_summary(message, state, message.from_user.id, edit=False)
            return
        await show_item(message, {**data, "items": items}, i, edit=False)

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
        await state.update_data(items=data["items"])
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

    # ───────────── привязка старых текстовых песен ─────────────

    @dp.callback_query(F.data == "relink")
    async def cb_relink(call: CallbackQuery, state: FSMContext):
        if spotify is None:
            await call.answer("Spotify пока не подключён.", show_alert=True)
            return
        if await closed_guard_call(call):
            return
        legacy = await db.get_legacy_songs(call.from_user.id)
        if not legacy:
            await call.answer("Все песни уже найдены в Spotify 👍", show_alert=True)
            return
        await call.answer()
        await state.clear()
        batch = legacy[:Config.BULK_MAX]
        lines, extra = [], []
        for s in batch:
            parsed = parse_input(s["title"])
            if parsed:
                lines.append(parsed[0])
                extra.append({"song_id": s["id"], "q": s["title"]})
        progress = await safe_edit(call.message, f"🔍 Ищу в Spotify: 0/{len(lines)}…")
        items, note = await resolve_many(progress, lines, extra)
        if len(legacy) > len(batch):
            note = (note + "\n" if note else "") + \
                f"Остальные {len(legacy) - len(batch)} — после сохранения нажми кнопку ещё раз."
        if not items:
            await safe_edit(progress, note or "⚠️ Ничего не получилось.", kb.main_menu(True))
            return
        await state.set_state(UserStates.reviewing)
        await state.set_data({"mode": "relink", "items": items, "note": note})
        await show_summary(progress, state, call.from_user.id, edit=True)

    # ───────────── удаление ─────────────

    @dp.callback_query(F.data == "delete_song")
    async def cb_delete_song(call: CallbackQuery, state: FSMContext):
        if await closed_guard_call(call):
            return
        songs = await db.get_songs(call.from_user.id)
        if not songs:
            await call.answer("❌ Плейлист уже пуст!", show_alert=True)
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
        search_ok = "✅" if spotify else "❌"
        build_ok = "✅" if spotify and spotify.can_edit_playlists else "❌"

        text = (
            "🔐 <b>Панель администратора</b>\n\n"
            f"👥 Пользователей: {stats['users']}\n"
            f"🎵 Песен: {stats['songs']} (в Spotify: {stats['linked']}, текстом: {stats['legacy']})\n"
            f"⏱ Длительность: {format_duration(stats['duration_ms'], long=True)}\n"
            f"📊 Лимит плейлиста: {limit}\n"
            f"⏰ Дедлайн: {dl_text}\n"
            f"📥 Приём песен: {'закрыт 🔒' if closed else 'открыт'}\n"
            f"🎧 Spotify: поиск {search_ok} · сборка плейлиста {build_ok}\n"
            f"🔗 Плейлист: {esc(playlist_url) if playlist_url else 'ещё не создан'}\n\n"
            "Выберите действие:"
        )
        return text, kb.admin_menu(closed, order_mode)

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
        await safe_edit(msg, build_report(rep), kb.admin_after_build())

    @dp.callback_query(F.data == "adm_broadcast")
    async def adm_broadcast(call: CallbackQuery):
        if not await admin_only(call):
            return
        url = await db.get_setting("playlist_url")
        if not url:
            await call.answer("Сначала соберите плейлист.", show_alert=True)
            return
        await call.answer("📨 Рассылаю…")
        stats = await db.get_global_stats()
        sent, failed = await broadcast(
            call.bot, await db.get_all_user_ids(),
            "🎧 <b>Плейлист турнира готов!</b>\n\n"
            f"🎵 {stats['linked']} песен · ⏱ {format_duration(stats['duration_ms'], long=True)}\n"
            f"🔗 {esc(url)}",
        )
        await call.message.answer(f"📨 Разослано: {sent}, не доставлено: {failed}")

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
            "• В момент дедлайна закроет приём, соберёт плейлист в Spotify и разошлёт ссылку всем.",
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

    # ── Старые текстовые песни ──
    @dp.callback_query(F.data == "adm_autolink")
    async def adm_autolink(call: CallbackQuery):
        if not await admin_only(call):
            return
        if spotify is None:
            await call.answer("Spotify не подключён.", show_alert=True)
            return
        legacy = await db.get_legacy_songs()
        if not legacy:
            await call.answer("Текстовых песен нет 👍", show_alert=True)
            return
        await call.answer()
        msg = await safe_edit(call.message, f"⏳ Ищу в Spotify {len(legacy)} песен…")

        linked = unsure = not_found = 0
        note = ""
        user_uris: dict[int, set] = {}
        for n, s in enumerate(legacy, 1):
            uid = s["user_id"]
            if uid not in user_uris:
                user_uris[uid] = {x["spotify_uri"] for x in await db.get_songs(uid) if x.get("spotify_uri")}
            parsed = parse_input(s["title"])
            if not parsed:
                not_found += 1
                continue
            try:
                item = await resolve_line(parsed[0])
            except SpotifyError as e:
                note = "\n\n" + spotify_error_text(e) + f" Обработано {n - 1} из {len(legacy)}."
                break
            if item["sel"] < 0:
                not_found += 1
            elif item["link"] or item["score"] >= CONFIDENT:
                t = Track.from_dict(item["cands"][0])
                if t.uri in user_uris[uid]:
                    unsure += 1
                else:
                    user_uris[uid].add(t.uri)
                    await db.link_song(s["id"], uid, t)
                    linked += 1
            else:
                unsure += 1
            if n % 10 == 0:
                await safe_edit(msg, f"⏳ Ищу в Spotify: {n}/{len(legacy)}…")
            await asyncio.sleep(0.15)

        await safe_edit(
            msg,
            "🔗 <b>Автопривязка</b>\n\n"
            f"✅ Найдено уверенно: {linked}\n"
            f"⚠️ Не уверен: {unsure}\n"
            f"❌ Не найдено: {not_found}\n\n"
            "Сомнительные и ненайденные остались текстом — авторы могут выбрать трек сами "
            "(кнопка «📣 Попросить привязать»)." + note,
            kb.admin_back(),
        )

    @dp.callback_query(F.data == "adm_remind_relink")
    async def adm_remind_relink(call: CallbackQuery):
        if not await admin_only(call):
            return
        counts = await db.get_user_counts()
        targets = [uid for uid, c in counts.items() if c["legacy"] > 0]
        if not targets:
            await call.answer("Текстовых песен нет 👍", show_alert=True)
            return
        await call.answer("📨 Рассылаю…")
        sent = failed = 0
        for uid in targets:
            s, f = await broadcast(
                call.bot, [uid],
                f"🔗 У тебя {counts[uid]['legacy']} песен добавлены текстом — бот не знает, "
                "какой именно трек ты имел в виду, и они не попадут в плейлист.\n\n"
                "Нажми «🔗 Найти в Spotify старые песни» и проверь варианты 👇",
                kb.main_menu(True),
            )
            sent, failed = sent + s, failed + f
        await call.message.answer(f"📨 Разослано: {sent}, не доставлено: {failed}")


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

    kb = Keyboards()
    watcher = asyncio.create_task(deadline_loop(bot, db, spotify, kb.main_menu))

    logger.info("🎵 Music Playlist Bot запускается...")
    try:
        await dp.start_polling(bot, skip_updates=True)
    finally:
        watcher.cancel()
        if spotify:
            await spotify.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
