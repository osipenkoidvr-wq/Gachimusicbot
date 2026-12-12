#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Music Playlist Bot — keyboards.py

from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder


def _short(text: str, limit: int = 58) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


class Keyboards:

    def main_menu(self, has_legacy: bool = False) -> InlineKeyboardMarkup:
        """Главное меню пользователя."""
        builder = InlineKeyboardBuilder()
        builder.row(
            InlineKeyboardButton(text="➕ Добавить песни", callback_data="add_song"),
            InlineKeyboardButton(text="📋 Мой плейлист", callback_data="view_playlist")
        )
        builder.row(
            InlineKeyboardButton(text="🗑 Удалить песню", callback_data="delete_song"),
            InlineKeyboardButton(text="🗑🗑 Очистить всё", callback_data="clear_playlist")
        )
        if has_legacy:
            builder.row(
                InlineKeyboardButton(text="🔗 Найти в Spotify старые песни", callback_data="relink")
            )
        return builder.as_markup()

    def playlist_actions(self, has_legacy: bool = False) -> InlineKeyboardMarkup:
        """Меню действий при просмотре плейлиста."""
        builder = InlineKeyboardBuilder()
        builder.row(
            InlineKeyboardButton(text="➕ Добавить", callback_data="add_song"),
            InlineKeyboardButton(text="🗑 Удалить", callback_data="delete_song")
        )
        if has_legacy:
            builder.row(
                InlineKeyboardButton(text="🔗 Найти в Spotify старые песни", callback_data="relink")
            )
        builder.row(
            InlineKeyboardButton(text="🏠 Главное меню", callback_data="back_to_menu")
        )
        return builder.as_markup()

    def cancel_button(self) -> InlineKeyboardMarkup:
        """Кнопка отмены."""
        builder = InlineKeyboardBuilder()
        builder.button(text="❌ Отмена", callback_data="cancel")
        return builder.as_markup()

    def confirm_clear(self) -> InlineKeyboardMarkup:
        """Подтверждение очистки плейлиста."""
        builder = InlineKeyboardBuilder()
        builder.row(
            InlineKeyboardButton(text="✅ Да, удалить всё", callback_data="confirm_clear"),
            InlineKeyboardButton(text="❌ Отмена", callback_data="back_to_menu")
        )
        return builder.as_markup()

    # ───────────── выбор трека ─────────────

    def candidates(self, idx: int, tracks: list[dict], single: bool, selected: int = -1) -> InlineKeyboardMarkup:
        """Варианты трека для пункта idx. single — добавление одной песни."""
        builder = InlineKeyboardBuilder()
        for c, t in enumerate(tracks):
            minutes, sec = divmod(int(t["duration_ms"]) // 1000, 60)
            label = _short(f"{t['artists']} — {t['name']}", 52) + f" · {minutes}:{sec:02d}"
            if c == selected:
                label = "✅ " + label
            builder.row(InlineKeyboardButton(text=label, callback_data=f"pk:{idx}:{c}"))
        builder.row(InlineKeyboardButton(text="✏️ Искать иначе", callback_data=f"rq:{idx}"))
        if single:
            builder.row(InlineKeyboardButton(text="❌ Отмена", callback_data="cancel"))
        else:
            builder.row(
                InlineKeyboardButton(text="🚫 Убрать из списка", callback_data=f"rm:{idx}"),
                InlineKeyboardButton(text="⬅️ К списку", callback_data="bk"),
            )
        return builder.as_markup()

    def requery(self, single: bool) -> InlineKeyboardMarkup:
        builder = InlineKeyboardBuilder()
        if single:
            builder.button(text="❌ Отмена", callback_data="cancel")
        else:
            builder.button(text="⬅️ К списку", callback_data="bk")
        return builder.as_markup()

    def summary(self, marks: list[str], save_count: int) -> InlineKeyboardMarkup:
        """Сводка списка: сохранить + кнопка на каждый пункт для исправления."""
        builder = InlineKeyboardBuilder()
        builder.row(
            InlineKeyboardButton(text=f"✅ Сохранить ({save_count})", callback_data="sv")
        )
        buttons = [
            InlineKeyboardButton(text=f"{mark}{i + 1}", callback_data=f"fx:{i}")
            for i, mark in enumerate(marks)
        ]
        for i in range(0, len(buttons), 6):
            builder.row(*buttons[i:i + 6])
        builder.row(InlineKeyboardButton(text="❌ Отмена", callback_data="cancel"))
        return builder.as_markup()

    # ───────────── админка ─────────────

    def admin_menu(self, closed: bool = False, order_mode: str = "roundrobin") -> InlineKeyboardMarkup:
        """Меню администратора."""
        builder = InlineKeyboardBuilder()
        builder.row(
            InlineKeyboardButton(text="📋 Все плейлисты", callback_data="admin_view_all"),
            InlineKeyboardButton(text="📈 Статистика", callback_data="admin_stats")
        )
        builder.row(
            InlineKeyboardButton(text="📤 Экспорт CSV", callback_data="admin_export"),
            InlineKeyboardButton(text="⚙️ Изменить лимит", callback_data="admin_set_limit")
        )
        builder.row(
            InlineKeyboardButton(text="🎧 Собрать плейлист", callback_data="adm_build"),
            InlineKeyboardButton(text="📅 Дедлайн", callback_data="adm_deadline"),
        )
        builder.row(
            InlineKeyboardButton(
                text="🔓 Открыть приём" if closed else "🔒 Закрыть приём",
                callback_data="adm_toggle_close",
            ),
            InlineKeyboardButton(
                text="🔀 Порядок: вперемешку" if order_mode == "shuffle" else "🔁 Порядок: по кругу",
                callback_data="adm_order",
            ),
        )
        builder.row(
            InlineKeyboardButton(text="🔗 Автопривязка старых", callback_data="adm_autolink"),
            InlineKeyboardButton(text="📣 Попросить привязать", callback_data="adm_remind_relink"),
        )
        return builder.as_markup()

    def admin_back(self) -> InlineKeyboardMarkup:
        """Кнопка назад для админ-панели."""
        builder = InlineKeyboardBuilder()
        builder.button(text="⬅️ Назад в панель", callback_data="admin_back")
        return builder.as_markup()

    def admin_deadline(self, has_deadline: bool) -> InlineKeyboardMarkup:
        builder = InlineKeyboardBuilder()
        if has_deadline:
            builder.row(InlineKeyboardButton(text="🗑 Убрать дедлайн", callback_data="adm_dl_clear"))
        builder.row(InlineKeyboardButton(text="⬅️ Назад в панель", callback_data="admin_back"))
        return builder.as_markup()

    def admin_after_build(self) -> InlineKeyboardMarkup:
        builder = InlineKeyboardBuilder()
        builder.row(InlineKeyboardButton(text="📨 Разослать ссылку всем", callback_data="adm_broadcast"))
        builder.row(InlineKeyboardButton(text="⬅️ Назад в панель", callback_data="admin_back"))
        return builder.as_markup()
