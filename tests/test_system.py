"""Связь с системой: звонки, уведомления, горячие клавиши, автозапуск, обновления, запуск программы.

Системные программы подменены (program в conftest), домашняя папка временная.
"""

import io
import json
import os
import shutil
import sys
import tarfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from callsum import (
    __main__ as entry, __version__, calendar_ics, callwatch, config, installs, kde_hotkey, make_icon, notify, osdeps,
    trackers, updates,
)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="проверяется то, что есть только в Linux")


# ---------------- звонки ----------------

def node(nid, media_class, state="running", **props):
    props = {k.replace("_", "."): v for k, v in props.items()} | {"media.class": media_class}
    return {"id": nid, "type": "PipeWire:Interface:Node", "info": {"state": state, "props": props}}


def link(out, into):
    return {"id": 100 + out, "type": "PipeWire:Interface:Link", "info": {"output-node-id": out, "input-node-id": into}}


PIPEWIRE = [
    {"id": 1, "type": "PipeWire:Interface:Client", "info": {"props": {"application.process.binary": "discord"}}},
    node(2, "Stream/Output/Audio", client_id=1, application_name="WEBRTC VoiceEngine", media_name="playStream"),
    node(3, "Stream/Input/Audio", application_name="Zoom"),
    node(4, "Stream/Input/Audio", application_name=callwatch.RECORDER_NAME),
    node(5, "Audio/Sink", node_name="headset"), node(6, "Audio/Source", node_name="mic0"),
    link(2, 5), link(6, 3),
]


def test_calls_are_found_in_pipewire(program):
    program("pw-dump", f"print({json.dumps(json.dumps(PIPEWIRE))})")
    assert callwatch.call_streams(["zoom"]) == [
        {"app": "Discord", "kind": "playback", "device": "headset"}, {"app": "Zoom", "kind": "capture", "device": "mic0"}]
    assert callwatch.call_output_monitor([]) == "headset.monitor"
    text = callwatch.describe(callwatch.list_streams())
    assert text == "[звук] WEBRTC VoiceEngine (discord) «playStream» → headset; [запись] Zoom (?) → mic0"


def test_calls_are_found_in_pulseaudio(program):
    program("pw-dump", "print('не json')")
    program("pactl", """
import json, sys
print(json.dumps({"sinks": [{"index": 1, "name": "out0"}], "sources": [{"index": 2, "name": "mic0"}],
  "source-outputs": [{"source": 2, "properties": {"application.name": "Firefox"}}],
  "sink-inputs": [{"sink": 1, "properties": {"application.name": "Telegram", "media.role": "music"}}]}[sys.argv[-1]]))""")
    assert callwatch.call_streams(["firefox"]) == [{"app": "Firefox", "kind": "capture", "device": "mic0"}]
    assert callwatch.call_output_monitor(["telegram"]) == "out0.monitor"  # поток не голосовой, но приложение то же
    assert callwatch.call_output_monitor(["zoom"]) is None
    program("pactl", "raise SystemExit('нет сервера')")
    assert callwatch.list_streams() == [] and callwatch.describe([]) == "потоков нет"


def test_watcher_reports_start_and_end(app, program, monkeypatch, wait):
    program("pactl", "import time; print('on sink-input #1', flush=True); time.sleep(600)")
    streams = []
    monkeypatch.setattr(callwatch, "list_streams", lambda: list(streams))
    watcher = callwatch.CallWatcher(["zoom"])
    watcher._end_timer.setInterval(0)
    watcher._refresh_timer.setInterval(0)
    events = []
    watcher.call_started.connect(lambda name: events.append(("начало", name)))
    watcher.call_ended.connect(lambda name: events.append(("конец", name)))
    zoom = {"kind": "capture", "name": "Zoom", "binary": "zoom", "node": "", "app_id": "", "media": "", "role": "",
            "device": ""}
    try:
        watcher._refresh()
        streams.append(zoom)
        watcher.start()
        wait(lambda: events)
        streams.clear()
        watcher._refresh()
        wait(lambda: len(events) == 2)
    finally:
        watcher.stop()
    watcher._respawn()  # после остановки не оживает
    assert events == [("начало", "Zoom"), ("конец", "Zoom")] and watcher._proc is None
    assert "звонок: Zoom" in callwatch.LOG_FILE.read_text(encoding="utf-8")


