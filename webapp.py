#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Music Playlist Bot — webapp.py
#
# Сервер Telegram Mini App «Мой плейлист»: страница и JSON API.
# Каждый запрос подписан Telegram (initData) — пользователь видит и меняет
# только свой плейлист. Правила те же, что в боте: лимит, дубли, закрытие приёма.

import asyncio
import logging
import os
import time
from datetime import datetime, timezone
from typing import Optional

from aiohttp import web
from aiogram.utils.web_app import safe_parse_webapp_init_data

from builder import get_deadline
from config import Config
from database import Database
from matching import ParsedLine, is_too_long, item_statuses, parse_input, resolve_item, to_search_query
from spotify import SpotifyClient, SpotifyError, SpotifyRateLimited, Track, format_duration

logger = logging.getLogger(__name__)

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
INIT_DATA_MAX_AGE = 24 * 3600     # подпись Telegram действительна сутки
TRACK_CACHE_TTL = 6 * 3600        # треки из поиска, которые можно добавить по id
RESTORE_TTL = 60                  # сколько секунд «Вернуть» действует в обход лимита длины
MAX_TEXT = 6000                   # длина вставленного списка


def track_json(t: Track, existing: set = frozenset()) -> dict:
    return {
        "id": t.id, "uri": t.uri, "name": t.name, "artists": t.artists, "album": t.album,
        "duration_ms": t.duration_ms, "url": t.url, "image": t.image,
        "year": t.year, "album_type": t.album_type, "explicit": t.explicit,
        "in_playlist": t.uri in existing,
    }


def song_json(s: dict) -> dict:
    return {
        "id": s["id"], "title": s["title"], "name": s.get("track_name") or s["title"],
        "artists": s.get("artists") or "", "duration_ms": int(s.get("duration_ms") or 0),
        "image": s.get("image") or "", "album": s.get("album") or "",
        "year": (s.get("release_date") or "")[:4], "album_type": s.get("album_type") or "",
        "url": s.get("spotify_url") or "", "uri": s.get("spotify_uri") or "",
        "legacy": not s.get("spotify_uri"),
    }


