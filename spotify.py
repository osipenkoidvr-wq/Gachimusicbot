#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Music Playlist Bot — spotify.py
#
# Минимальный асинхронный клиент Spotify Web API.
#   * Поиск треков — токен приложения (Client Credentials), аккаунт пользователя не нужен.
#   * Создание/наполнение плейлиста — токен админа (refresh token, получается один раз
#     скриптом tools/get_spotify_token.py).
# Эндпоинты плейлиста — новые /items (старые /tracks Spotify удалил в феврале 2026).

import asyncio
import base64
import logging
import time
from dataclasses import dataclass, asdict, fields
from typing import Awaitable, Callable, Optional

import aiohttp

logger = logging.getLogger(__name__)

API_URL = "https://api.spotify.com/v1"
TOKEN_URL = "https://accounts.spotify.com/api/token"

# Сколько вариантов показывать при поиске (в Development Mode максимум 10)
SEARCH_LIMIT = 5
# Добавлять в плейлист можно максимум 100 треков за запрос
ITEMS_CHUNK = 100


class SpotifyError(Exception):
    """Ошибка Spotify API."""


class SpotifyAuthError(SpotifyError):
    """Нет или неверные учётные данные."""


class SpotifyRateLimited(SpotifyError):
    """Превышен лимит/квота запросов."""

    def __init__(self, retry_after: int, reason: str = ""):
        super().__init__(f"Spotify rate limit ({reason or 'rate'}), retry after {retry_after}s")
        self.retry_after = retry_after
        self.reason = reason


@dataclass
class Track:
    id: str
    uri: str
    name: str
    artists: str
    album: str
    duration_ms: int
    url: str
    # Для карточки трека
    image: str = ""            # обложка альбома (самая крупная)
    release_date: str = ""     # «1975-10-31», «1975-10» или «1975»
    album_type: str = ""       # album / single / compilation
    explicit: bool = False

    @classmethod
    def from_api(cls, d: dict) -> "Track":
        album = d.get("album") or {}
        images = sorted(album.get("images") or [], key=lambda im: im.get("width") or 0, reverse=True)
        return cls(
            id=d["id"],
            uri=d["uri"],
            name=d.get("name") or "",
            artists=", ".join(a.get("name", "") for a in d.get("artists") or []),
            album=album.get("name") or "",
            duration_ms=int(d.get("duration_ms") or 0),
            url=(d.get("external_urls") or {}).get("spotify")
                or f"https://open.spotify.com/track/{d['id']}",
            image=images[0]["url"] if images and images[0].get("url") else "",
            release_date=album.get("release_date") or "",
            album_type=album.get("album_type") or "",
            explicit=bool(d.get("explicit")),
        )

    @classmethod
    def from_dict(cls, d: dict) -> "Track":
        # Черновики, сохранённые старой версией, могут не содержать новых полей
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in known})

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def title(self) -> str:
        return f"{self.artists} — {self.name}"

    @property
    def duration(self) -> str:
        return format_duration(self.duration_ms)

    @property
    def year(self) -> str:
        return self.release_date[:4] if self.release_date else ""