def test_call_log_does_not_grow_forever():
    callwatch.LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    callwatch.LOG_FILE.write_text("x" * 300_001, encoding="utf-8")
    callwatch.log("последнее")
    text = callwatch.LOG_FILE.read_text(encoding="utf-8")
    assert len(text) < 151_000 and text.endswith("последнее\n")
    assert callwatch.parse_apps("Zoom, \nSlack,") == ["zoom", "slack"]


# ---------------- уведомления ----------------

def test_notification_buttons(app, program, tmp_path, wait):
    log = tmp_path / "log"
    program("gdbus", f"""
import sys, time
open({str(log)!r}, "a").write(repr(sys.argv[1:]) + "\\n")
if sys.argv[1] == "monitor":
    print("x: ActivationToken (uint32 7, 'tok')\\nx: ActionInvoked (uint32 7, 'record')", flush=True)
    time.sleep(600)
print("(uint32 7,)")""")
    n = notify.Notifier()
    pressed = []
    n.action.connect(lambda tag, key: pressed.append((tag, key)))
    try:
        assert n.available() and n.show("offer", "Звонок в 'Zoom'", "Записать?", [("record", "Да")]) == 7
        wait(lambda: pressed)
        assert pressed == [("offer", "record")] and n.activation_token == "tok"
        n.close("offer")
        n.handle_line("ActionInvoked (uint32 7, 'record')")  # уведомление уже закрыто
        n.show("call:1", "a", "b")
        n.handle_line("NotificationClosed (uint32 7, uint32 1)")
        assert n._ids == {} and len(pressed) == 1
    finally:
        n.stop()
    sent = log.read_text(encoding="utf-8")
    assert r"Звонок в \\'Zoom\\'" in sent and "CloseNotification" in sent and "@as []" in sent


def test_no_notification_server(app, program):
    program("gdbus", "raise SystemExit('нет сервера')")
    n = notify.Notifier()
    assert n.show("t", "a", "b") is None
    n.stop()


# ---------------- горячие клавиши KDE ----------------

@pytest.fixture
def kde(program, tmp_path, monkeypatch):
    """KDE с ответами из словаря; возвращает, какие сочетания программа назначила."""
    log = tmp_path / "dbus.log"
    log.touch()
    state = {"parts": "", "info": "", "free": "true"}
    monkeypatch.setattr(kde_hotkey.time, "sleep", lambda s: None)

    def start(**changes):
        state.update(changes)
        program("qdbus6", f"""
import sys
s = {state!r}
print(s["free" if "/kglobalaccel" in sys.argv else "info" if "--literal" in sys.argv else "parts"])""")
        program("dbus-send", f"import sys; open({str(log)!r}, 'a').write(sys.argv[-2] + sys.argv[-1] + chr(10))")
        return lambda: log.read_text(encoding="utf-8").splitlines()
    return start


PARTS = "/component/call_summarizer_toggle_desktop /component/call_summarizer_bookmark_desktop"
FREE = "[Argument: ai {0}], [Argument: ai {0}]"


def test_kde_hotkeys_are_assigned_once(kde, wait):
    assigned = kde(parts=PARTS, info=FREE)
    kde_hotkey.ensure_once()
    wait(kde_hotkey.DONE.exists)
    toggle, bookmark = assigned()
    assert str(0x1200005A) in toggle and "call-summarizer-toggle.desktop" in toggle and str(0x12000042) in bookmark
    kde_hotkey.ensure_once()
    assert len(assigned()) == 2


