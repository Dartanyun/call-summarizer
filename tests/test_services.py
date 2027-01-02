"""Настройки, облачные сервисы, прокси, голоса, календарь, итоги недели, обновления и MCP — без сети."""

import hashlib
import io
import json
import os
import stat
import sys
from datetime import date, datetime

import pytest

from callsum import calendar_ics, cloud, config, digest, llm, mcp_server, osdeps, updates, voices

# ---------------- настройки ----------------


def test_config_round_trip_is_private():
    assert config.load()["theme"] == "system"
    config.save({**config.load(), "theme": "dark"})
    assert config.load()["theme"] == "dark"
    if sys.platform != "win32":
        assert stat.S_IMODE(config.CONFIG_FILE.stat().st_mode) == 0o600
    config.CONFIG_FILE.write_text("{", encoding="utf-8")
    assert config.load()["theme"] == "system"


@pytest.mark.parametrize("old, backend, keys, models", [
    ({"stt_backend": "groq", "stt_api_key": "gsk_1"}, "groq", {"groq": "gsk_1"}, {}),
    ({"stt_backend": "local", "stt_api_key": "gsk_1"}, "local", {"groq": "gsk_1"}, {}),
    ({"stt_backend": "openai", "stt_api_key": "sk-1", "stt_model": "whisper-1"}, "openai", {"openai": "sk-1"}, {}),
    ({"stt_backend": "openai", "stt_api_key": "k", "stt_url": "https://my.host/v1"}, "custom",
     {"stt_custom": "k"}, {"custom": "whisper-1"}),
])
def test_old_cloud_settings_are_migrated(old, backend, keys, models):
    config.save(old)
    cfg = config.load()
    assert (cfg["stt_backend"], cfg["cloud_keys"], cfg["stt_models"]) == (backend, keys, models)
    assert "stt_api_key" not in cfg
    assert config.DEFAULTS["cloud_keys"] == {} == config.DEFAULTS["stt_models"]


def test_vocabulary():
    cfg = {"vocabulary": "API, Кубер\napi; "}
    assert config.vocabulary_terms(cfg) == ["API", "Кубер"]
    assert not config.add_vocabulary_term(cfg, "кубер")
    assert config.add_vocabulary_term(cfg, "Qt") and config.vocabulary_terms(cfg)[-1] == "Qt"


# ---------------- облако и прокси ----------------

def test_cloud_reports_what_is_missing(monkeypatch):
    assert cloud.missing({}, "openai") == "API-ключ"
    monkeypatch.setenv("OPENAI_API_KEY", "из окружения")
    assert cloud.missing({}, "openai") == "модель"
    assert cloud.missing({"cloud_models": {"openai": "m"}}, "openai") == ""
    assert cloud.missing({"cloud_keys": {"yandex": "k"}}, "yandex") == "идентификатор каталога"
    assert cloud.missing({"llm_url": "localhost"}, "custom").startswith("адрес API")
    assert cloud.base_url({"llm_url": "http://host/v1/chat/completions/"}, "custom") == "http://host/v1"


@pytest.mark.parametrize("body, text", [
    ('{"error": {"message": "нет квоты"}}', "нет квоты"),
    ('[{"error": "плохо"}]', "плохо"),
    ("<html>\n  502 </html>", "<html> 502 </html>"),
])
def test_cloud_error_detail(body, text):
    assert cloud.error_detail(body) == text
    assert text in str(cloud.http_error("Сервис", 500, body))


@pytest.mark.parametrize("chunks, answer", [
    (["<th", "ink>думаю", "</think>\n", "Ответ"], "Ответ"),
    (["Сразу ", "ответ"], "Сразу ответ"),
    (["<"], "<"),
    (["<think>не закончил"], ""),
])
def test_think_filter(chunks, answer):
    f = cloud.ThinkFilter()
    assert "".join(map(f.feed, chunks)) + f.flush() == answer


def test_proxy():
    assert osdeps.normalize_proxy(" 127.0.0.1:10809 ") == "http://127.0.0.1:10809"
    for bad in ("ftp://host:1", "http://host", "host:порт"):
        with pytest.raises(ValueError):
            osdeps.normalize_proxy(bad)
    assert osdeps.proxy_label("http://user:secret@host:1") == "http://user:***@host:1"


