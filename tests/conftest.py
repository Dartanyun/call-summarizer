"""Общее для тестов: временные папки вместо настоящих записей и настроек, окно без экрана.

Запуск: `python -m pytest`, с покрытием — `python -m pytest --cov`.
"""

import atexit
import os
import shutil
import tempfile
from pathlib import Path

# до первого импорта callsum: пути к данным вычисляются при загрузке config.py
_home = Path(tempfile.mkdtemp(prefix="callsum-tests-"))
atexit.register(shutil.rmtree, _home, ignore_errors=True)
for _name in ("XDG_CONFIG_HOME", "APPDATA"):
    os.environ[_name] = str(_home / "config")
for _name in ("XDG_DATA_HOME", "LOCALAPPDATA"):
    os.environ[_name] = str(_home / "data")
os.environ["QT_QPA_PLATFORM"] = "offscreen"
for _name in [k for k in os.environ if k.endswith("_API_KEY")]:  # ключи разработчика тестам не нужны
    del os.environ[_name]

import pytest  # noqa: E402

from callsum import config, storage  # noqa: E402

SUMMARY = """\
# Планирование релиза

## Кратко
Обсудили релиз и сроки.

## Решения
- Выпускаем в пятницу.

## Задачи
- [ ] Ира — подготовить список изменений — 16.01.2026 [00:00:05]
- [x] Олег — обновить сервер — не указан
- [ ] Написать в поддержку

## Открытые вопросы
Кто дежурит в выходные?

## Хронология
- [00:00:00] Приветствие
- [00:01:10] **Сроки** релиза
"""

PARAGRAPHS = [
    {"start": 0.0, "end": 4.0, "text": "Привет, начнём с релиза.", "speaker": "me"},
    {"start": 4.5, "end": 9.0, "text": "Я подготовлю список изменений", "speaker": "S1"},
    {"start": 9.2, "end": 12.0, "text": "А сервер обновим завтра.", "speaker": "S2"},
    {"start": 70.0, "end": 75.0, "text": "Ну, значит, выпускаем в пятницу.", "speaker": "me"},
]


@pytest.fixture(autouse=True)
def clean_data():
    """Каждый тест начинает с пустой библиотеки и настроек по умолчанию."""
    for folder in (config.CONFIG_DIR, config.DATA_DIR):
        shutil.rmtree(folder, ignore_errors=True)
    yield


@pytest.fixture
def call() -> storage.Call:
    """Готовый созвон: три участника, транскрипт и саммари. Четверг, 15.01.2026, 10:00."""
    c = storage.new_call("record")
    c.save(created="2026-01-15T10:00:00", duration=80.0, status="done")
    c.write_paragraphs([dict(p) for p in PARAGRAPHS])
    c.write_summary(SUMMARY)
    c.rename_speaker("S1", "Ира")
    return c


@pytest.fixture(scope="session")
def app():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])