@pytest.mark.parametrize("state, done", [
    ({"parts": PARTS, "info": "[Argument: ai {301989978}], [Argument: ai {0}]"}, True),  # своё сочетание
    ({"parts": PARTS, "info": FREE, "free": "false"}, True),  # занято другой программой
    ({"parts": "/component/kwin"}, False),                     # KDE ещё не видит ярлыки
])
def test_kde_hotkeys_are_not_taken_from_others(kde, state, done):
    assigned = kde(**state)
    assert kde_hotkey.ensure() is done and assigned() == []


def test_hotkeys_without_kde(program, monkeypatch):
    program("qdbus6", "raise SystemExit(1)")
    program("dbus-send", "")
    assert kde_hotkey.ensure()
    monkeypatch.setenv("PATH", "")
    assert kde_hotkey.ensure()


# ---------------- автозапуск и две копии ----------------

def test_autostart(program, monkeypatch):
    def command():
        config.set_autostart(True)
        lines = config.AUTOSTART_FILE.read_text(encoding="utf-8").splitlines()
        return next(line for line in lines if line.startswith("Exec="))

    program(config.APP_ID, "")
    assert command() == f"Exec={shutil.which(config.APP_ID)} --hidden"
    monkeypatch.setenv("PATH", "")  # программа не установлена, запущена из исходников
    assert command() == f"Exec={sys.executable} -m callsum --hidden"
    config.set_autostart(False)
    config.set_autostart(False)
    assert not config.AUTOSTART_FILE.exists()


@pytest.fixture
def deb(tmp_path, monkeypatch, program):
    """Пакет .deb «установлен» во временную папку."""
    folder = tmp_path / "opt"
    folder.mkdir()
    (folder / config.APP_ID).touch()
    monkeypatch.setattr(installs, "DEB_DIR", folder)
    program("dpkg-query", "print('9.0.0')")
    for tool in ("kbuildsycoca6", "update-desktop-database"):
        program(tool, "")
    return folder


def home_copy():
    for folder in installs.USER_APP_DIRS:
        folder.mkdir(parents=True)
    for f in (installs.USER_BIN, *installs.USER_DESKTOP, config.AUTOSTART_FILE):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f"Exec={installs.USER_BIN} --hidden\n", encoding="utf-8")


def test_package_offers_to_remove_home_copy(deb, monkeypatch):
    monkeypatch.setattr(osdeps, "FROZEN", True)
    monkeypatch.setattr(sys, "executable", str(deb / config.APP_ID))
    assert installs.current_kind() == "deb" and installs.find() is None
    home_copy()
    records = config.DATA_DIR / "calls"
    records.mkdir()
    conflict = installs.find()
    assert conflict.action == "Удалить старую копию" and not conflict.restart
    installs.resolve(conflict)
    assert installs.find() is None and records.exists() and not any(d.exists() for d in installs.USER_APP_DIRS)
    assert config.AUTOSTART_FILE.read_text(encoding="utf-8") == f"Exec={config.APP_ID} --hidden\n"


def test_home_copy_moves_to_package(deb, monkeypatch, program):
    monkeypatch.setattr(sys, "executable", str(config.DATA_DIR / "venv/bin/python"))
    home_copy()
    assert installs.current_kind() == "user"
    conflict = installs.find()
    assert conflict.action == "Перейти на версию 9.0.0" and conflict.restart
    started = []
    with monkeypatch.context() as m:
        m.setattr(installs, "osdeps", type("O", (), {"IS_WIN": False, "popen": staticmethod(lambda *a, **kw: None)}))
        m.setattr(installs.subprocess, "Popen", lambda cmd, **kw: started.append(cmd))
        installs.resolve(conflict)
    assert started[0][2].startswith("sleep 2; rm -rf ") and str(installs.USER_APP_DIRS[0]) in started[0][2]
    program("dpkg-query", "raise SystemExit(1)")
    assert installs._deb_version() == "?"
    (deb / config.APP_ID).unlink()
    assert installs.find() is None


