#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Music Playlist Bot — builder.py
#
# Сборка общего плейлиста в Spotify, дедлайн турнира, рассылки.

import asyncio
import html
import logging
import random
import re
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from typing import Optional

from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError, TelegramBadRequest, TelegramRetryAfter
from aiogram.types import InlineKeyboardMarkup

from config import Config
from database import Database
from spotify import SpotifyClient, format_duration

logger = logging.getLogger(__name__)

REMIND_BEFORE = timedelta(hours=24)


# ───────────── порядок треков ─────────────

def order_uris(rows: list[dict], mode: str = "roundrobin", rng: Optional[random.Random] = None) -> list[str]:
    """
    roundrobin — по одной песне от каждого участника по кругу (участники в случайном порядке),
    shuffle    — полностью случайный порядок.
    Дубли между участниками сохраняются — это часть механики.
    """
    rng = rng or random.Random()
    if mode == "shuffle":
        uris = [r["spotify_uri"] for r in rows]
        rng.shuffle(uris)
        return uris

    per_user: "OrderedDict[int, list[str]]" = OrderedDict()
    for r in rows:
        per_user.setdefault(r["user_id"], []).append(r["spotify_uri"])
    queues = list(per_user.values())
    rng.shuffle(queues)
    result: list[str] = []
    depth = max((len(q) for q in queues), default=0)
    for i in range(depth):
        for q in queues:
            if i < len(q):
                result.append(q[i])
    return result


# ───────────── сборка ─────────────

async def build_playlist(db: Database, spotify: Optional[SpotifyClient]) -> dict:
    """Создаёт (или перезаписывает) общий плейлист. Возвращает отчёт."""
    if spotify is None or not spotify.can_edit_playlists:
        raise RuntimeError(
            "Spotify не подключён для записи: задайте SPOTIFY_CLIENT_ID, "
            "SPOTIFY_CLIENT_SECRET и SPOTIFY_REFRESH_TOKEN."
        )

    rows = await db.get_songs_for_build()
    if not rows:
        raise RuntimeError("Нет ни одной песни, найденной в Spotify.")

    mode = await db.get_setting("order_mode", "roundrobin")
    uris = order_uris(rows, mode)
    stats = await db.get_global_stats()
    users = len({r["user_id"] for r in rows})
    duration = sum(int(r["duration_ms"] or 0) for r in rows)

    name = await db.get_setting("playlist_name", Config.PLAYLIST_NAME)
    now_local = datetime.now(Config.TIMEZONE).strftime("%d.%m.%Y %H:%M")
    description = (
        f"Собрано ботом: {len(uris)} песен от {users} участников. Обновлено {now_local}."
    )

    playlist_id = await db.get_setting("playlist_id")
    playlist_url = await db.get_setting("playlist_url")
    created = False
    if playlist_id and await spotify.playlist_exists(playlist_id):
        await spotify.update_playlist_details(playlist_id, name, description)
    else:
        pl = await spotify.create_playlist(name, description, public=Config.PLAYLIST_PUBLIC)
        playlist_id, playlist_url = pl["id"], pl["url"]
        await db.set_setting("playlist_id", playlist_id)
        await db.set_setting("playlist_url", playlist_url)
        created = True

    await spotify.replace_playlist_items(playlist_id, uris)
    await db.set_setting("playlist_built_at", datetime.now(timezone.utc).isoformat())

    return {
        "url": playlist_url,
        "count": len(uris),
        "users": users,
        "duration_ms": duration,
        "legacy": stats["legacy"],
        "created": created,
        "mode": mode,
    }


def build_report(rep: dict) -> str:
    lines = [
        "🎧 <b>Плейлист " + ("создан" if rep["created"] else "обновлён") + "</b>",
        "",
        f"🎵 Треков: {rep['count']} от {rep['users']} участников",
        f"⏱ Длительность: {format_duration(rep['duration_ms'], long=True)}",
        f"🔁 Порядок: {'вперемешку' if rep['mode'] == 'shuffle' else 'по кругу'}",
    ]
    if rep["legacy"]:
        lines.append(
            f"⚠️ Не вошли {rep['legacy']} песен, добавленных текстом и не найденных в Spotify."
        )
    lines += ["", f"🔗 {html.escape(rep['url'] or '')}"]
    return "\n".join(lines)


# ───────────── дедлайн ─────────────

_DT_RE = re.compile(
    r"^\s*(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?\s+(\d{1,2})[:.](\d{2})\s*$"
)


