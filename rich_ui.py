#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Music Playlist Bot — rich_ui.py
#
# Интерактивные списки на Rich Messages (Telegram Bot API 10.1+):
#   * список на проверку при массовом добавлении — каждая песня раскрывается:
#     обложка, альбом, другие варианты кнопками, «искать иначе», «убрать»;
#   * «Мой плейлист» — песни раскрываются с обложкой и кнопкой «Удалить».
# Сообщение редактируется на месте (editMessageText с rich_message).

from typing import Optional

from aiogram.types import (
    InputMediaPhoto,
    InputRichBlockButtons,
    InputRichBlockDetails,
    InputRichBlockDivider,
    InputRichBlockFooter,
    InputRichBlockParagraph,
    InputRichBlockPhoto,
    InputRichBlockSectionHeading,
    InputRichMessage,
    RichBlockCaption,
    RichMessageButton,
    RichTextBold,
    RichTextItalic,
    RichTextUrl,
    WebAppInfo,
)

from config import Config
from matching import is_too_long
from spotify import format_duration

# Лимиты Telegram: 500 блоков (с вложенными) и 50 медиа на сообщение
MAX_BLOCKS = 480
MAX_MEDIA = 48
# Больше песен в плейлисте — показываем обычным текстом
PLAYLIST_RICH_MAX = 60

ALBUM_TYPE = {"album": "Альбом", "single": "Сингл", "compilation": "Сборник"}
MARK = {"ok": "✅", "warn": "⚠️", "dup": "🔁", "none": "❌", "long": "⛔"}


def _short(text: str, limit: int) -> str:
    text = text or ""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _year(t: dict) -> str:
    return (t.get("release_date") or "")[:4]


def _btn(text: str, data: str, style: Optional[str] = None) -> RichMessageButton:
    return RichMessageButton(text=_short(text, 60), callback_data=data, style=style)


def _row(*buttons: RichMessageButton) -> InputRichBlockButtons:
    return InputRichBlockButtons(buttons=list(buttons))


def _meta(t: dict) -> list:
    """«💿 Альбом: A Night At The Opera (1975) · ⏱ 5:55 · 🅴»"""
    kind = ALBUM_TYPE.get(t.get("album_type") or "", "Альбом")
    parts: list = [f"💿 {kind}: ", _short(t.get("album") or "—", 60)]
    if _year(t):
        parts.append(f" ({_year(t)})")
    parts.append(f" · ⏱ {format_duration(int(t.get('duration_ms') or 0))}")
    if t.get("explicit"):
        parts.append(" · 🅴")
    return parts


def _cover(t: dict, media_left: list) -> list:
    """Блок с обложкой и подписью (если обложка есть и лимит медиа не исчерпан)."""
    caption = _meta(t)
    if t.get("url"):
        caption += [" · ", RichTextUrl(text="Открыть в Spotify", url=t["url"])]
    if t.get("image") and media_left[0] > 0:
        media_left[0] -= 1
        return [InputRichBlockPhoto(
            photo=InputMediaPhoto(media=t["image"]),
            caption=RichBlockCaption(text=caption),
        )]
    return [InputRichBlockParagraph(text=caption)]


def count_blocks(blocks: list) -> int:
    total = 0
    for b in blocks:
        total += 1
        inner = getattr(b, "blocks", None)
        if inner:
            total += count_blocks(inner)
    return total


# ───────────── список на проверку ─────────────