def test_running_from_source():
    assert installs.current_kind() == "source" and installs.find() is None
    assert set(installs.KIND_LABELS) >= {"deb", "user", "source"}


# ---------------- запуск других программ ----------------

def test_process_is_stopped_on_cancel():
    started = time.monotonic()
    with pytest.raises(InterruptedError):
        osdeps.run_cancellable([sys.executable, "-c", "import time; time.sleep(600)"],
                               lambda: time.monotonic() - started > 0.3)
    assert time.monotonic() - started < 30
    done = osdeps.run_cancellable([sys.executable, "-c", "print(input())"], lambda: False, input="да\n", text=True,
                                  capture_output=True)
    assert (done.returncode, done.stdout) == (0, "да\n")


def test_stubborn_process_is_killed(monkeypatch):
    def broken():
        raise KeyError("ошибка в проверке")
    asked = iter([lambda: False, broken])
    with pytest.raises(KeyError):
        osdeps.run_cancellable([sys.executable, "-c", "import time; time.sleep(600)"], lambda: next(asked)())


def test_bundle_libraries_do_not_leak(monkeypatch):
    monkeypatch.setattr(osdeps, "FROZEN", True)
    monkeypatch.setattr(sys, "_MEIPASS", "/bundle", raising=False)
    assert osdeps.app_command() == [sys.executable]
    for before, orig, after in (("/bundle", "/usr/x", "/usr/x"), ("/bundle:/a", None, "/a"), ("/bundle", None, None)):
        monkeypatch.setenv("LD_LIBRARY_PATH", before)
        if orig:
            monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", orig)
        osdeps.clean_child_env()
        assert os.environ.get("LD_LIBRARY_PATH") == after


def test_bundle_finds_system_certificates(monkeypatch, tmp_path):
    import ssl

    bundle = tmp_path / "ca.crt"
    bundle.touch()
    monkeypatch.setattr(osdeps, "FROZEN", True)
    monkeypatch.setattr(osdeps, "_CA_BUNDLES", ("/нет", str(bundle)))
    monkeypatch.setenv("SSL_CERT_FILE", "своё")
    osdeps.fix_ssl_certs()
    assert os.environ["SSL_CERT_FILE"] == "своё"
    monkeypatch.delenv("SSL_CERT_FILE")
    found = ssl.get_default_verify_paths()
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: found._replace(cafile=str(bundle)))
    osdeps.fix_ssl_certs()
    assert "SSL_CERT_FILE" not in os.environ
    monkeypatch.setattr(ssl, "get_default_verify_paths", lambda: found._replace(cafile=None, capath=None))
    osdeps.fix_ssl_certs()
    assert os.environ.pop("SSL_CERT_FILE") == str(bundle)


def test_proxy_check(server):
    server.reply({}, 401)
    assert osdeps.check_proxy("", server.url) == "127.0.0.1 отвечает напрямую (код 401)"
    assert "через прокси http://me:***@127" in osdeps.check_proxy(server.url.replace("//", "//me:pw@"), "http://api.test/")
    server.replies.clear()
    server.reply({}, 407)
    with pytest.raises(RuntimeError, match="логин и пароль"):
        osdeps.check_proxy(server.url, "https://api.test/")
    with pytest.raises(RuntimeError):
        osdeps.check_proxy("http://127.0.0.1:1", "http://api.test/")


# ---------------- обновления ----------------

def test_github_errors(server):
    for token, status, text in (("", 404, "укажите токен"), ("t", 404, "не даёт доступа"), ("t", 401, "не подошёл"),
                                ("", 403, "ограничил запросы"), ("", 500, "ошибкой 500")):
        server.replies.clear()
        server.reply({}, status)
        with pytest.raises(updates.UpdateError, match=text):
            updates.latest({"github_token": token}, server.url)
    server.replies.clear()
    server.reply(b"<html>")
    with pytest.raises(updates.UpdateError, match="непонятно"):
        updates.latest({}, server.url)
    with pytest.raises(updates.UpdateError, match="Нет соединения"):
        updates.latest({}, "http://127.0.0.1:1")