def parse_deadline(text: str, now: Optional[datetime] = None) -> Optional[datetime]:
    """«25.12.2026 19:00» или «25.12 19:00» в часовом поясе бота → datetime (UTC)."""
    m = _DT_RE.match(text or "")
    if not m:
        return None
    day, month, year, hour, minute = m.groups()
    now = now or datetime.now(Config.TIMEZONE)
    if year is None:
        year = now.year
    else:
        year = int(year)
        if year < 100:
            year += 2000
    try:
        local = datetime(int(year), int(month), int(day), int(hour), int(minute),
                         tzinfo=Config.TIMEZONE)
    except ValueError:
        return None
    # «25.12 19:00» без года и уже в прошлом → следующий год
    if m.group(3) is None and local < now:
        local = local.replace(year=local.year + 1)
    return local.astimezone(timezone.utc)


def fmt_local(dt_utc: datetime) -> str:
    return dt_utc.astimezone(Config.TIMEZONE).strftime("%d.%m.%Y %H:%M")


async def get_deadline(db: Database) -> Optional[datetime]:
    raw = await db.get_setting("deadline")
    return datetime.fromisoformat(raw) if raw else None


async def set_deadline(db: Database, dt_utc: Optional[datetime]):
    await db.set_setting("deadline", dt_utc.isoformat() if dt_utc else None)
    await db.set_setting("reminder_sent", None)
    await db.set_setting("deadline_done", None)


# ───────────── рассылка ─────────────

async def broadcast(
    bot: Bot, user_ids: list[int], text: str, reply_markup: Optional[InlineKeyboardMarkup] = None
) -> tuple[int, int]:
    sent = failed = 0
    for uid in user_ids:
        for _ in range(2):
            try:
                await bot.send_message(uid, text, reply_markup=reply_markup, parse_mode="HTML")
                sent += 1
                break
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
            except (TelegramForbiddenError, TelegramBadRequest):
                failed += 1
                break
            except Exception:  # noqa: BLE001
                logger.exception("Не удалось отправить сообщение %s", uid)
                failed += 1
                break
        await asyncio.sleep(0.05)
    return sent, failed


async def notify_admins(bot: Bot, text: str, reply_markup=None):
    for admin_id in Config.ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text, parse_mode="HTML", reply_markup=reply_markup)
        except Exception:  # noqa: BLE001
            logger.exception("Не удалось уведомить админа %s", admin_id)


async def check_deadline(bot: Bot, db: Database, spotify: Optional[SpotifyClient], menu_markup):
    deadline = await get_deadline(db)
    if not deadline or await db.get_setting("deadline_done") == "1":
        return
    now = datetime.now(timezone.utc)

    # Напоминание за сутки
    if await db.get_setting("reminder_sent") != "1" and now >= deadline - REMIND_BEFORE:
        await db.set_setting("reminder_sent", "1")
        if deadline - now > timedelta(hours=1):
            limit = await db.get_limit()
            counts = await db.get_user_counts()
            targets = [
                uid for uid, c in counts.items()
                if c["total"] < limit or c["legacy"] > 0
            ]
            for uid in targets:
                c = counts[uid]
                text = (
                    f"⏰ <b>Приём песен закроется {fmt_local(deadline)}</b>\n\n"
                    f"📊 У тебя {c['total']}/{limit} песен."
                )
                if c["legacy"]:
                    text += (
                        f"\n📝 {c['legacy']} из них добавлены текстом и не попадут в плейлист, "
                        f"пока не выберешь трек в Spotify."
                    )
                await broadcast(bot, [uid], text, menu_markup(c["legacy"] > 0))
            logger.info("⏰ Напоминания отправлены: %s", len(targets))

    # Дедлайн наступил
    if now >= deadline:
        await db.set_setting("deadline_done", "1")
        await db.set_setting("adding_closed", "1")
        logger.info("🏁 Дедлайн наступил — приём закрыт, собираем плейлист")
        try:
            rep = await build_playlist(db, spotify)
        except Exception as e:  # noqa: BLE001
            logger.exception("Автосборка плейлиста не удалась")
            await notify_admins(
                bot,
                "🏁 Дедлайн наступил, приём песен закрыт.\n\n"
                f"❌ Собрать плейлист не удалось: {html.escape(str(e))}\n"
                "Соберите вручную: /admin → 🎧 Собрать плейлист",
            )
            return
        await notify_admins(bot, "🏁 Дедлайн наступил, приём закрыт.\n\n" + build_report(rep))
        user_ids = await db.get_all_user_ids()
        sent, failed = await broadcast(
            bot, user_ids,
            "🏁 <b>Приём песен закрыт — плейлист турнира готов!</b>\n\n"
            f"🎵 {rep['count']} песен · ⏱ {format_duration(rep['duration_ms'], long=True)}\n"
            f"🔗 {html.escape(rep['url'] or '')}\n\nУдачи за столом 🂡",
        )
        logger.info("📨 Ссылка разослана: %s, ошибок: %s", sent, failed)


async def deadline_loop(bot: Bot, db: Database, spotify: Optional[SpotifyClient], menu_markup,
                        interval: int = 30):
    while True:
        try:
            await check_deadline(bot, db, spotify, menu_markup)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("Ошибка в проверке дедлайна")
        await asyncio.sleep(interval)
