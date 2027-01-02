"""Экспорт: Markdown, Word, PDF, Telegram, Obsidian, задачи в календарь и трекеры."""

import zipfile
from xml.etree import ElementTree

import icalendar
import pytest

from callsum import export, tags, trackers


def test_safe_name():
    assert export.safe_name('Релиз: "2.4" / план?.') == "Релиз 2.4 план"
    assert export.safe_name("???") == "созвон"


def test_markdown(call):
    text = export.markdown(call)
    assert text.startswith("# Планирование релиза\n\n*15.01.2026, 10:00 · 1 мин · участники: Ира, Спикер 2*")
    assert text.count("# Планирование релиза") == 1 and "## Транскрипт" in text
    assert "## Транскрипт" not in export.markdown(call, with_transcript=False)


def test_docx_is_valid_xml_with_escaped_text(call, tmp_path):
    call.save(title="A < B & C", title_manual=True)
    export.save_docx(call, tmp_path / "call.docx")
    with zipfile.ZipFile(tmp_path / "call.docx") as z:
        assert z.testzip() is None
        roots = {n: ElementTree.fromstring(z.read(n)) for n in z.namelist()}
    text = "".join(roots["word/document.xml"].itertext())
    assert "A < B & C" in text and "☐ Ира" in text and "☑ Олег" in text and "**" not in text


def test_pdf(app, call, tmp_path):
    export.save_pdf(call, tmp_path / "call.pdf")
    assert (tmp_path / "call.pdf").read_bytes().startswith(b"%PDF")


def test_telegram_has_no_timecodes_or_markdown(call):
    text = export.telegram_text(call)
    assert text.startswith("**Планирование релиза**") and "**Задачи**" in text and "☑ Олег" in text
    assert "##" not in text and "[00:" not in text and "Хронология" not in text


def test_obsidian_note_is_updated_not_duplicated(call, tmp_path):
    call.save(calendar={"title": 'Релиз "2.4"'})
    first = export.save_obsidian(call, tmp_path / "notes")
    call.save(title="Новое название", title_manual=True)
    assert export.save_obsidian(call, tmp_path / "notes") == first
    assert len(list((tmp_path / "notes").iterdir())) == 1
    text = first.read_text(encoding="utf-8")
    assert '  - "[[Ира]]"' in text and r'calendar: "Релиз \"2.4\""' in text and "# Новое название" in text


def test_obsidian_note_has_call_tags(call):
    tags.save([tags.Tag("a", "Проект: Альфа", "spk1"), tags.Tag("b", "2027", "spk2")])
    call.save(tags=["b", "a"])
    assert "tags:\n  - созвон\n  - Проект-Альфа\n  - 2027-\n---" in export.obsidian_note(call)


def test_obsidian_auto_export_only_when_enabled(call, tmp_path):
    assert export.auto_obsidian(call, {"obsidian_dir": str(tmp_path)}) is None
    assert export.auto_obsidian(call, {"obsidian_dir": str(tmp_path), "obsidian_auto": True}).exists()


def test_reminders_are_valid_ical(call):
    text = trackers.reminders_ics(call, call.tasks())
    assert all(len(line.encode()) <= 75 for line in text.split("\r\n"))
    events = icalendar.Calendar.from_ical(text).walk("VEVENT")
    assert str(events[0]["SUMMARY"]) == "Подготовить список изменений (Ира)"
    assert [f"{e.decoded('DTSTART'):%d.%m %H:%M}" for e in events] == ["16.01 10:00"] * 3


def test_reminder_without_due_date_skips_weekend(call):
    call.save(created="2026-01-16T10:00:00")  # пятница
    event = icalendar.Calendar.from_ical(trackers.reminders_ics(call, call.tasks()[2:])).walk("VEVENT")[0]
    assert f"{event.decoded('DTSTART'):%d.%m}" == "19.01"


def test_todoist(call, monkeypatch):
    sent = []
    monkeypatch.setattr(trackers, "_request", lambda *a, **kw: sent.append(a))
    assert trackers.send_todoist({"todoist_token": " key "}, call, call.tasks()) == 3
    method, url, token, body = sent[0]
    assert (method, url, token) == ("POST", f"{trackers.TODOIST_API}/tasks", "key")
    assert body["due_date"] == "2026-01-16" and "Момент в записи: 00:00:05" in body["description"]
    assert "due_date" not in sent[1][3] and "due_string" not in sent[1][3]


def test_youtrack(call, monkeypatch):
    def fake(method, url, token, body=None, timeout=20):
        assert url.startswith("https://yt.example.com/api/")
        return [{"id": "0-1", "shortName": "APP", "name": "Программа"}] if method == "GET" else {"idReadable": "APP-7"}

    monkeypatch.setattr(trackers, "_request", fake)
    cfg = {"youtrack_url": "yt.example.com/", "youtrack_token": "t", "youtrack_project": "app"}
    assert trackers.youtrack_ready(cfg) and not trackers.youtrack_ready({})
    assert trackers.send_youtrack(cfg, call, call.tasks()[:1]) == ["APP-7"]
    with pytest.raises(trackers.TrackerError, match="нет проекта"):
        trackers.send_youtrack({**cfg, "youtrack_project": "нет"}, call, [])