def review_message(items: list[dict], statuses: list[str], save_count: int,
                   remaining: Optional[int], note: str = "",
                   focus: Optional[int] = None, max_sec: int = 0) -> InputRichMessage:
    n_ok = statuses.count("ok")
    n_warn = statuses.count("warn")
    n_none = statuses.count("none")
    n_dup = statuses.count("dup")
    n_long = statuses.count("long")
    max_text = format_duration(max_sec * 1000)

    summary = [f"✅ найдено: {n_ok}"]
    if n_warn:
        summary.append(f"⚠️ проверить: {n_warn}")
    if n_none:
        summary.append(f"❌ не найдено: {n_none}")
    if n_dup:
        summary.append(f"🔁 уже есть у тебя: {n_dup}")
    if n_long:
        summary.append(f"⛔ длиннее {max_text}: {n_long}")

    blocks: list = [
        InputRichBlockSectionHeading(text="📋 Проверь список", size=2),
        InputRichBlockParagraph(text=" · ".join(summary)),
        InputRichBlockParagraph(text=RichTextItalic(
            text="Нажми на песню, чтобы раскрыть её: обложка, другие версии трека "
                 "и кнопки «Искать иначе» / «Убрать». Сомнительные уже раскрыты."
        )),
        InputRichBlockDivider(),
    ]

    media_left = [MAX_MEDIA]
    for i, (it, st) in enumerate(zip(items, statuses)):
        n = i + 1
        actions = _row(
            _btn("✏️ Искать иначе", f"rq:{i}"),
            _btn("🚫 Убрать из списка", f"rm:{i}", "danger"),
        )
        if st == "none":
            blocks.append(InputRichBlockDetails(
                summary=[f"❌ {n}. ", RichTextBold(text=f"«{_short(it['q'], 50)}»"), " — не найдено"],
                is_open=True,
                blocks=[
                    InputRichBlockParagraph(text="Попробуй написать иначе (Исполнитель - Название) "
                                                 "или пришли ссылку на трек."),
                    actions,
                ],
            ))
            continue

        t = it["cands"][it["sel"]]
        inner: list = _cover(t, media_left)
        if st == "warn":
            inner.append(InputRichBlockParagraph(text=[
                "⚠️ Не уверен, что это нужная версия. Твой запрос: ",
                RichTextItalic(text=f"«{_short(it['q'], 80)}»"),
            ]))
        elif st == "dup":
            inner.append(InputRichBlockParagraph(text="🔁 Этот трек уже есть в твоём плейлисте — не сохранится."))

        elif st == "long":
            inner.append(InputRichBlockParagraph(
                text=f"⛔ Песня длиннее {max_text} — не сохранится. Выбери версию короче или другую песню."))

        others = [(c, o) for c, o in enumerate(it["cands"]) if c != it["sel"]]
        if others:
            inner.append(InputRichBlockParagraph(text=RichTextBold(text="Другие версии — нажми, чтобы выбрать:")))
            for c, o in others:
                # Тип релиза и год важнее хвоста названия — обрезаем название, а не их
                extra = [x for x in (ALBUM_TYPE.get(o.get("album_type") or "", ""), _year(o)) if x]
                suffix = f" · {format_duration(int(o['duration_ms']))}"
                if extra:
                    suffix += f" ({', '.join(extra)})"
                if is_too_long(o["duration_ms"], max_sec):
                    suffix += " ⛔"
                label = _short(f"{o['artists']} — {o['name']}", 60 - len(suffix)) + suffix
                inner.append(_row(_btn(label, f"pk:{i}:{c}")))
        inner.append(actions)

        blocks.append(InputRichBlockDetails(
            summary=[
                f"{MARK[st]} {n}. ",
                RichTextBold(text=_short(f"{t['artists']} — {t['name']}", 70)),
                f" · {format_duration(int(t['duration_ms']))}" + (f" · {_year(t)}" if _year(t) else ""),
            ],
            is_open=(st in ("warn", "dup", "long") or i == focus),
            blocks=inner,
        ))

    blocks.append(InputRichBlockDivider())
    if remaining is not None and save_count < n_ok + n_warn:
        blocks.append(InputRichBlockParagraph(
            text=f"⚠️ Осталось мест: {max(remaining, 0)} — сохранятся первые {save_count}."
        ))
    if note:
        blocks.append(InputRichBlockParagraph(text=note))
    blocks.append(_row(
        _btn(f"✅ Сохранить {save_count} в плейлист" if save_count else "✅ Сохранять нечего",
             "sv", "success"),
    ))
    blocks.append(_row(_btn("❌ Отменить весь список", "cancel")))

    # Защита от лимита блоков: у уверенных совпадений убираем альтернативы
    if count_blocks(blocks) > MAX_BLOCKS:
        for b in blocks:
            if isinstance(b, InputRichBlockDetails) and not b.is_open:
                b.blocks = [x for x in b.blocks
                            if not (isinstance(x, InputRichBlockButtons)
                                    and x.buttons[0].callback_data.startswith("pk:"))
                            and not (isinstance(x, InputRichBlockParagraph)
                                     and isinstance(x.text, RichTextBold))]
    return InputRichMessage(blocks=blocks)


