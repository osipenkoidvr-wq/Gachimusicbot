#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Music Playlist Bot — keyboards.py

from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
from aiogram.utils.keyboard import InlineKeyboardBuilder

from config import Config


def webapp_button() -> InlineKeyboardButton | None:
    if not Config.WEBAPP_URL:
        return None
    return InlineKeyboardButton(text="🎧 Открыть плейлист", web_app=WebAppInfo(url=Config.WEBAPP_URL + "/"))


def _short(text: str, limit: int = 58) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


class Keyboards:

    def main_menu(self) -> InlineKeyboardMarkup:
        """Главное меню пользователя."""
        builder = InlineKeyboardBuilder()
        if webapp_button():
            builder.row(webapp_button())
        builder.row(
            InlineKeyboardButton(text="➕ Добавить песни", callback_data="add_song"),
            InlineKeyboardButton(text="📋 Мой плейлист", callback_data="view_playlist")
        )
        builder.row(
            InlineKeyboardButton(text="🗑 Удалить песню", callback_data="delete_song"),
            InlineKeyboardButton(text="🗑🗑 Очистить всё", callback_data="clear_playlist")
        )
        return builder.as_markup()

    def playlist_actions(self) -> InlineKeyboardMarkup:
        """Меню действий при просмотре плейлиста."""
        builder = InlineKeyboardBuilder()
        if webapp_button():
            builder.row(webapp_button())
        builder.row(
            InlineKeyboardButton(text="➕ Добавить", callback_data="add_song"),
            InlineKeyboardButton(text="🗑 Удалить", callback_data="delete_song")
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

    def track_card(self, idx: int, total: int, current: int, single: bool,
                   selected: int = -1) -> InlineKeyboardMarkup:
        """Карточка варианта: номера для переключения, выбор, исправление."""
        builder = InlineKeyboardBuilder()
        if total > 1:
            nums = []
            for c in range(total):
                label = f"· {c + 1} ·" if c == current else str(c + 1)
                if c == selected:
                    label += "✅"
                nums.append(InlineKeyboardButton(text=label, callback_data=f"nv:{idx}:{c}"))
            builder.row(*nums)
        builder.row(InlineKeyboardButton(
            text="✅ Выбрать этот трек" if total == 1 else f"✅ Выбрать вариант {current + 1}",
            callback_data=f"pk:{idx}:{current}",
        ))
        builder.row(InlineKeyboardButton(text="✏️ Искать иначе", callback_data=f"rq:{idx}"))
        if single:
            builder.row(InlineKeyboardButton(text="❌ Отмена", callback_data="cancel"))
        else:
            builder.row(
                InlineKeyboardButton(text="🚫 Убрать из списка", callback_data=f"rm:{idx}"),
                InlineKeyboardButton(text="⬅️ К списку", callback_data="bk"),
            )
        return builder.as_markup()

    def not_found(self, idx: int, single: bool) -> InlineKeyboardMarkup:
        builder = InlineKeyboardBuilder()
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

    def summary(self, entries: list[str], save_count: int) -> InlineKeyboardMarkup:
        """
        Сводка списка: по кнопке на каждую песню (открывает её карточку для замены)
        и «Сохранить» внизу.
        """
        builder = InlineKeyboardBuilder()
        for i, label in enumerate(entries):
            builder.row(InlineKeyboardButton(text=label, callback_data=f"fx:{i}"))
        builder.row(
            InlineKeyboardButton(
                text=f"✅ Сохранить {save_count} в плейлист" if save_count else "✅ Сохранять нечего",
                callback_data="sv",
            )
        )
        builder.row(InlineKeyboardButton(text="❌ Отменить весь список", callback_data="cancel"))
        return builder.as_markup()

    # ───────────── админка ─────────────

    def admin_menu(self, closed: bool = False, order_mode: str = "roundrobin",
                   max_duration: str = "без лимита") -> InlineKeyboardMarkup:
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
        builder.row(InlineKeyboardButton(
            text=f"⏱ Макс. длина песни: {max_duration}", callback_data="adm_maxdur"
        ))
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
        return builder.as_markup()

    def admin_back(self) -> InlineKeyboardMarkup:
        """Кнопка назад для админ-панели."""
        builder = InlineKeyboardBuilder()
        builder.button(text="⬅️ Назад в панель", callback_data="admin_back")
        return builder.as_markup()

    def admin_max_duration(self, has_limit: bool) -> InlineKeyboardMarkup:
        builder = InlineKeyboardBuilder()
        if has_limit:
            builder.row(InlineKeyboardButton(text="♾ Убрать ограничение", callback_data="adm_maxdur_clear"))
        builder.row(InlineKeyboardButton(text="⬅️ Назад в панель", callback_data="admin_back"))
        return builder.as_markup()

    def admin_deadline(self, has_deadline: bool) -> InlineKeyboardMarkup:
        builder = InlineKeyboardBuilder()
        if has_deadline:
            builder.row(InlineKeyboardButton(text="🗑 Убрать дедлайн", callback_data="adm_dl_clear"))
        builder.row(InlineKeyboardButton(text="⬅️ Назад в панель", callback_data="admin_back"))
        return builder.as_markup()

