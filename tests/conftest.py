"""Общее для тестов: временные папки вместо настоящих записей и настроек, окно без экрана.

Запуск: `python -m pytest`, с покрытием — `python -m pytest --cov`.
"""

import atexit
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# до первого импорта callsum: пути к данным вычисляются при загрузке config.py. Домашняя папка — тоже
# временная: тесты ставят и удаляют ярлыки, автозапуск и копии программы
_home = Path(tempfile.mkdtemp(prefix="callsum-tests-"))
atexit.register(shutil.rmtree, _home, ignore_errors=True)
for _name in ("HOME", "USERPROFILE"):
    os.environ[_name] = str(_home)
for _name in ("XDG_CONFIG_HOME", "APPDATA"):
    os.environ[_name] = str(_home / "config")
for _name in ("XDG_DATA_HOME", "LOCALAPPDATA"):
    os.environ[_name] = str(_home / "data")
os.environ["QT_QPA_PLATFORM"] = "offscreen"
# ключи и прокси разработчика тестам не нужны: «облако» в них — сервер на этом же компьютере
for _name in [k for k in os.environ if k.endswith("_API_KEY") or k.lower().endswith("_proxy")]:
    del os.environ[_name]

import pytest  # noqa: E402

from callsum import osdeps, pipeline, storage  # noqa: E402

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
def clean_data(monkeypatch):
    """Каждый тест начинает с пустой библиотеки и настроек по умолчанию."""
    for folder in ("config", "data", ".local"):
        shutil.rmtree(_home / folder, ignore_errors=True)
    # модель не выгружаем по таймеру: он сработал бы посреди другого теста
    monkeypatch.setattr(pipeline.Pipeline, "IDLE_UNLOAD_SECONDS", 0)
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


@pytest.fixture
def wait(app):
    """Ждёт условия, пропуская сигналы из фоновых потоков в окно."""
    def until(condition, timeout: float = 20.0):
        deadline = time.monotonic() + timeout
        while not condition():
            assert time.monotonic() < deadline, "не дождались"
            app.processEvents()
            time.sleep(0.01)
        app.processEvents()
    return until


@pytest.fixture
def window(app, call, monkeypatch):
    """Главное окно с одним готовым созвоном."""
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QIcon

    from callsum import theme, ui

    # уведомления и поиск звонков обращаются к системе — здесь проверяем только окно
    monkeypatch.setattr(ui.Notifier, "available", staticmethod(lambda: False))
    monkeypatch.setattr(ui.QDesktopServices, "openUrl", lambda url: True)  # не открываем браузер и папки
    theme.apply(app, "light")
    w = ui.MainWindow(QIcon())
    w.show()
    app.processEvents()
    yield w
    w.watcher.stop()
    w._quitting = True
    w.close()
    w.deleteLater()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)  # иначе окна копятся, и каждая смена темы всё дольше


# ---------------- облачные сервисы ----------------

class Server:
    """Сервер на этом компьютере вместо облака: replies — ответы по порядку (последний повторяется)."""

    def __init__(self):
        self.replies: list = []
        self.requests: list = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                server.requests.append((self.path, dict(self.headers), body))
                reply = server.replies.pop(0) if len(server.replies) > 1 else server.replies[0]
                status, headers, data = reply
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_CONNECT = _answer

            def log_message(self, *_args):
                pass

        self._http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._http.server_port}"
        threading.Thread(target=self._http.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def reply(self, data, status: int = 200, **headers):
        """data: bytes — как есть, список — строки потока SSE, остальное — JSON."""
        kind = "application/json"
        if isinstance(data, list):
            kind = "text/event-stream"
            data = "".join(f"data: {x if isinstance(x, str) else json.dumps(x)}\n\n" for x in data).encode()
        elif not isinstance(data, bytes):
            data = json.dumps(data).encode()
        headers = {"Content-Type": kind} | {k.replace("_", "-"): v for k, v in headers.items()}
        self.replies.append((status, headers, data))

    def sent(self, n: int = -1) -> dict:
        return json.loads(self.requests[n][2])

    def close(self):
        self._http.shutdown()
        self._http.server_close()


@pytest.fixture
def server():
    s = Server()
    yield s
    s.close()


# ---------------- звуковая система ----------------

_FFMPEG = """\
import os, sys
args = sys.argv[1:]
if "pulse" in args:  # вместо звуковой карты — тон; устройство «missing» не существует
    start, end = args.index("pulse") - 1, args.index("-i") + 2
    if args[end - 1] == "missing":
        sys.exit("missing: No such device")
    args[start:end] = ["-re", "-f", "lavfi", "-i", "sine=frequency=440"]
os.execv({real!r}, [{real!r}, *args])
"""
_PACTL = """\
import json, sys, time
args = sys.argv[1:]
if args == ["get-default-source"]: print("mic0")
elif args == ["get-default-sink"]: print("out0")
elif args == ["subscribe"]: time.sleep(600)
elif args[-1] == "sources":
    print(json.dumps([{"index": 1, "name": "mic0", "description": "Микрофон", "monitor_source": ""},
                      {"index": 2, "name": "out0.monitor", "monitor_source": "out0"}]))
elif args[-1] == "sinks": print(json.dumps([{"index": 5, "name": "out0"}]))
else: print("[]")
"""


@pytest.fixture
def program(tmp_path, monkeypatch):
    """Подменяет системные программы: program("имя", "код на Python") кладёт их в начало PATH."""
    if sys.platform == "win32":
        pytest.skip("подмена программ рассчитана на Linux")
    folder = tmp_path / "bin"
    folder.mkdir()
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")

    def add(name: str, code: str):
        path = folder / name
        path.write_text(f"#!{sys.executable}\n{code}", encoding="utf-8")
        path.chmod(0o755)
    return add


@pytest.fixture
def sound(program, monkeypatch):
    """Звуковая система без звуковой карты: настоящий ffmpeg, но вместо микрофона пишет он тон."""
    program("ffmpeg", _FFMPEG.format(real=osdeps.ffmpeg()))
    program("pactl", _PACTL)
    program("pw-dump", "print('[]')")
    monkeypatch.setattr(osdeps, "_ffmpeg", None)
    return program
