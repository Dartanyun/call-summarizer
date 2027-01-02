"""Теги созвонов: «Работа», «Личное» и свои — с названием и цветом.

Список тегов лежит в ~/.local/share/call-summarizer/tags.json, а в meta.json созвона — только их
идентификаторы: тег можно переименовать и перекрасить, не трогая сами созвоны.
"""

import json
import re
import uuid
from typing import NamedTuple

from .config import DATA_DIR

TAGS_FILE = DATA_DIR / "tags.json"

# цвета из палитры темы: в светлой и тёмной теме у них свои оттенки. Кроме них можно выбрать любой #rrggbb
COLORS = [
    ("accent", "Синий"), ("spk3", "Голубой"), ("spk6", "Бирюзовый"), ("spk1", "Зелёный"), ("spk0", "Жёлтый"),
    ("spk5", "Оранжевый"), ("spk7", "Красный"), ("spk2", "Розовый"), ("spk4", "Фиолетовый"), ("muted", "Серый"),
]
_HEX = re.compile(r"#[0-9a-fA-F]{6}")


class Tag(NamedTuple):
    id: str
    name: str
    color: str  # ключ из COLORS или #rrggbb


DEFAULTS = [Tag("work", "Работа", "accent"), Tag("personal", "Личное", "spk1")]


def new_id() -> str:
    return uuid.uuid4().hex[:8]


def _valid_color(color) -> str:
    color = str(color or "")
    return color if color in dict(COLORS) or _HEX.fullmatch(color) else "muted"


def load() -> list[Tag]:
    try:
        items = json.loads(TAGS_FILE.read_text(encoding="utf-8"))["tags"]
        return [Tag(str(t["id"]), str(t["name"]), _valid_color(t.get("color"))) for t in items]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return list(DEFAULTS)


def save(tags: list[Tag]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = TAGS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"version": 1, "tags": [t._asdict() for t in tags]}, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    tmp.replace(TAGS_FILE)


def of(call, library: list[Tag]) -> list[Tag]:
    """Теги созвона в том порядке, в каком они стоят в списке тегов."""
    ids = set(call.tag_ids())
    return [t for t in library if t.id in ids]


def next_color(tags: list[Tag]) -> str:
    """Цвет для нового тега — первый ещё не занятый."""
    used = {t.color for t in tags}
    return next((c for c, _name in COLORS if c not in used), COLORS[len(tags) % len(COLORS)][0])