def test_socks_proxy_replaces_http_one(monkeypatch):
    monkeypatch.setattr(osdeps, "_proxy_env_before", {k: None for k in osdeps._PROXY_VARS})
    for name in osdeps._PROXY_VARS:  # после теста monkeypatch вернёт всё как было
        monkeypatch.setenv(name, "http://old:1")
    osdeps.apply_proxy("socks5://127.0.0.1:1080")
    assert os.environ["ALL_PROXY"] == "socks5://127.0.0.1:1080" and "HTTPS_PROXY" not in os.environ
    assert "localhost" in os.environ["NO_PROXY"]


# ---------------- голоса ----------------

def test_voice_is_recognised_only_when_sure():
    voices.remember("Ира", [1, 0, 0])
    voices.remember("Олег", [0, 1, 0])
    found = voices.match_all({"S1": [0.9, 0.1, 0], "S2": [0.7, 0.7, 0], "S3": [0, 0, 1]})
    assert {sid: name for sid, (name, _sim) in found.items()} == {"S1": "Ира"}  # S2 похож на обоих
    assert voices.match_all({"S1": [1, 0, 0]}, exclude={"Ира"}) == {}
    voices.forget("Ира")
    assert set(voices.load()) == {"Олег"}


def test_one_name_goes_to_the_closest_voice():
    voices.remember("Ира", [1, 0])
    assert set(voices.match({"S1": [0.9, 0.3], "S2": [1, 0.01]})) == {"S2"}


def test_voice_variants_are_limited():
    for i in range(voices.MAX_VARIANTS + 2):
        voices.remember("Ира", [float(i == j) for j in range(voices.MAX_VARIANTS + 2)])
    profile = voices.load()["Ира"]
    assert len(voices.variants(profile)) == voices.MAX_VARIANTS and profile["calls"] == voices.MAX_VARIANTS + 2


# ---------------- календарь ----------------