def test_token_is_not_sent_to_another_host(server):
    server.reply(b"", 302, Location=server.url.replace("127.0.0.1", "localhost") + "/file")
    server.reply(b"data")
    asset = updates.Asset("a", f"{server.url}/asset", 4)
    assert updates.download({"github_token": "secret"}, asset, lambda f: None).read_bytes() == b"data"
    first, second = (headers for _path, headers, _body in server.requests)
    assert first["Authorization"] == "Bearer secret" and "Authorization" not in second


def test_install_archive(tmp_path):
    def archive(script: str | None):
        path = tmp_path / "a.tar.gz"
        with tarfile.open(path, "w:gz") as tar:
            data = (script or "").encode()
            info = tarfile.TarInfo("app/install.sh" if script is not None else "app/readme")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        return path

    done = tmp_path / "done"
    statuses = []
    assert updates.install("user", archive(f"touch {done}"), statuses.append) == str(installs.USER_BIN)
    assert done.exists() and statuses == ["Распаковка…", "Установка…"]
    with pytest.raises(updates.UpdateError, match="нет места"):
        updates.install("user", archive("echo нет места >&2; exit 1"), print)
    with pytest.raises(updates.UpdateError, match=r"нет install\.sh"):
        updates.install("user", archive(None), print)
    with pytest.raises(updates.UpdateError, match="git pull"):
        updates.install("source", tmp_path, print)


def test_install_package(program):
    program("pkexec", "import sys; sys.exit(sys.argv[-1] != 'a.deb' and 126)")
    assert updates.install("deb", Path("a.deb"), print) == "/usr/bin/call-summarizer"
    with pytest.raises(updates.UpdateError, match="пароль не введён"):
        updates.install("deb", Path("b.deb"), print)
    program("pkexec", "raise SystemExit('сломан dpkg')")
    with pytest.raises(updates.UpdateError, match="сломан dpkg"):
        updates.install("deb", Path("a.deb"), print)


def test_update_file_for_each_install(program, monkeypatch):
    program("pkexec", "")
    assert updates.asset_name("deb", "2.0") == "call-summarizer_2.0_amd64.deb"
    assert updates.asset_name("user", "2.0").endswith("-linux-x86_64.tar.gz")
    assert updates.asset_name("setup", "2.0").endswith("-setup.exe") and updates.asset_name("source", "2.0") is None
    program("gh", "print('token')")
    assert updates.gh_token() == "token"
    monkeypatch.setenv("PATH", "")
    assert updates.asset_name("deb", "2.0") is None and "pkexec" in updates.why_manual("deb") and updates.gh_token() == ""


def test_restart_waits_for_this_process(monkeypatch):
    started = []
    monkeypatch.setattr(updates.subprocess, "Popen", lambda cmd, **kw: started.append(cmd[2]))
    updates.restart("/usr/bin/my app")
    assert f"kill -0 {os.getpid()}" in started[0] and started[0].endswith("exec '/usr/bin/my app'")


# ---------------- календарь и трекеры ----------------

def test_calendar_is_cached_and_survives_outage(server):
    soon = (datetime.now() + timedelta(days=1)).strftime("%Y%m%dT%H%M%S")
    server.reply(("BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:1\r\nSUMMARY:Демо\r\nDTSTART:" + soon +
                  "\r\nDURATION:PT30M\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n").encode())
    server.reply(b"<html>")
    cfg = {"calendar_urls": f"{server.url}/a.ics"}
    assert calendar_ics.check(cfg).startswith("Встреч на ближайшую неделю: 1. Ближайшая — «Демо»")
    assert calendar_ics.fetch(f"{server.url}/a.ics") and len(server.requests) == 1
    assert b"VCALENDAR" in calendar_ics.fetch(f"{server.url}/a.ics", max_age=0)  # сайт сломан — берём сохранённое
    missing = {"calendar_urls": f"{server.url}/b.ics\n/нет.ics"}
    assert "Не загрузились: " in calendar_ics.check(missing) and calendar_ics.check({}) == "Добавьте ссылку на календарь."