def format_duration(ms: int, long: bool = False) -> str:
    total = int(ms // 1000)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if long or h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


class SpotifyClient:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        refresh_token: Optional[str] = None,
        market: Optional[str] = None,
        on_refresh_token: Optional[Callable[[str], Awaitable[None]]] = None,
        proxy: Optional[str] = None,
    ):
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token or None
        self.market = market or None
        self.on_refresh_token = on_refresh_token
        # http://user:pass@host:port — если Spotify недоступен напрямую с сервера
        self.proxy = proxy or None

        self._session: Optional[aiohttp.ClientSession] = None
        self._app_token: Optional[str] = None
        self._app_exp = 0.0
        self._user_token: Optional[str] = None
        self._user_exp = 0.0
        self._lock = asyncio.Lock()

    # ───────────── служебное ─────────────

    @property
    def can_edit_playlists(self) -> bool:
        return bool(self.refresh_token)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
        return self._session

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()

    async def _token_request(self, data: dict) -> dict:
        session = await self._get_session()
        basic = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode()).decode()
        async with session.post(
            TOKEN_URL, data=data, headers={"Authorization": f"Basic {basic}"}, proxy=self.proxy
        ) as resp:
            body = await resp.json(content_type=None)
            if resp.status != 200:
                raise SpotifyAuthError(
                    f"Не удалось получить токен Spotify ({resp.status}): {body}"
                )
            return body

    async def _app_access_token(self, force: bool = False) -> str:
        async with self._lock:
            if force or not self._app_token or time.time() > self._app_exp - 60:
                body = await self._token_request({"grant_type": "client_credentials"})
                self._app_token = body["access_token"]
                self._app_exp = time.time() + int(body.get("expires_in", 3600))
            return self._app_token

    async def _user_access_token(self, force: bool = False) -> str:
        if not self.refresh_token:
            raise SpotifyAuthError(
                "SPOTIFY_REFRESH_TOKEN не задан — сборка плейлиста недоступна"
            )
        async with self._lock:
            if force or not self._user_token or time.time() > self._user_exp - 60:
                body = await self._token_request(
                    {"grant_type": "refresh_token", "refresh_token": self.refresh_token}
                )
                self._user_token = body["access_token"]
                self._user_exp = time.time() + int(body.get("expires_in", 3600))
                new_rt = body.get("refresh_token")
                if new_rt and new_rt != self.refresh_token:
                    # Spotify может выдать новый refresh token — сохраняем
                    self.refresh_token = new_rt
                    if self.on_refresh_token:
                        try:
                            await self.on_refresh_token(new_rt)
                        except Exception:  # noqa: BLE001
                            logger.exception("Не удалось сохранить новый refresh token")
            return self._user_token

    async def _request(
        self,
        method: str,
        path: str,
        *,
        user: bool = False,
        params: Optional[dict] = None,
        json: Optional[dict] = None,
        retries: int = 3,
    ):
        session = await self._get_session()
        url = path if path.startswith("http") else f"{API_URL}{path}"
        refreshed = False
        attempt = 0
        while True:
            attempt += 1
            token = await (self._user_access_token() if user else self._app_access_token())
            async with session.request(
                method, url, params=params, json=json,
                headers={"Authorization": f"Bearer {token}"}, proxy=self.proxy,
            ) as resp:
                if resp.status in (200, 201):
                    return await resp.json(content_type=None)
                if resp.status == 204:
                    return None

                text = await resp.text()

                if resp.status == 401 and not refreshed:
                    refreshed = True
                    if user:
                        await self._user_access_token(force=True)
                    else:
                        await self._app_access_token(force=True)
                    continue

                if resp.status == 429:
                    retry_after = int(resp.headers.get("Retry-After", "5") or 5)
                    reason = ""
                    try:
                        reason = (await resp.json(content_type=None)).get("error", {}).get("reason", "")
                    except Exception:  # noqa: BLE001
                        pass
                    # Короткую паузу ждём сами, длинную (исчерпана квота) отдаём наверх
                    if retry_after <= 30 and attempt <= retries:
                        logger.warning("Spotify 429, ждём %s с", retry_after)
                        await asyncio.sleep(retry_after + 0.5)
                        continue
                    raise SpotifyRateLimited(retry_after, reason)

                if resp.status >= 500 and attempt <= retries:
                    await asyncio.sleep(1.5 * attempt)
                    continue

                if resp.status in (401, 403):
                    raise SpotifyAuthError(f"Spotify {resp.status}: {text[:300]}")
                raise SpotifyError(f"Spotify {resp.status} {method} {path}: {text[:300]}")

    # ───────────── публичные методы ─────────────

    async def check_app_auth(self) -> None:
        await self._app_access_token(force=True)

    async def search_tracks(self, query: str, limit: int = SEARCH_LIMIT) -> list[Track]:
        params = {"q": query, "type": "track", "limit": max(1, min(limit, 10))}
        if self.market:
            params["market"] = self.market
        data = await self._request("GET", "/search", params=params)
        items = ((data or {}).get("tracks") or {}).get("items") or []
        return [Track.from_api(t) for t in items if t and t.get("id")]

    async def get_track(self, track_id: str) -> Optional[Track]:
        params = {"market": self.market} if self.market else None
        try:
            data = await self._request("GET", f"/tracks/{track_id}", params=params)
        except SpotifyError as e:
            if " 404 " in str(e) or " 400 " in str(e):
                return None
            raise
        return Track.from_api(data) if data and data.get("id") else None

    async def get_me(self) -> dict:
        return await self._request("GET", "/me", user=True)

    async def playlist_exists(self, playlist_id: str) -> bool:
        try:
            await self._request(
                "GET", f"/playlists/{playlist_id}", user=True, params={"fields": "id"}
            )
            return True
        except SpotifyAuthError:
            raise
        except SpotifyError as e:
            if " 404 " in str(e):
                return False
            raise

    async def create_playlist(self, name: str, description: str = "", public: bool = True) -> dict:
        data = await self._request(
            "POST", "/me/playlists", user=True,
            json={"name": name, "description": description, "public": public},
        )
        return {
            "id": data["id"],
            "url": (data.get("external_urls") or {}).get("spotify")
                   or f"https://open.spotify.com/playlist/{data['id']}",
        }

    async def update_playlist_details(self, playlist_id: str, name: str, description: str):
        await self._request(
            "PUT", f"/playlists/{playlist_id}", user=True,
            json={"name": name, "description": description},
        )

    async def save_to_library(self, uris: list[str]) -> None:
        """
        Добавляет объекты в медиатеку пользователя (PUT /me/library, до 40 URI).
        Нужно для плейлистов: созданные через API не всегда попадают в медиатеку сами.
        """
        for i in range(0, len(uris), 40):
            await self._request(
                "PUT", "/me/library", user=True, params={"uris": ",".join(uris[i:i + 40])}
            )

    async def replace_playlist_items(self, playlist_id: str, uris: list[str]) -> None:
        """Полностью заменяет содержимое плейлиста (дубли сохраняются)."""
        first, rest = uris[:ITEMS_CHUNK], uris[ITEMS_CHUNK:]
        await self._request(
            "PUT", f"/playlists/{playlist_id}/items", user=True, json={"uris": first}
        )
        for i in range(0, len(rest), ITEMS_CHUNK):
            await self._request(
                "POST", f"/playlists/{playlist_id}/items", user=True,
                json={"uris": rest[i:i + ITEMS_CHUNK]},
            )