ICS = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:1
SUMMARY:Планёрка
DTSTART:20260105T100000Z
DTEND:20260105T103000Z
RRULE:FREQ=WEEKLY
ORGANIZER;CN=Олег:mailto:oleg@example.com
ATTENDEE;CN=Ира:mailto:ira@example.com
ATTENDEE:mailto:petr@example.com
ATTENDEE;CUTYPE=ROOM;CN=Переговорка:mailto:room@example.com
END:VEVENT
BEGIN:VEVENT
UID:2
SUMMARY:Отменённая
STATUS:CANCELLED
DTSTART:20260112T100000Z
DTEND:20260112T110000Z
END:VEVENT
BEGIN:VEVENT
UID:3
SUMMARY:Отпуск
DTSTART;VALUE=DATE:20260112
DTEND;VALUE=DATE:20260113
END:VEVENT
END:VCALENDAR
"""


def test_calendar_finds_repeating_meeting(tmp_path):
    (tmp_path / "work.ics").write_text(ICS.replace("\n", "\r\n"), encoding="utf-8")
    cfg = {"calendar_urls": f"# рабочий\n{tmp_path / 'work.ics'}\n"}
    ev = calendar_ics.find_meeting(cfg, datetime.fromisoformat("2026-01-12T10:02:00+00:00"), 1500)
    assert (ev.title, ev.attendees, ev.organizer) == ("Планёрка", ["Ира", "petr"], "Олег")
    note = calendar_ics.note(calendar_ics.describe(ev))
    assert "встреча «Планёрка»" in note and "Приглашены: Ира, petr. Организатор: Олег." in note
    assert calendar_ics.find_meeting(cfg, datetime.fromisoformat("2026-01-13T10:00:00+00:00"), 600) is None
    assert calendar_ics.find_meeting({}, datetime.now(), 600) is None


def test_webcal_links_become_https():
    assert calendar_ics.urls({"calendar_urls": "webcal://host/a.ics"}) == ["https://host/a.ics"]


# ---------------- итоги недели ----------------

MONDAY = date(2026, 1, 12)


def test_digest_period():
    assert digest.week_start(date(2026, 1, 15)) == MONDAY
    assert digest.period(MONDAY) == "12–18 января"
    assert digest.period(date(2026, 1, 26)) == "26 января – 1 февраля"


@pytest.mark.parametrize("schedule, now, due", [
    ("fri17", datetime(2026, 1, 16, 16, 59), None),
    ("fri17", datetime(2026, 1, 16, 17, 0), MONDAY),
    ("mon10", datetime(2026, 1, 19, 9, 0), None),
    ("mon10", datetime(2026, 1, 19, 10, 0), MONDAY),
    ("off", datetime(2026, 1, 19, 10, 0), None),
])
def test_digest_schedule(call, schedule, now, due):
    assert digest.due({"digest_schedule": schedule}, [call], now) == due


def test_digest_is_built_once(call, monkeypatch):
    asked = []
    monkeypatch.setattr(llm, "stream", lambda cfg, system, messages, *a, **kw: (asked.append(messages), ("# Итоги", False))[1])
    assert digest.build({}, [call], MONDAY, lambda t: None) == "# Итоги"
    material = asked[0][0]["content"][0].text
    assert f'<call id="{call.id}"' in material and "Хронология" not in material
    assert digest.load(MONDAY) == ("# Итоги\n", [call.id])
    assert digest.due({}, [call], datetime(2026, 1, 17)) is None
    with pytest.raises(llm.LLMError):
        digest.build({}, [], MONDAY, lambda t: None)


# ---------------- обновления ----------------

def test_versions():
    assert updates.is_newer("v1.10.0", "1.9.9") and not updates.is_newer("1.9.9", "1.9.9")
    assert not updates.is_newer("непонятно", "0.0.1")


def test_latest_release(monkeypatch):
    data = {"tag_name": "v9.0.0", "body": "Новое", "assets": [
        {"name": "a.deb", "url": "https://api/1", "size": 3, "digest": "sha256:abc"}, {"name": "b", "url": "u"}]}
    monkeypatch.setattr(updates, "_request", lambda *a, **kw: io.BytesIO(json.dumps(data).encode()))
    release = updates.latest({})
    assert (release.version, release.assets["a.deb"].sha256, release.assets["b"].sha256) == ("9.0.0", "abc", "")


def test_download_checks_size_and_hash(monkeypatch):
    monkeypatch.setattr(updates, "_request", lambda *a, **kw: io.BytesIO(b"data"))

    good = hashlib.sha256(b"data").hexdigest()

    def get(size=4, sha256=good, **kw):
        return updates.download({}, updates.Asset("app.deb", "u", size, sha256), lambda f: None, **kw)

    assert get().read_bytes() == b"data"
    with pytest.raises(updates.UpdateError, match="не полностью"):
        get(size=5)
    with pytest.raises(updates.UpdateError, match="Контрольная сумма"):
        get(sha256="0" * 64)
    with pytest.raises(updates.UpdateError, match="Отменено"):
        get(cancelled=lambda: True)


# ---------------- MCP ----------------

def tool(name, **arguments):
    reply = mcp_server.handle_message({"id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
    text = reply["result"]["content"][0]["text"]
    return text if reply["result"]["isError"] else json.loads(text)


def test_mcp_tools(call):
    assert tool("list_calls", participant="ира")["calls"][0]["id"] == call.id
    assert tool("list_calls", query="бюджет")["count"] == 0
    call.save(tags=["work", "удалённый"])
    assert tool("list_calls", tag="работа")["calls"][0]["tags"] == ["Работа"]
    assert tool("list_calls", tag="личное")["count"] == 0
    found = tool("search_calls", query="сервер")["matches"][0]["snippets"]
    assert {"summary", "transcript"} == {s["where"] for s in found}
    summary = tool("get_call_summary", call_id=call.id)
    assert summary["open_questions"] == "Кто дежурит в выходные?" and len(summary["tasks"]) == 3
    assert tool("get_call_transcript", call_id=call.id, start_sec=60)["segments"] == 1
    assert "не найден" in tool("get_call_summary", call_id="нет")


def test_mcp_open_tasks(call):
    assert tool("list_open_tasks")["count"] == 0  # созвон старше двух недель
    call.save(created=datetime.now().isoformat(timespec="seconds"))
    assert [t["who"] for t in tool("list_open_tasks")["tasks"]] == ["Ира", "не указан"]
    assert tool("list_open_tasks", assignee="ира")["count"] == 1


def test_mcp_protocol(monkeypatch, capsys):
    lines = ['{"id": 1, "method": "tools/list"}', "", "{", '{"method": "notifications/initialized"}',
             '{"id": 2, "method": "нет"}', '{"id": 3, "method": "initialize"}']
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(lines)))
    assert mcp_server.serve() == 0
    listed, broken, unknown, init = map(json.loads, capsys.readouterr().out.splitlines())
    assert {t["name"] for t in listed["result"]["tools"]} == set(mcp_server._HANDLERS)
    assert (broken["error"]["code"], unknown["error"]["code"]) == (-32700, -32601)
    assert init["result"]["serverInfo"]["name"] == "call-summarizer"