class MiniApp:
    def __init__(self, db: Database, spotify: Optional[SpotifyClient], bot_token: str):
        self.db = db
        self.spotify = spotify
        self.bot_token = bot_token
        self._tracks: dict[str, tuple[Track, float]] = {}
        self._deleted: dict[tuple[int, str], float] = {}
        self._locks: dict[int, asyncio.Lock] = {}

    # ───────────── служебное ─────────────

    def lock(self, uid: int) -> asyncio.Lock:
        """Одна операция изменения плейлиста пользователя за раз (двойные нажатия)."""
        return self._locks.setdefault(uid, asyncio.Lock())

    def remember(self, tracks: list[Track]) -> None:
        now = time.time()
        for t in tracks:
            self._tracks[t.id] = (t, now)
        if len(self._tracks) > 5000:
            cutoff = now - TRACK_CACHE_TTL
            self._tracks = {k: v for k, v in self._tracks.items() if v[1] > cutoff}

    async def track_by_id(self, track_id: str) -> Optional[Track]:
        hit = self._tracks.get(track_id)
        if hit and time.time() - hit[1] < TRACK_CACHE_TTL:
            return hit[0]
        if self.spotify is None:
            return None
        t = await self.spotify.get_track(track_id)
        if t:
            self.remember([t])
        return t

    async def state(self, uid: int) -> dict:
        songs = await self.db.get_songs(uid)
        deadline = await get_deadline(self.db)
        closed = await self.db.is_adding_closed()
        return {
            "songs": [song_json(s) for s in songs],
            "limit": await self.db.get_limit(),
            "max_sec": await self.db.get_max_duration(),
            "count": len(songs),
            "total_ms": sum(int(s.get("duration_ms") or 0) for s in songs),
            "closed": closed,
            "deadline": deadline.astimezone(Config.TIMEZONE).strftime("%d.%m, %H:%M")
            if deadline and deadline > datetime.now(timezone.utc) else "",
            "spotify": self.spotify is not None,
        }

    @staticmethod
    def error(text: str, status: int = 400) -> web.Response:
        return web.json_response({"error": text}, status=status)

    def spotify_error(self, e: Exception) -> web.Response:
        if isinstance(e, SpotifyRateLimited):
            minutes = max(1, round(e.retry_after / 60))
            return self.error(f"Spotify временно ограничил запросы. Попробуй через ~{minutes} мин.", 429)
        return self.error("Spotify сейчас недоступен. Попробуй чуть позже.", 502)

    async def resolve_line(self, line: ParsedLine) -> dict:
        if line.track_id:
            t = await self.track_by_id(line.track_id)
            tracks = [t] if t else []
            return resolve_item(line, tracks, link=True)
        tracks = await self.spotify.search_tracks(line.query)
        self.remember(tracks)
        return resolve_item(line, tracks, link=False)

    # ───────────── приложение ─────────────

    def make_app(self) -> web.Application:
        app = web.Application(middlewares=[self.auth_middleware], client_max_size=256 * 1024)
        app.router.add_get("/", self.page)
        app.router.add_get("/health", self.health)
        app.router.add_get("/api/state", self.api_state)
        app.router.add_get("/api/search", self.api_search)
        app.router.add_post("/api/resolve", self.api_resolve)
        app.router.add_post("/api/add", self.api_add)
        app.router.add_post("/api/delete", self.api_delete)
        app.router.add_post("/api/reorder", self.api_reorder)
        return app

    @web.middleware
    async def auth_middleware(self, request: web.Request, handler):
        if not request.path.startswith("/api/"):
            return await handler(request)
        init_data = request.headers.get("X-Telegram-Init-Data", "")
        try:
            data = safe_parse_webapp_init_data(self.bot_token, init_data)
        except (ValueError, TypeError):
            return self.error("Открой плейлист через бота в Telegram.", 401)
        auth_ts = data.auth_date.timestamp() if data.auth_date else 0
        if not data.user or time.time() - auth_ts > INIT_DATA_MAX_AGE:
            return self.error("Сессия устарела — открой плейлист заново из бота.", 401)
        request["uid"] = data.user.id
        await self.db.ensure_user(data.user.id, data.user.username)
        return await handler(request)

    async def page(self, request: web.Request) -> web.Response:
        resp = web.FileResponse(os.path.join(STATIC_DIR, "miniapp.html"))
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    async def health(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def api_state(self, request: web.Request) -> web.Response:
        return web.json_response(await self.state(request["uid"]))

    async def api_search(self, request: web.Request) -> web.Response:
        q = (request.query.get("q") or "").strip()[:200]
        if not q:
            return web.json_response({"tracks": []})
        if self.spotify is None:
            return self.error("Поиск Spotify не подключён.", 503)
        lines = parse_input(q)
        try:
            if lines and lines[0].track_id:
                t = await self.track_by_id(lines[0].track_id)
                tracks = [t] if t else []
            else:
                tracks = await self.spotify.search_tracks(to_search_query(q))
                self.remember(tracks)
        except SpotifyError as e:
            return self.spotify_error(e)
        existing = {s["spotify_uri"] for s in await self.db.get_songs(request["uid"]) if s.get("spotify_uri")}
        return web.json_response({"tracks": [track_json(t, existing) for t in tracks]})

    async def api_resolve(self, request: web.Request) -> web.Response:
        """Вставленный список → пункты с найденными треками для проверки."""
        uid = request["uid"]
        body = await request.json()
        text = str(body.get("text") or "")[:MAX_TEXT]
        lines = parse_input(text)
        if not lines:
            return self.error("Пустой список — по одной песне или ссылке на строку.")
        if self.spotify is None:
            return self.error("Поиск Spotify не подключён.", 503)
        songs = await self.db.get_songs(uid)
        remaining = await self.db.get_limit() - len(songs)
        single = bool(body.get("single"))
        cap = len(lines) if single else max(0, min(remaining, Config.BULK_MAX))
        note = ""
        if not single and len(lines) > cap:
            note = (f"Взяты первые {cap}: " +
                    (f"осталось мест {max(remaining, 0)}." if remaining <= Config.BULK_MAX
                     else f"за раз — до {Config.BULK_MAX}.") +
                    f" Ещё {len(lines) - cap} не обработаны.")
            lines = lines[:cap]
        items = []
        try:
            for line in lines[: (1 if single else len(lines))]:
                items.append(await self.resolve_line(line))
                await asyncio.sleep(0.12)
        except SpotifyError as e:
            if not items:
                return self.spotify_error(e)
            note = (note + " " if note else "") + f"Spotify ограничил запросы — обработано {len(items)} из {len(lines)}."
        existing = {s["spotify_uri"] for s in songs if s.get("spotify_uri")}
        statuses = item_statuses(items, existing, await self.db.get_max_duration())
        out = []
        for it, st in zip(items, statuses):
            out.append({
                "q": it["q"], "status": st, "sel": it["sel"], "link": it["link"],
                "cands": [track_json(Track.from_dict(c), existing) for c in it["cands"]],
            })
        return web.json_response({"items": out, "note": note, "remaining": max(remaining, 0)})

    async def api_add(self, request: web.Request) -> web.Response:
        uid = request["uid"]
        body = await request.json()
        ids = [str(x) for x in (body.get("ids") or [])][: Config.BULK_MAX]
        position = body.get("position")
        position = int(position) if isinstance(position, int) and position > 0 else None
        if not ids:
            return self.error("Нечего добавлять.")
        if await self.db.is_adding_closed():
            return self.error("Приём песен закрыт.", 409)
        async with self.lock(uid):
            songs = await self.db.get_songs(uid)
            existing = {s["spotify_uri"] for s in songs if s.get("spotify_uri")}
            remaining = await self.db.get_limit() - len(songs)
            max_sec = await self.db.get_max_duration()
            to_add, dups, no_room, missing, too_long = [], 0, 0, 0, 0
            try:
                for tid in ids:
                    t = await self.track_by_id(tid)
                    if t is None:
                        missing += 1
                        continue
                    if t.uri in existing:
                        dups += 1
                        continue
                    # Только что удалённую песню можно вернуть, даже если лимит ввели позже
                    restored = time.time() - self._deleted.get((uid, t.uri), 0) < RESTORE_TTL
                    if is_too_long(t.duration_ms, max_sec) and not restored:
                        too_long += 1
                        continue
                    if len(to_add) >= remaining:
                        no_room += 1
                        continue
                    existing.add(t.uri)
                    to_add.append((t.title, t))
            except SpotifyError as e:
                return self.spotify_error(e)
            await self.db.add_songs(uid, to_add, position=position)
        return web.json_response({
            "added": len(to_add), "duplicates": dups, "no_room": no_room, "missing": missing,
            "too_long": too_long, "max_text": format_duration(max_sec * 1000),
            "state": await self.state(uid),
        })

    async def api_delete(self, request: web.Request) -> web.Response:
        uid = request["uid"]
        body = await request.json()
        try:
            song_id = int(body.get("id"))
        except (TypeError, ValueError):
            return self.error("Нет песни.")
        if await self.db.is_adding_closed():
            return self.error("Приём песен закрыт — менять плейлист нельзя.", 409)
        async with self.lock(uid):
            song = await self.db.get_song(song_id, uid)
            if song is None:
                return web.json_response({"deleted": None, "state": await self.state(uid)})
            await self.db.delete_song(song_id, uid)
            now = time.time()
            self._deleted = {k: v for k, v in self._deleted.items() if now - v < RESTORE_TTL}
            if song.get("spotify_uri"):
                self._deleted[(uid, song["spotify_uri"])] = now
        return web.json_response({"deleted": song_json(song), "state": await self.state(uid)})

    async def api_reorder(self, request: web.Request) -> web.Response:
        uid = request["uid"]
        body = await request.json()
        try:
            ids = [int(x) for x in body.get("ids") or []]
        except (TypeError, ValueError):
            return self.error("Неверный порядок.")
        if await self.db.is_adding_closed():
            return self.error("Приём песен закрыт — менять плейлист нельзя.", 409)
        async with self.lock(uid):
            ok = await self.db.reorder_songs(uid, ids)
        if not ok:
            return web.json_response({"error": "Плейлист изменился — обновил список.",
                                      "state": await self.state(uid)}, status=409)
        return web.json_response({"state": await self.state(uid)})


async def start_webapp(db: Database, spotify: Optional[SpotifyClient], bot_token: str,
                       port: int) -> web.AppRunner:
    runner = web.AppRunner(MiniApp(db, spotify, bot_token).make_app(), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    logger.info("🌐 Mini App слушает порт %s", port)
    return runner
