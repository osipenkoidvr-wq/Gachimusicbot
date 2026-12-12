#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Music Playlist Bot — storage.py
#
# FSM-хранилище aiogram в той же SQLite-базе, чтобы черновики списков
# и незавершённые диалоги переживали перезапуск бота на хостинге.

import json
from typing import Any, Dict, Optional

import aiosqlite
from aiogram.fsm.state import State
from aiogram.fsm.storage.base import BaseStorage, StateType, StorageKey


def _key(key: StorageKey) -> str:
    return ":".join(
        str(p) for p in (
            key.bot_id, key.chat_id, key.user_id, key.thread_id or 0,
            key.business_connection_id or "", key.destiny,
        )
    )


class SQLiteStorage(BaseStorage):
    def __init__(self, db_path: str):
        self.db_path = db_path

    async def set_state(self, key: StorageKey, state: StateType = None) -> None:
        value = state.state if isinstance(state, State) else state
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT INTO fsm (key, state, data) VALUES (?, ?, NULL) "
                "ON CONFLICT(key) DO UPDATE SET state = excluded.state",
                (_key(key), value),
            )
            await db.commit()

    async def get_state(self, key: StorageKey) -> Optional[str]:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute("SELECT state FROM fsm WHERE key = ?", (_key(key),)) as cur:
                row = await cur.fetchone()
                return row[0] if row else None

    async def set_data(self, key: StorageKey, data: Dict[str, Any]) -> None:
        payload = json.dumps(dict(data), ensure_ascii=False) if data else None
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                "INSERT INTO fsm (key, state, data) VALUES (?, NULL, ?) "
                "ON CONFLICT(key) DO UPDATE SET data = excluded.data",
                (_key(key), payload),
            )
            await db.commit()

    async def get_data(self, key: StorageKey) -> Dict[str, Any]:
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute("SELECT data FROM fsm WHERE key = ?", (_key(key),)) as cur:
                row = await cur.fetchone()
                return json.loads(row[0]) if row and row[0] else {}

    async def close(self) -> None:
        pass