# ───────────── мой плейлист ─────────────

def playlist_message(songs: list[dict], limit: int, status: str, closed: bool,
                     focus_id: Optional[int] = None) -> InputRichMessage:
    count = len(songs)
    filled = int(20 * min(count, limit) / limit) if limit else 0
    bar = "💰" * filled + "░" * (20 - filled)
    total_ms = sum(int(s.get("duration_ms") or 0) for s in songs)

    blocks: list = [
        InputRichBlockSectionHeading(text="🎵 Твой плейлист", size=2),
        InputRichBlockParagraph(text=f"{count}/{limit} песен · ⏱ {format_duration(total_ms)}"),
        InputRichBlockParagraph(text=bar),
    ]
    if status:
        blocks.append(InputRichBlockParagraph(text=status))

    if not songs:
        blocks.append(InputRichBlockParagraph(text="Плейлист пуст. Добавь первую песню!"))
    else:
        hint = ("Нажми на песню, чтобы увидеть обложку и ссылку."
                if closed else "Нажми на песню, чтобы увидеть обложку, ссылку и кнопку «Удалить».")
        blocks.append(InputRichBlockParagraph(text=RichTextItalic(text=hint)))
        blocks.append(InputRichBlockDivider())

    media_left = [MAX_MEDIA]
    for n, s in enumerate(songs, 1):
        delete = _row(_btn("🗑 Удалить из плейлиста", f"del:{s['id']}", "danger"))
        if s.get("spotify_uri"):
            t = {
                "album": s.get("album"), "release_date": s.get("release_date"),
                "album_type": s.get("album_type"), "duration_ms": s.get("duration_ms"),
                "image": s.get("image"), "url": s.get("spotify_url"), "explicit": False,
            }
            inner = _cover(t, media_left) if (s.get("image") or s.get("album")) else [
                InputRichBlockParagraph(text=[
                    f"⏱ {format_duration(int(s.get('duration_ms') or 0))}",
                    " · ", RichTextUrl(text="Открыть в Spotify", url=s["spotify_url"]),
                ] if s.get("spotify_url") else f"⏱ {format_duration(int(s.get('duration_ms') or 0))}")
            ]
            summary = [f"{n}. ", RichTextBold(text=_short(s["title"], 70)),
                       f" · {format_duration(int(s.get('duration_ms') or 0))}"]
        else:
            inner = [InputRichBlockParagraph(text="📝 Добавлена текстом — в плейлист Spotify не попадёт.")]
            summary = [f"{n}. 📝 ", _short(s["title"], 70)]
        if not closed:
            inner.append(delete)
        blocks.append(InputRichBlockDetails(summary=summary, blocks=inner, is_open=(s["id"] == focus_id)))

    blocks.append(InputRichBlockDivider())
    if Config.WEBAPP_URL:
        blocks.append(_row(RichMessageButton(
            text="🎧 Открыть плейлист — порядок, поиск, списки", style="primary",
            web_app=WebAppInfo(url=Config.WEBAPP_URL + "/"),
        )))
    blocks.append(_row(
        _btn("➕ Добавить песни", "add_song", None if Config.WEBAPP_URL else "primary"),
        _btn("🏠 Меню", "back_to_menu"),
    ))
    if not closed and songs:
        blocks.append(InputRichBlockFooter(text="Удаление — сразу, без подтверждения."))
    return InputRichMessage(blocks=blocks)
