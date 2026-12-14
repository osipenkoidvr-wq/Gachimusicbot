#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Music Playlist Bot — matching.py
#
# Разбор пользовательского ввода и оценка совпадения запроса с найденным треком.

import re
import unicodedata
from dataclasses import dataclass
from typing import Optional

from spotify import Track

# Ссылки вида open.spotify.com/track/ID, open.spotify.com/intl-ru/track/ID, spotify:track:ID
TRACK_LINK_RE = re.compile(
    r"(?:open\.spotify\.com/(?:intl-[a-zA-Z-]+/)?track/|spotify:track:)([A-Za-z0-9]{22})"
)
# Нумерация в начале строки: «1.», «2)», «3 -», «•», «-»
_BULLET_RE = re.compile(r"^\s*(?:\d{1,3}\s*[.)\-:]\s+|[•\-–—*]\s+)")
_WORD_RE = re.compile(r"[0-9a-zа-я]+")
# Слова, которые не несут смысла при сравнении
_STOP = {
    "the", "a", "feat", "ft", "featuring", "remaster", "remastered", "version",
    "radio", "edit", "original", "mix", "and", "и", "x", "vs",
}

# Порог, ниже которого совпадение помечается как сомнительное
CONFIDENT = 0.75


@dataclass
class ParsedLine:
    raw: str                    # строка как ввёл пользователь
    query: str                  # очищенный текст для поиска
    track_id: Optional[str]     # если это ссылка на трек


def parse_input(text: str) -> list[ParsedLine]:
    """Разбивает сообщение на песни: каждая строка — одна песня или ссылка."""
    result: list[ParsedLine] = []
    for line in (text or "").splitlines():
        raw = line.strip()
        if not raw:
            continue
        m = TRACK_LINK_RE.search(raw)
        if m:
            result.append(ParsedLine(raw=raw, query="", track_id=m.group(1)))
            continue
        q = _BULLET_RE.sub("", raw).strip()
        if not q:
            continue
        result.append(ParsedLine(raw=q[:200], query=to_search_query(q)[:200], track_id=None))
    return result


def to_search_query(text: str) -> str:
    """«Queen - Bohemian Rhapsody» → «Queen Bohemian Rhapsody» (Spotify так ищет точнее)."""
    q = re.sub(r"\s+[-–—|/]+\s+", " ", text)
    q = re.sub(r"[\"«»“”]", " ", q)
    return re.sub(r"\s+", " ", q).strip()


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.lower().replace("ё", "е"))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    # «(Remastered 2011)», «- 2011 Remaster» и т.п. не мешают сравнению
    return text


def _tokens(text: str) -> list[str]:
    return [t for t in _WORD_RE.findall(normalize(text)) if t not in _STOP]


def match_score(query: str, artists: str, name: str) -> float:
    """Доля слов запроса, найденных в «исполнитель + название» (0..1)."""
    q = _tokens(query)
    if not q:
        return 0.0
    cand = _tokens(f"{artists} {name}")
    if not cand:
        return 0.0
    hit = 0
    for t in q:
        if any(c == t or (len(t) >= 4 and (c.startswith(t) or t.startswith(c)) and len(c) >= 4)
               for c in cand):
            hit += 1
    return hit / len(q)


def pick_best(query: str, tracks: list) -> tuple[int, float]:
    """Индекс лучшего варианта и его оценка. При равенстве — порядок выдачи Spotify."""
    best_i, best_s = -1, -1.0
    for i, t in enumerate(tracks):
        s = match_score(query, t.artists, t.name)
        if s > best_s + 1e-9:
            best_i, best_s = i, s
    return best_i, max(best_s, 0.0)


# ───────────── пункты черновика (общие для бота и Mini App) ─────────────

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
