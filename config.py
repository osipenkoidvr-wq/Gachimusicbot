#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Music Playlist Bot — config.py

import logging
import os
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off", "нет")


def _tz(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning("Неизвестный часовой пояс %r — используется Europe/Moscow", name)
        return ZoneInfo("Europe/Moscow")


class Config:
    # Telegram Bot Token (обязательно). Bothost подставляет BOT_TOKEN автоматически.
    BOT_TOKEN: str = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN") or ""

    # ID администраторов (через запятую, например: "123456789,987654321")
    _admin_ids_raw: str = os.getenv("ADMIN_IDS", "")
    ADMIN_IDS: list[int] = [
        int(x.strip())
        for x in _admin_ids_raw.split(",")
        if x.strip().isdigit()
    ]

    # ── Spotify ──
    # Client ID / Secret — из https://developer.spotify.com/dashboard (нужны для поиска)
    SPOTIFY_CLIENT_ID: str = os.getenv("SPOTIFY_CLIENT_ID", "").strip()
    SPOTIFY_CLIENT_SECRET: str = os.getenv("SPOTIFY_CLIENT_SECRET", "").strip()
    # Refresh token админа — для создания плейлиста (tools/get_spotify_token.py)
    SPOTIFY_REFRESH_TOKEN: str = os.getenv("SPOTIFY_REFRESH_TOKEN", "").strip()
    # Страна каталога для поиска (необязательно), например DE или KZ
    SPOTIFY_MARKET: str = os.getenv("SPOTIFY_MARKET", "").strip().upper()
    # HTTP-прокси для запросов к Spotify, если сервер не может достучаться напрямую
    SPOTIFY_PROXY: str = os.getenv("SPOTIFY_PROXY", "").strip()

    # ── Плейлист ──
    PLAYLIST_NAME: str = os.getenv("PLAYLIST_NAME", "GachiParty Poker 🂡")
    PLAYLIST_PUBLIC: bool = _flag("PLAYLIST_PUBLIC", True)

    # ── Прочее ──
    TIMEZONE: ZoneInfo = _tz(os.getenv("BOT_TIMEZONE") or os.getenv("TZ") or "Europe/Moscow")
    # База обязательно в /app/data на Bothost — эта папка не стирается при обновлениях
    DB_PATH: str = os.getenv("DATABASE_PATH") or os.path.join(BASE_DIR, "data", "playlist.db")
    # Сколько песен можно прислать одним сообщением-списком
    BULK_MAX: int = int(os.getenv("BULK_MAX", "30"))
    # Интерактивные списки на Rich Messages (Bot API 10.1+). 0 — старый вид.
    RICH_UI: bool = _flag("RICH_UI", True)

    # ── Mini App «Мой плейлист» ──
    # Публичный HTTPS-адрес бота (на Bothost: https://bot-…bothost.tech). Пусто — Mini App выключен.
    WEBAPP_URL: str = os.getenv("WEBAPP_URL", "").strip().rstrip("/")
    # Порт веб-сервера внутри контейнера (на Bothost — «Порт веб-приложения», по умолчанию 3000)
    WEBAPP_PORT: int = int(os.getenv("WEBAPP_PORT") or os.getenv("PORT") or "3000")

    if not BOT_TOKEN:
        raise ValueError("❌ BOT_TOKEN не задан в .env!")

    if not ADMIN_IDS:
        raise ValueError("❌ ADMIN_IDS не задан в .env!")

    @classmethod
    def spotify_enabled(cls) -> bool:
        return bool(cls.SPOTIFY_CLIENT_ID and cls.SPOTIFY_CLIENT_SECRET)
