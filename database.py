#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Music Playlist Bot — database.py

import logging
from typing import Iterable, Optional

import aiosqlite

logger = logging.getLogger(__name__)

# Колонки, добавленные для Spotify. Старые базы мигрируются автоматически.
SONG_EXTRA_COLUMNS = {
    "spotify_uri": "TEXT",
    "artists": "TEXT",
    "track_name": "TEXT",
    "duration_ms": "INTEGER",
    "spotify_url": "TEXT",
    "album": "TEXT",
    "image": "TEXT",
    "release_date": "TEXT",
    "album_type": "TEXT",
    "position": "INTEGER",   # порядок песен в плейлисте участника (Mini App)
}

SONG_FIELDS = (
    "id, user_id, title, added_at, spotify_uri, artists, track_name, duration_ms, spotify_url, "
    "album, image, release_date, album_type"
)


def _track_values(track) -> tuple:
    if track is None:
        return (None,) * 9
    return (track.uri, track.artists, track.name, track.duration_ms, track.url,
            track.album, track.image or None, track.release_date or None, track.album_type or None)


class Database:
    def __init__(self, db_path: str):
        self.db_path = db_path

    def connect(self):
        return aiosqlite.connect(self.db_path)

    async def init(self):
        """Создаёт таблицы при первом запуске и мигрирует старую схему."""
        async with self.connect() as db:
            await db.execute("PRAGMA journal_mode=WAL")
            await db.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id   INTEGER PRIMARY KEY,
                    username  TEXT,
                    joined_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
            """)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS songs (
                    id        INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id   INTEGER NOT NULL,
                    title     TEXT NOT NULL,
                    added_at  DATETIME DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (user_id) REFERENCES users(user_id)
                )
            """)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    key   TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS fsm (
                    key   TEXT PRIMARY KEY,
                    state TEXT,
                    data  TEXT
                )
            """)
            # Миграция: новые колонки для Spotify
            async with db.execute("PRAGMA table_info(songs)") as cur:
                existing = {row[1] for row in await cur.fetchall()}
            for col, col_type in SONG_EXTRA_COLUMNS.items():
                if col not in existing:
                    await db.execute(f"ALTER TABLE songs ADD COLUMN {col} {col_type}")
                    logger.info("🛠 Миграция: добавлена колонка songs.%s", col)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_songs_user ON songs(user_id)")
            # Песням без позиции — порядок добавления
            await db.execute("UPDATE songs SET position = id WHERE position IS NULL")
            # Дефолтный лимит = 30
            await db.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES ('max_songs', '30')"
            )
            await db.commit()
        logger.info("✅ База данных инициализирована: %s", self.db_path)

    # ───────────── настройки ─────────────

    async def get_setting(self, key: str, default: Optional[str] = None) -> Optional[str]:
        async with self.connect() as db:
            async with db.execute("SELECT value FROM settings WHERE key = ?", (key,)) as cur:
                row = await cur.fetchone()
                return row[0] if row else default

    async def set_setting(self, key: str, value: Optional[str]):
        async with self.connect() as db:
            if value is None:
                await db.execute("DELETE FROM settings WHERE key = ?", (key,))
            else:
                await db.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, str(value)),
                )
            await db.commit()

    async def get_limit(self) -> int:
        """Возвращает текущий лимит песен в плейлисте."""
        value = await self.get_setting("max_songs", "30")
        return int(value)

    async def set_limit(self, new_limit: int):
        """Устанавливает новый лимит песен."""
        await self.set_setting("max_songs", str(new_limit))

    async def get_max_duration(self) -> int:
        """Максимальная длительность одной песни в секундах, 0 — без ограничения."""
        return int(await self.get_setting("max_duration_sec", "0"))

    async def set_max_duration(self, seconds: int):
        await self.set_setting("max_duration_sec", str(seconds))

    async def count_longer_than(self, seconds: int) -> int:
        """Сколько уже добавленных песен длиннее лимита."""
        if not seconds:
            return 0
        async with self.connect() as db:
            async with db.execute(
                "SELECT COUNT(*) FROM songs WHERE duration_ms / 1000 > ?", (seconds,)
            ) as cur:
                return (await cur.fetchone())[0]

    async def is_adding_closed(self) -> bool:
        return await self.get_setting("adding_closed", "0") == "1"

    # ───────────── пользователи ─────────────

    async def ensure_user(self, user_id: int, username: Optional[str]):
        """Создаёт запись пользователя, если её нет, и обновляет username."""
        async with self.connect() as db:
            await db.execute(
                "INSERT INTO users (user_id, username) VALUES (?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET username = excluded.username "
                "WHERE users.username IS NOT excluded.username",
                (user_id, username),
            )
            await db.commit()

    async def get_all_user_ids(self) -> list[int]:
        async with self.connect() as db:
            async with db.execute("SELECT user_id FROM users ORDER BY joined_at") as cur:
                return [r[0] for r in await cur.fetchall()]

    async def get_user_counts(self) -> dict[int, dict]:
        """{user_id: {"total": N, "legacy": M}} для всех пользователей."""
        async with self.connect() as db:
            async with db.execute("""
                SELECT u.user_id,
                       COUNT(s.id),
                       SUM(CASE WHEN s.id IS NOT NULL AND s.spotify_uri IS NULL THEN 1 ELSE 0 END)
                FROM users u LEFT JOIN songs s ON s.user_id = u.user_id
                GROUP BY u.user_id
            """) as cur:
                return {
                    r[0]: {"total": r[1] or 0, "legacy": r[2] or 0}
                    for r in await cur.fetchall()
                }

    # ───────────── песни ─────────────

    async def get_songs(self, user_id: int) -> list[dict]:
        """Возвращает список песен пользователя."""
        async with self.connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                f"SELECT {SONG_FIELDS} FROM songs WHERE user_id = ? ORDER BY position, id",
                (user_id,),
            ) as cursor:
                return [dict(r) for r in await cursor.fetchall()]

    async def count_songs(self, user_id: int) -> int:
        async with self.connect() as db:
            async with db.execute(
                "SELECT COUNT(*) FROM songs WHERE user_id = ?", (user_id,)
            ) as cur:
                return (await cur.fetchone())[0]

    async def add_song(self, user_id: int, title: str, track=None):
        """Добавляет песню (track — объект spotify.Track или None для текста)."""
        await self.add_songs(user_id, [(title, track)])

    async def add_songs(self, user_id: int, items: Iterable[tuple], position: Optional[int] = None):
        """
        Добавляет несколько песен одной транзакцией: [(title, track|None), ...].
        position — вставить начиная с этого места (1 = первая), иначе в конец.
        """
        items = list(items)
        if not items:
            return
        async with self.connect() as db:
            async with db.execute(
                "SELECT COALESCE(MAX(position), 0) FROM songs WHERE user_id = ?", (user_id,)
            ) as cur:
                last = (await cur.fetchone())[0]
            if position is None or position > last:
                start = last + 1
            else:
                start = max(1, position)
                await db.execute(
                    "UPDATE songs SET position = position + ? WHERE user_id = ? AND position >= ?",
                    (len(items), user_id, start),
                )
            rows = [(user_id, title, *_track_values(track), start + k)
                    for k, (title, track) in enumerate(items)]
            await db.executemany(
                "INSERT INTO songs (user_id, title, spotify_uri, artists, track_name, "
                "duration_ms, spotify_url, album, image, release_date, album_type, position) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            await db.commit()

    async def reorder_songs(self, user_id: int, song_ids: list[int]) -> bool:
        """Новый порядок песен участника. Список должен содержать ровно все его песни."""
        async with self.connect() as db:
            async with db.execute("SELECT id FROM songs WHERE user_id = ?", (user_id,)) as cur:
                own = {r[0] for r in await cur.fetchall()}
            if len(song_ids) != len(own) or set(song_ids) != own:
                return False
            await db.executemany(
                "UPDATE songs SET position = ? WHERE id = ? AND user_id = ?",
                [(k + 1, sid, user_id) for k, sid in enumerate(song_ids)],
            )
            await db.commit()
            return True

    async def get_songs_without_cover(self) -> list[dict]:
        """Песни из Spotify, добавленные до того, как бот начал хранить обложку и альбом."""
        async with self.connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT id, spotify_uri FROM songs WHERE spotify_uri IS NOT NULL "
                "AND (image IS NULL OR album IS NULL) ORDER BY id"
            ) as cur:
                return [dict(r) for r in await cur.fetchall()]

    async def update_song_meta(self, song_id: int, track) -> None:
        """Дописывает обложку, альбом, год и тип релиза (название и URI не трогает)."""
        async with self.connect() as db:
            await db.execute(
                "UPDATE songs SET album = ?, image = ?, release_date = ?, album_type = ? WHERE id = ?",
                (track.album or "", track.image or "", track.release_date or None,
                 track.album_type or None, song_id),
            )
            await db.commit()

    async def get_song(self, song_id: int, user_id: int) -> Optional[dict]:
        async with self.connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                f"SELECT {SONG_FIELDS} FROM songs WHERE id = ? AND user_id = ?", (song_id, user_id)
            ) as cur:
                row = await cur.fetchone()
                return dict(row) if row else None

    async def delete_song(self, song_id: int, user_id: int):
        """Удаляет конкретную песню (с проверкой принадлежности)."""
        async with self.connect() as db:
            await db.execute(
                "DELETE FROM songs WHERE id = ? AND user_id = ?", (song_id, user_id)
            )
            await db.commit()

    async def clear_playlist(self, user_id: int):
        """Очищает весь плейлист пользователя."""
        async with self.connect() as db:
            await db.execute("DELETE FROM songs WHERE user_id = ?", (user_id,))
            await db.commit()

    async def get_songs_for_build(self) -> list[dict]:
        """Все привязанные к Spotify песни в порядке добавления."""
        async with self.connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT id, user_id, spotify_uri, duration_ms FROM songs "
                "WHERE spotify_uri IS NOT NULL ORDER BY user_id, position, id"
            ) as cur:
                return [dict(r) for r in await cur.fetchall()]

    async def get_all_playlists(self) -> list[dict]:
        """Возвращает все плейлисты всех пользователей (для админа)."""
        async with self.connect() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT user_id, username FROM users ORDER BY joined_at"
            ) as cur:
                users = await cur.fetchall()

            result = []
            for user in users:
                uid = user["user_id"]
                async with db.execute(
                    f"SELECT {SONG_FIELDS} FROM songs WHERE user_id = ? ORDER BY position, id",
                    (uid,),
                ) as scur:
                    songs = [dict(s) for s in await scur.fetchall()]
                result.append({
                    "user_id": uid,
                    "username": user["username"],
                    "songs": [s["title"] for s in songs],
                    "songs_full": songs,
                })
            return result

    async def get_global_stats(self) -> dict:
        """Возвращает глобальную статистику для админа."""
        async with self.connect() as db:
            async with db.execute("SELECT COUNT(*) FROM users") as c:
                users_count = (await c.fetchone())[0]
            async with db.execute("""
                SELECT COUNT(*),
                       SUM(CASE WHEN spotify_uri IS NOT NULL THEN 1 ELSE 0 END),
                       COALESCE(SUM(duration_ms), 0)
                FROM songs
            """) as c:
                songs_count, linked, duration = await c.fetchone()
        return {
            "users": users_count,
            "songs": songs_count,
            "linked": linked or 0,
            "legacy": songs_count - (linked or 0),
            "duration_ms": duration or 0,
        }