def test_tasks_are_sent_to_trackers(server, call, monkeypatch):
    cfg = {"youtrack_url": server.url, "youtrack_token": "t", "youtrack_project": "CALL", "todoist_token": "t"}
    server.reply(b'[{"id": "0-1", "shortName": "CALL"}]')
    server.reply({"idReadable": "CALL-1"})
    server.reply({"idReadable": "CALL-2"})
    assert trackers.send_youtrack(cfg, call, call.tasks()[:2]) == ["CALL-1", "CALL-2"]
    assert server.sent(1)["project"] == {"id": "0-1"} and "список изменений" in server.sent(1)["summary"]
    monkeypatch.setattr(trackers, "TODOIST_API", server.url)
    assert trackers.send_todoist(cfg, call, call.tasks()[:2]) == 2
    server.replies.clear()
    server.reply({}, 401)
    with pytest.raises(trackers.TrackerError):
        trackers.send_todoist(cfg, call, call.tasks()[:1])


# ---------------- запуск программы ----------------

def test_icon(app, tmp_path):
    make_icon.render(tmp_path / "icons/64.png", 64)
    assert (tmp_path / "icons/64.png").read_bytes().startswith(b"\x89PNG")
    with pytest.raises(SystemExit):
        make_icon.render(tmp_path / "icon.нет", 64)


def run_main(monkeypatch, *args):
    monkeypatch.setattr(sys, "argv", ["call-summarizer", *args])
    return entry.main()


def test_version_and_help(monkeypatch, capfd):
    assert run_main(monkeypatch, "--version") == 0 and run_main(monkeypatch, "--help") == 0
    out = capfd.readouterr().out
    assert out.startswith(f"call-summarizer {__version__}\n") and "--toggle" in out


def test_no_console(monkeypatch, app):
    assert not entry._quiet_stdio()
    with monkeypatch.context() as m:
        m.setattr(sys, "stdout", None)
        m.setattr(sys, "stderr", None)
        assert entry._quiet_stdio()
        entry._log_to_file()
        print("ошибка")
    assert (config.DATA_DIR / "app.log").read_text(encoding="utf-8") == "ошибка\n"


@pytest.fixture
def qt_app(app, monkeypatch):
    """main() создаёт QApplication сам, а в тестах она уже есть. Цикл событий подменяет каждый тест."""
    monkeypatch.setattr(entry, "QApplication", lambda argv: app)
    monkeypatch.setattr(notify.Notifier, "available", staticmethod(lambda: False))
    monkeypatch.setattr(kde_hotkey, "ensure_once", lambda: None)
    config.save({**config.load(), "theme": "light", "update_check": False})
    yield app
    app._instance_lock = None


def test_second_start_passes_command_to_the_first(qt_app, monkeypatch, wait):
    from callsum import ui

    commands, second = [], []
    monkeypatch.setattr(ui.MainWindow, "handle_command", lambda self, c: commands.append(c))

    def event_loop():
        window = next(w for w in qt_app.topLevelWidgets() if isinstance(w, ui.MainWindow) and w.isVisible())
        t = threading.Thread(target=lambda: second.append(entry._single_instance("bookmark")))
        t.start()
        wait(lambda: commands[1:] and second)
        t.join()
        window._quitting = True
        window.close()
        return 0

    monkeypatch.setattr(qt_app, "exec", event_loop, raising=False)
    assert run_main(monkeypatch, "--toggle") == 0
    assert commands == ["toggle", "bookmark"] and second == [None]


def test_bookmark_without_running_program_does_nothing(qt_app, monkeypatch):
    monkeypatch.setattr(qt_app, "exec", lambda: pytest.fail("окно не нужно"), raising=False)
    assert run_main(monkeypatch, "--bookmark") == 0
