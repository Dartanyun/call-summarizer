"""Действия в окне: запись, обработка, исправления, экспорт, вопросы, настройки, обновления."""

import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt, QTimer, QUrl
from PySide6.QtGui import QColor, QMouseEvent
from PySide6.QtWidgets import (
    QApplication, QColorDialog, QComboBox, QDialog, QFileDialog, QInputDialog, QLabel, QMessageBox, QPushButton,
)

from callsum import (
    audio, callwatch, cloud, config, digest, help_view, installs, live, llm, osdeps, player, speakers, storage, tags,
    trackers, ui,
    update_view, updates, voices,
)
from callsum.ask_view import link_citations
from callsum.settings_dialog import SettingsDialog
from callsum.speaker_dialog import SpeakerDialog
from callsum.tags_dialog import TagsDialog
from callsum.tasks_dialog import TasksDialog

YES, NO = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No


def press(widget, text):
    next(b for b in widget.findChildren(QPushButton) if b.text() == text).click()


def menu_action(menu, text):
    return next(a for a in menu.actions() if a.text().startswith(text))


def in_menu(open_menu, use):
    """Открывает всплывающее меню и, пока оно на экране, вызывает use(меню)."""
    def act():
        menu = QApplication.activePopupWidget()
        if menu is None:
            QTimer.singleShot(10, act)
            return
        menu.close()
        result.append(use(menu))
    result = []
    QTimer.singleShot(0, act)
    open_menu()
    return result[0]


@pytest.fixture
def opened(window, call, app):
    """Окно с открытым созвоном; обработка не запускается, а записывается в stages."""
    window.stages = []
    window.pipeline.enqueue = lambda c, stages, src=None: window.stages.append(stages)
    window.calls[call.id] = call  # окно и тест работают с одним и тем же созвоном
    window.open_call_at(call.id)
    app.processEvents()
    return window


@pytest.fixture
def answer(monkeypatch):
    """Ответы на вопросы окна: answer(text="Ира"), answer(box="Не сейчас"), answer(yes=True), answer(file=путь)."""
    shown = []

    def box_exec(button):
        def run(box):
            shown.append(box.text())
            next(b for b in box.buttons() if b.text() == button).click()
        return run

    def warn(_parent, _title, text, *_a):
        shown.append(text)

    for name in ("warning", "critical", "information"):
        monkeypatch.setattr(QMessageBox, name, warn)

    def set_answers(text=None, ok=True, yes=None, box=None, file=None):
        if text is not None:
            monkeypatch.setattr(QInputDialog, "getText", lambda *a, **kw: (text, ok))
            monkeypatch.setattr(QInputDialog, "getItem", lambda *a, **kw: (text, ok))
        if yes is not None:
            monkeypatch.setattr(QMessageBox, "question", lambda *a: shown.append(a[2]) or (YES if yes else NO))
        if box is not None:
            monkeypatch.setattr(QMessageBox, "exec", box_exec(box))
        if file is not None:
            for name in ("getSaveFileName", "getOpenFileName"):
                monkeypatch.setattr(QFileDialog, name, lambda *a: (str(file), ""))
            monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a: str(file))
        return shown
    return set_answers


# ---------------- запись ----------------

@pytest.fixture
def recording(window, sound, monkeypatch):
    """Идёт запись (вместо звуковой карты — тон); обработка только записывается в stages."""
    window.stages = []
    window.pipeline.enqueue = lambda c, stages, src=None: window.stages.append(stages)
    window.toggle_recording()
    assert window.recorder
    return window


def test_record_pause_mark_and_stop(recording, wait, answer):
    w, call = recording, recording.recording_call
    assert call.status == "recording" and w.stack.currentWidget() is w.page_rec
    w.start_recording()  # вторая запись не начинается
    assert w.recording_call is call
    wait(lambda: all(t.peak_seen > audio.SILENT for t in w.recorder.tracks.values()))
    w.add_bookmark()
    assert w.marks_label.text().endswith(": 1")
    w.toggle_pause()
    assert w.rec_head.text() == "Запись на паузе" and w.tray_pause.text() == "Продолжить запись"
    w.toggle_pause()
    w.delete_current()
    assert "сейчас записывается" in w.toast.text() and call.path.exists()
    answer(yes=False)
    w.quit_app()
    assert w.recorder  # передумали выходить
    w.handle_command("toggle")
    assert w.recorder is None and call.status == "recorded" and set(call.tracks()) == {"mic", "system"}
    assert w.stages == [["transcribe", "speakers"]] and len(call.bookmarks()) == 1
    w.stop_recording()
    w.toggle_pause()
    assert w.btn_record.text() == "Начать запись"


def test_recording_error_is_shown(window, sound, wait, answer):
    shown = answer()
    window.cfg |= {"mic_source": "missing", "record_system": False}
    window.start_recording()
    call = window.recording_call
    wait(lambda: window.recorder is None)
    assert call.status == "error" and "No such device" in call.meta["error"] and "Запись прервалась" in shown[0]
    window.cfg |= {"record_mic": False}
    window.start_recording()
    assert window.recorder is None and "выключены оба" in shown[1] and len(storage.list_calls()) == 2


def test_silence_is_noticed(recording, monkeypatch, wait):
    wait(lambda: all(t.peak_seen > 0 for t in recording.recorder.tracks.values()))
    monkeypatch.setattr(audio, "SILENT", 2.0)
    recording.stop_recording()
    assert "«микрофон, собеседники» почти не было звука" in recording.toast.text()


def test_recording_follows_the_call(recording, monkeypatch):
    w = recording
    monkeypatch.setattr(callwatch, "call_output_monitor", lambda apps: "headset.monitor")
    monkeypatch.setattr(audio, "default_mic", lambda: "mic1")
    w._follow_devices()
    assert (w.recorder.device("system"), w.recorder.device("mic")) == ("headset.monitor", "mic1")
    monkeypatch.setattr(callwatch, "call_output_monitor", lambda apps: None)
    for expected in ("headset.monitor", "headset.monitor", "out0.monitor"):  # звонок мог просто замолчать
        w._follow_devices()
        assert w.recorder.device("system") == expected

    def broken():
        raise audio.AudioError("звуковой сервер перезапускается")
    monkeypatch.setattr(audio, "default_mic", broken)
    w._follow_devices()
    w.stop_recording()
    w._follow_devices()


def test_call_offers_recording(window, sound, monkeypatch):
    popups = []
    monkeypatch.setattr(window, "_popup", lambda tag, title, *a, **kw: popups.append(title))
    window.cfg["auto_record"] = "ask"
    window.on_call_started("Zoom")
    assert popups == ["Начался звонок в Zoom"] and window.tray_offer.isVisible()
    window.on_notification_action("offer", "ignore")
    assert not window.tray_offer.isVisible()
    window.on_call_started("Zoom")
    window.on_tray_message_clicked()
    assert window.recording_call.title.startswith("Звонок в Zoom") and not window.tray_offer.isVisible()
    window.on_call_started("Slack")  # уже пишем
    path = window.recording_call.path
    window.on_call_ended("Zoom")
    assert window.recorder is None and not path.exists()  # короткая автозапись не нужна
    window.cfg |= {"auto_record": "auto", "auto_record_min_seconds": 0, "auto_process": False}
    window.on_call_started("Zoom")
    window.on_call_ended("Zoom")
    assert len(storage.list_calls()) == 2


def test_watcher_follows_settings(window, monkeypatch):
    calls = []
    monkeypatch.setattr(window.watcher, "start", lambda: calls.append("start"))
    window.cfg |= {"auto_record": "ask", "call_apps": "Zoom", "autostart": True}
    window.apply_silent_settings()
    assert calls == ["start"] and window.watcher.apps == ["zoom"] and config.AUTOSTART_FILE.exists()


def test_catch_up(recording, monkeypatch, wait):
    w = recording
    w.run_catch_up()
    assert "ключ Anthropic" in w.toast.text()
    w.cfg["api_key"] = "k"
    monkeypatch.setattr(live, "catch_up", lambda rec, cfg, lt, on_status, on_text, stopped: (
        on_status("Слушаю"), on_text("- ре"), "- релиз в пятницу")[2])
    w.run_catch_up()
    wait(lambda: w._catchup_job is None)
    assert "релиз в пятницу" in w.catchup_view.toPlainText() and w.catchup_card.isVisible()

    def broken(*_a):
        raise llm.LLMError("нет сети")
    monkeypatch.setattr(live, "catch_up", broken)
    w.run_catch_up()
    wait(lambda: w._catchup_job is None)
    assert "нет сети" in w.catchup_view.toPlainText()
    w._catchup_job = ui._CatchUpJob(lambda *a: "")
    w.run_catch_up()  # вторая кнопка — остановить
    assert w._catchup_job is None and not w.catchup_card.isVisible()
    w.stop_recording()


def test_live_transcription_is_kept_for_processing(window, sound, monkeypatch):
    words = [{"s": 0, "e": 20, "w": " раз"}]

    class Live:
        def __init__(self, *_a):
            pass

        def start(self):
            pass

        def snapshot(self):
            return words, 20.0

        stop = snapshot

    monkeypatch.setattr(live, "LiveTranscriber", Live)
    window.cfg |= {"live_transcribe": True, "auto_process": False}
    window.start_recording()
    path = window.recording_call.path
    window.on_rec_tick()
    assert "Распознано в фоне" in window.live_label.text()
    window.stop_recording()
    assert live.load_live_cache(path) == (words, 20.0)


# ---------------- обработка ----------------

def test_menus_start_processing(opened, call, answer):
    w = opened
    (call.path / "audio.ogg").write_bytes(b"x")
    w.cfg["api_key"] = "k"
    w._fill_more_menu()
    menu_action(w.more_menu, "Распознать заново").trigger()
    menu_action(w.more_menu, "Определить говорящих заново").trigger()
    answer(text="3")
    menu_action(w.more_menu, "Указать число участников").trigger()
    assert call.meta["num_speakers"] == 3
    templates = menu_action(w.more_menu, "Сделать саммари заново").menu()
    menu_action(templates, "Планёрка").trigger()
    assert call.meta["template_choice"] == "standup"
    menu_action(w.more_menu, "Не удалять аудио").setChecked(True)
    assert call.meta["keep_audio"]
    assert w.stages == [["transcribe", "speakers", "summarize"], ["speakers", "summarize"], ["speakers", "summarize"],
                        ["summarize"]]
    answer(text="", ok=False)
    w.recount_speakers()
    assert len(w.stages) == 4


@pytest.mark.parametrize("meta, tracks, transcript, expected", [
    ({"failed_stage": "speakers"}, True, True, ["speakers", "summarize"]),
    ({"failed_stage": "summarize"}, True, True, ["summarize"]),
    ({"failed_stage": "transcribe"}, True, False, ["transcribe", "speakers", "summarize"]),
    ({"failed_stage": "import", "original_file": __file__}, False, False, ["import", "transcribe", "speakers", "summarize"]),
])
def test_retry_continues_from_the_failed_stage(opened, call, meta, tracks, transcript, expected):
    opened.cfg["api_key"] = "k"
    if tracks:
        (call.path / "audio.ogg").write_bytes(b"x")
    if not transcript:
        (call.path / "transcript.txt").unlink()
    call.save(status="error", error="сбой", **meta)
    opened.show_current()
    assert opened.banner.title.text() == "Не получилось обработать запись"
    opened.banner.button.click()
    assert opened.stages == [expected]


def test_primary_button(opened, call, monkeypatch):
    w = opened
    settings = []
    monkeypatch.setattr(w, "open_settings", settings.append)
    call.write_summary("")
    w.show_current()
    assert w.btn_primary.text() == "Сделать саммари" and "Чтобы получить саммари" in w.banner.title.text()
    w.btn_primary.click()
    assert settings == ["Саммари"] and w.stages == []
    (call.path / "transcript.txt").unlink()
    (call.path / "audio.ogg").write_bytes(b"x")
    w.show_current()
    assert w.btn_primary.text() == "Распознать"
    w.btn_primary.click()
    assert w.stages == [["transcribe", "speakers"]]  # без ключа саммари не делаем


def test_progress_and_live_summary(opened, call, wait):
    w = opened
    w.pipeline._pending.add(call.id)
    w.pipeline.current = call.id
    call.save(status="transcribing")
    w.on_status(call.id, "Распознавание речи…", 0.5)
    assert "50%" in w.banner.sub.text() and "50%" in w.tray.toolTip()
    w.on_summary_chunk(call.id, "# Релиз\n\nтекст по мере написания")
    wait(lambda: "по мере написания" in w.summary_view.toPlainText())
    w.correct_word("релиза")
    w.redo_speakers(2)
    w.rename_speaker_dialog(["S1"])
    assert "Подождите" in w.toast.text() and w.stages == []
    w.banner.button.click()  # «Отменить»
    assert w.pipeline.is_cancelling(call.id) and "Отмена" in w.banner.title.text() and "Отмена" in w.tray.toolTip()
    w.pipeline._pending.clear()
    w.pipeline._cancel.clear()
    w.cancel_current()  # баннер устарел: просто обновится
    w.on_failed(call.id, "summarize", "нет сети")
    assert "нет сети" in w.toast.text()
    w.on_stage_done(call.id, "speakers")
    assert "Распознавание завершено" in w.toast.text()
    w.on_stage_done(call.id, "summarize")
    assert "Саммари готово" in w.toast.text() and call.id not in w.live_summary


def test_import_file(opened, answer, tmp_path):
    answer(file=tmp_path / "Встреча.mp3")
    opened.import_file()
    assert opened.stages == [["import", "transcribe", "speakers"]] and opened.current_call().title == "Встреча"
    answer(file="")
    opened.import_file()
    assert len(opened.stages) == 1


def test_interrupted_calls_are_recovered(window, call):
    def broken(summary, text, audio_file):
        c = storage.new_call("record")
        c.save(status="transcribing")
        if summary:
            c.write_summary("# Итог")
        if text:
            c.write_paragraphs([{"start": 0, "end": 1, "text": "да", "speaker": None}])
        if audio_file:
            (c.path / "audio.ogg").write_bytes(b"x")
        return c
    calls = [broken(*x) for x in ((1, 1, 1), (0, 1, 1), (0, 0, 1), (0, 0, 0))]
    window.recover_after_crash()
    assert [storage.Call(c.path).status for c in calls] == ["done", "transcribed", "recorded", "error"]


def test_old_audio_is_removed(window, call):
    (call.path / "audio.ogg").write_bytes(b"x")
    window.cfg["audio_retention_days"] = 30
    call.save(created=(datetime.now() - timedelta(days=60)).isoformat())
    window.calls[call.id].save(created=call.meta["created"])
    window.run_cleanup()
    assert window.calls[call.id].tracks() == {} and "старше 30 дн." in window.toast.text()


# ---------------- исправления и участники ----------------

def test_rename_correct_and_delete(opened, call, answer):
    answer(text="Планёрка", yes=False)
    opened.rename_current()
    assert opened.title_label.text() == "Планёрка"
    answer(text="релизика")
    opened.correct_word("релиза")
    assert "начнём с релизика" in opened.transcript_view.toPlainText() and "релизика" in config.load()["vocabulary"]
    opened.delete_current()
    assert call.path.exists()
    answer(yes=True)
    opened.delete_current()
    assert not call.path.exists() and opened.current_call() is None
    assert opened.stack.currentWidget() is opened.page_welcome
    for action in (opened.rename_current, opened.delete_current, opened.copy_current, opened.export_current,
                   opened.save_obsidian, opened.on_primary, opened.retry_current, opened.copy_telegram,
                   opened._fill_more_menu, opened._fill_export_menu, opened.recount_speakers, opened.cancel_current):
        action()  # без созвона ничего не происходит
    assert opened.stages == []


def test_context_menus(opened):
    def labels(menu):
        return [a.text() for a in menu.actions()]
    view = opened.transcript_view
    opened.on_tab(1)
    view.setTextCursor(view.document().find("релиза"))
    assert in_menu(lambda: opened.transcript_menu(QPoint(5, 5)), labels)[0] == "Исправить «релиза»…"
    row = next(i for i in range(opened.list.count()) if opened.list.item(i).data(ui.ROLE_ID))
    place = opened.list.visualItemRect(opened.list.item(row)).center()
    assert "Переименовать…" in in_menu(lambda: opened.list_menu(place), labels)
    opened.list_menu(QPoint(5, 5000))  # мимо созвонов меню нет


def test_speaker_is_named_and_remembered(opened, call, monkeypatch):
    call.write_voice_embeddings({"S2": [0, 1, 0]})
    call.save(speaker_suggestions={"S2": "Олег"})

    def choose(dlg):
        press(dlg, "Олег")  # подсказка «судя по разговору»
        return QDialog.DialogCode.Accepted if dlg.name() == "Олег" else 0
    monkeypatch.setattr(SpeakerDialog, "exec", choose)
    opened.rename_speaker_dialog(["S2"])
    assert call.speaker_names()["S2"] == "Олег" and "Олег" in voices.load()

    def same_person(dlg):
        press(dlg, "Ира")  # «это тот же человек»
        return dlg.result()
    monkeypatch.setattr(SpeakerDialog, "exec", same_person)
    opened.rename_speaker_dialog(["S2"])
    assert "спикеры объединены" in opened.toast.text() and set(call.speaker_names().values()) == {"Я", "Ира"}

    def reset(dlg):
        press(dlg, "Сбросить имя")
        return dlg.result()
    monkeypatch.setattr(SpeakerDialog, "exec", reset)
    sid = next(s for s in call.speaker_names() if s != speakers.ME)
    opened.rename_speaker_dialog([sid])
    assert call.speaker_names()[sid] == "Собеседник"
    monkeypatch.setattr(SpeakerDialog, "exec", lambda dlg: 0)
    opened.rename_speaker_dialog([sid])


# ---------------- теги ----------------

def shown_calls(w):
    return [i for i in (w.list.item(n).data(ui.ROLE_ID) for n in range(w.list.count())) if i]


def test_tags_are_set_and_filter_the_list(opened, call):
    w = opened
    other = storage.new_call("record", title="Другой")
    w.reload_list()
    w._fill_more_menu()
    menu = menu_action(w.more_menu, "Теги").menu()
    menu_action(menu, "Работа").trigger()
    assert call.tag_ids() == ["work"] and w.tag_chips.itemAt(0).widget().text() == "Работа"
    row = next(w.list.item(i) for i in range(w.list.count()) if w.list.item(i).data(ui.ROLE_ID) == call.id)
    assert row.data(ui.ROLE_TAGS) == [("Работа", "accent")]
    w._fill_filter_menu()
    menu_action(w.filter_menu, "Работа").trigger()
    assert shown_calls(w) == [call.id] and w.footer.text() == "1 из 2" and not w.filter_box.isHidden()
    w.toggle_filter(ui.NO_TAGS)
    assert set(shown_calls(w)) == {call.id, other.id}
    w.toggle_filter("work")
    assert shown_calls(w) == [other.id]
    w.open_call_at(call.id)  # ссылка на скрытый фильтром созвон сбрасывает фильтр
    assert not w.tag_filter and w.current_id() == call.id and w.filter_box.isHidden()
    w.toggle_filter("personal")
    assert shown_calls(w) == [] and w.list.item(0).text() == "Нет созвонов с таким тегом"
    w._fill_filter_menu()
    menu_action(w.filter_menu, "Показать все").trigger()
    w.search.setText("работ")
    w.reload_list()
    assert shown_calls(w) == [call.id]  # поиск видит и названия тегов
    w.list.setCurrentRow(1)
    w.set_tag(call, "work", False)
    assert call.tag_ids() == [] and shown_calls(w) == []


def test_own_tags_are_created_edited_and_deleted(opened, call, monkeypatch):
    w = opened
    call.save(tags=["work"])

    def create(dlg):
        row = dlg.rows[-1]
        row.name.setText("работа")
        dlg.accept()
        assert "уже есть" in dlg.hint.text() and not dlg.result()
        row.name.setText(" R&D ")
        monkeypatch.setattr(QColorDialog, "getColor", lambda *a: QColor("#101010"))
        menu_action(row.menu, "Другой цвет").trigger()
        dlg.add_row()  # пустая строка не мешает и не сохраняется
        dlg.accept()
        return dlg.result()
    monkeypatch.setattr(TagsDialog, "exec", create)
    w.edit_tags(call)
    new = tags.load()[-1]
    assert (new.name, new.color, len(tags.load())) == ("R&D", "#101010", 3) and call.tag_ids() == ["work", new.id]
    w.toggle_filter(new.id)

    def edit(dlg):
        assert dlg.rows[0].findChildren(QLabel)[0].text() == "1 созвон"
        dlg.rows[0].name.setText("")
        dlg.accept()
        assert "Впишите название" in dlg.hint.text()
        dlg.rows[0].name.setText("Офис")
        menu_action(dlg.rows[0].menu, "Красный").trigger()
        dlg._remove(dlg.rows[-1])
        dlg.accept()
        return dlg.result()
    monkeypatch.setattr(TagsDialog, "exec", edit)
    w.edit_tags()
    assert [(t.name, t.color) for t in tags.load()] == [("Офис", "spk7"), ("Личное", "spk1")]
    assert call.tag_ids() == ["work"] and not w.tag_filter and w.tag_chips.itemAt(0).widget().text() == "Офис"
    monkeypatch.setattr(TagsDialog, "exec", lambda dlg: 0)
    w.edit_tags()
    assert len(tags.load()) == 2
    w.tag_chips.itemAt(0).widget().click()
    w.tag_menu.close()
    menu_action(w.tag_menu, "Офис").trigger()
    assert call.tag_ids() == []


def test_bookmarks(opened, call, answer, app):
    (call.path / "audio.ogg").write_bytes(b"x")
    opened.player.set_call(None)
    opened.show_current()
    app.processEvents()
    opened.player.timeline.set_position(5)
    opened.add_bookmark()
    assert call.bookmarks()[0]["t"] == 5 and "Отметка" in opened.toast.text()
    answer(text=" важно ")
    in_menu(lambda: opened.bookmark_menu(0, QPoint()), lambda menu: menu_action(menu, "Подписать").trigger())
    assert call.bookmarks()[0]["note"] == "важно" and opened.player.timeline.bookmarks == [(5, "важно")]
    in_menu(lambda: opened.bookmark_menu(0, QPoint()), lambda menu: menu_action(menu, "Удалить").trigger())
    opened.bookmark_menu(0, QPoint())
    assert call.bookmarks() == []


# ---------------- экспорт ----------------

def test_export_menu(opened, call, answer, tmp_path):
    w = opened
    for kind, label in (("md", "Markdown"), ("pdf", "PDF"), ("docx", "Word")):
        answer(file=tmp_path / f"{kind}-файл")
        w._fill_export_menu()
        menu_action(w.export_menu, label).trigger()
        assert (tmp_path / f"{kind}-файл.{kind}").stat().st_size > 0
    shown = answer(file=tmp_path / "нет" / "a.md")
    w.export_current("md")
    assert "Не удалось сохранить" in shown[0]
    w.copy_telegram()
    assert "Обсудили релиз" in QApplication.clipboard().text()
    w.copy_current()
    assert QApplication.clipboard().text() == call.summary()


def test_obsidian(opened, tmp_path):
    opened.cfg["obsidian_dir"] = str(tmp_path / "notes")
    opened._fill_export_menu()
    menu_action(opened.export_menu, "Сохранить в Obsidian").trigger()
    assert list((tmp_path / "notes").rglob("*.md")) and "Заметка в Obsidian" in opened.toast.text()
    (tmp_path / "file").touch()
    opened.cfg["obsidian_dir"] = str(tmp_path / "file")
    opened.save_obsidian()
    assert "Не удалось сохранить в Obsidian" in opened.toast.text()


def test_tasks_dialog(opened, call, answer, monkeypatch, wait, tmp_path):
    settings = []
    dlg = TasksDialog(opened, call, config.load(), lambda: settings.append(1))
    assert len(dlg.selected()) == 2  # выполненная не отмечена
    answer(box="Отмена")
    dlg.to_youtrack()
    answer(box="Открыть настройки")
    dlg.to_todoist()
    assert settings == [1]
    answer(file=tmp_path / "a.ics")
    dlg.to_ics()
    assert "BEGIN:VCALENDAR" in (tmp_path / "a.ics").read_text(encoding="utf-8") and "Сохранено: a.ics" in dlg.status.text()
    dlg.copy()
    assert QApplication.clipboard().text().startswith("☐ ")
    dlg.cfg |= {"todoist_token": "t", "youtrack_url": "u", "youtrack_token": "t", "youtrack_project": "P"}
    monkeypatch.setattr(trackers, "send_todoist", lambda cfg, c, items: len(items))
    dlg.to_todoist()
    wait(lambda: dlg.status.text() == "Добавлено в Todoist: 2" and dlg.buttons[0].isEnabled())

    def broken(*_a):
        raise trackers.TrackerError("токен не подошёл")
    monkeypatch.setattr(trackers, "send_youtrack", broken)
    dlg.to_youtrack()
    wait(lambda: dlg.status.text() == "Не получилось: токен не подошёл")
    for i in range(dlg.list.count()):
        dlg.list.item(i).setCheckState(Qt.CheckState.Unchecked)
    dlg.to_ics()
    dlg.to_todoist()
    assert dlg.status.text() == "Отметьте хотя бы одну задачу."
    dlg.close()


def test_open_tasks_from_the_window(opened, call, monkeypatch):
    shown = []
    monkeypatch.setattr(TasksDialog, "exec", lambda dlg: shown.append(len(dlg.tasks)))
    opened.open_tasks()
    call.write_summary("# Без задач")
    opened.open_tasks()
    assert shown == [3] and "нет задач" in opened.toast.text()


# ---------------- плеер ----------------

def mouse(widget, kind, x, y, button=Qt.MouseButton.LeftButton):
    pos = QPointF(x, y)
    event = QMouseEvent(kind, pos, widget.mapToGlobal(pos), button, button, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(widget, event)


def test_timeline(app, monkeypatch):
    tips, moved, menus = [], [], []
    monkeypatch.setattr(player.QToolTip, "showText", lambda pos, text, *a: tips.append(text))
    line = player.Timeline()
    line.resize(214, 40)
    line.seek.connect(lambda t: moved.append(round(t)))
    line.bookmark_menu.connect(lambda i, pos: menus.append(i))
    line.set_data(100, [(0, 50, "#ff0000", "Ира")], [(20, "решение")], [(60, "важно"), (90, "")], [(0, "Начало"), (40, "Сроки")])
    line.show()
    app.processEvents()
    line.grab()
    top, below = line._track().top(), line._track().bottom() + 2
    mouse(line, QEvent.Type.MouseMove, line._x(20), top - 5, Qt.MouseButton.NoButton)
    mouse(line, QEvent.Type.MouseMove, line._x(60), below, Qt.MouseButton.NoButton)
    mouse(line, QEvent.Type.MouseMove, line._x(45), top + 2, Qt.MouseButton.NoButton)
    assert [t.split("\n")[0] for t in tips] == ["0:20 — решение", "⚑ 1:00 — важно", "0:45 · Сроки · Ира"]
    mouse(line, QEvent.Type.MouseButtonPress, line._x(60), below, Qt.MouseButton.RightButton)
    mouse(line, QEvent.Type.MouseButtonPress, line._x(10), top + 2)
    mouse(line, QEvent.Type.MouseMove, line._x(70), top + 2)
    line.set_position(1)  # пока тянут, плеер метку не двигает
    mouse(line, QEvent.Type.MouseButtonRelease, line._x(70), top + 2)
    assert moved == [70] and menus == [0] and round(line.position) == 70
    line.close()
    assert player._fmt(3_725_000) == "1:02:05"


def test_player_prepares_two_tracks(opened, call, sound, wait):
    rec = audio.Recorder(call.path, "", "")
    rec.start()
    wait(lambda: all(t.peak_seen for t in rec.tracks.values()))
    rec.stop()
    bar = opened.player
    bar.set_call(None)
    opened.show_current()
    bar.btn_play.click()
    assert bar.status.text() == "Готовлю запись…"
    wait(lambda: bar._loaded)
    assert call.playback_path().exists() and bar.player.source().toLocalFile().endswith("playback.ogg")
    bar.speed.click()
    assert bar.speed.text() == "1.25×"
    opened.on_anchor(QUrl("t:3"))
    opened.on_anchor(QUrl("t:x"))
    opened.on_anchor(QUrl("https://example.com"))
    bar.skip(10)
    bar._on_seek(1)
    bar.stop()
    bar.set_call(None)
    bar.toggle()


def test_player_reports_broken_recording(opened, call, wait):
    for name in ("mic", "system"):
        (call.path / f"{name}.ogg").write_bytes(b"x")
    opened.player.set_call(None)
    opened.show_current()
    opened.player.play_at(3)
    wait(lambda: "Не удалось подготовить" in opened.player.status.text())


def test_speaker_fragments_can_be_heard(opened, call, wait, monkeypatch):
    subprocess.run([osdeps.ffmpeg(), "-v", "error", "-f", "lavfi", "-i", "sine=duration=14",
                    str(call.path / "audio.ogg")], check=True)
    call.write_paragraphs([{"start": 4.5, "end": 4.9, "text": "Первая реплика", "speaker": "S1"},
                           {"start": 9.0, "end": 12.0, "text": "Вторая", "speaker": "S1"}])
    opened.player.set_call(None)
    opened.show_current()
    bar = opened.player
    heard = []

    def listen(dlg):
        first, second = dlg.play_buttons
        second.click()
        wait(lambda: bar.player.position() >= 9000)
        assert dlg.active == 1 and second.toolTip() == "Остановить"
        first.click()  # назад по записи: прежнее место дальше конца этого отрезка
        wait(lambda: dlg.active == -1)
        heard.append(bar.player.position())
        second.click()
        wait(bar.is_playing)
        second.click()
        assert dlg.active == -1 and not bar.is_playing()
        bar._fail("Ошибка: нет звука")
        assert dlg.play_status.text() == "Ошибка: нет звука" and not dlg.play_status.isHidden()
        return 0
    monkeypatch.setattr(SpeakerDialog, "exec", listen)
    opened.rename_speaker_dialog(["S1"])
    assert 4900 <= heard[0] < 6500  # остановилась в конце реплики, а не пошла дальше
    assert bar.player.position() == 0 and bar._fragment is None and opened._active_para == -1


def test_speaker_dialog_without_audio_shows_only_text(opened, monkeypatch):
    monkeypatch.setattr(SpeakerDialog, "exec", lambda dlg: shown.append(dlg.play_buttons) or 0)
    shown = []
    opened.rename_speaker_dialog(["S1"])
    assert shown == [[]]


def test_transcript_follows_the_player(opened):
    opened.on_tab(1)
    for seconds, active in ((5, 1), (6, 1), (71, 3)):
        opened.on_play_position(seconds)
        assert opened._active_para == active


# ---------------- вопросы, итоги, справка ----------------

def test_ask_page(opened, call, monkeypatch, wait):
    from callsum import ask

    page = opened.page_ask
    opened.show_ask()
    page.send("когда релиз?")
    assert page.job is None and not page.banner.isHidden()  # ключа нет
    opened.cfg["api_key"] = "k"
    page.refresh()
    monkeypatch.setattr(ask, "answer", lambda cfg, q, history, calls, scope, on_text, stopped: (
        on_text("В пят"), f"В пятницу [[{call.id}@00:01:10]]")[1])
    page.input.setText("когда релиз?")
    page.btn_send.click()
    wait(lambda: page.job is None)
    text = page.view.toPlainText()
    assert "когда релиз?" in text and f"{call.title[:10]}" in text and "1:10" in text

    def broken(*_a):
        raise ValueError("сбой")
    monkeypatch.setattr(ask, "answer", broken)
    page.send("ещё?")
    wait(lambda: page.job is None)
    assert "Не получилось ответить: сбой" in page.view.toPlainText()
    monkeypatch.setattr(ask, "answer", lambda *a: [time.sleep(0.01) for _ in iter(a[-1], True)] and "")
    page.send("долгий вопрос")
    page.btn_send.click()  # «Остановить»
    assert "(остановлено)" in page.view.toPlainText()
    page.scope.set_index(1)
    page.set_scope_call(None)
    page.send("о чём?")
    assert page.job is None and "выберите созвон" in page.scope_hint.text()
    page.send("  ")
    page.reset()
    assert page.history == []
    page._on_link(QUrl(f"call:{call.id}@70"))
    assert opened.view_mode == "calls" and opened.docs.currentIndex() == 1


def test_citations(call):
    call.save(title="Очень длинное название созвона про релиз")
    text = link_citations(f"Да [[{call.id}]]  и [[{call.id}@01:02:03]] [[нет]]", {call.id: call})
    assert f"](call:{call.id})" in text and f"… · 1:02:03](call:{call.id}@3723)" in text


def test_digest_page(opened, call, monkeypatch, wait):
    monday = digest.week_start(call.created.date())
    page = opened.page_digest
    opened.show_digest(monday)
    assert "ещё не собраны" in page.view.toPlainText() and not page.btn_build.isEnabled()
    opened.cfg["api_key"] = "k"
    page.refresh()
    monkeypatch.setattr(llm, "stream", lambda cfg, system, messages, on_text, *a, **kw: (
        on_text("# Ит"), ("# Итоги\n\nРелиз вышел", False))[1])
    page.btn_build.click()
    wait(lambda: page.job is None)
    assert "Релиз вышел" in page.view.toPlainText() and page.btn_build.text() == "Обновить"

    def broken(*_a, **_kw):
        raise llm.LLMError("нет сети")
    monkeypatch.setattr(llm, "stream", broken)
    page.btn_build.click()
    wait(lambda: page.job is None)
    assert page.banner.title.text() == "Не получилось собрать итоги"
    page.btn_prev.click()
    assert "нет созвонов" in page.view.toPlainText()
    page._on_link(QUrl(f"call:{call.id}"))
    assert opened.current_id() == call.id


def test_scheduled_digest_notifies(opened, monkeypatch):
    popups = []
    monkeypatch.setattr(opened, "_popup", lambda tag, *a, **kw: popups.append(tag))
    started = []
    monkeypatch.setattr(opened.page_digest, "generate", lambda monday, quiet: started.append(monday))
    monkeypatch.setattr(digest, "due", lambda cfg, calls: date(2026, 1, 12))
    opened.check_digest()
    opened.cfg["api_key"] = "k"
    opened.check_digest()
    opened.on_digest_ready(date(2026, 1, 12))
    assert started == [date(2026, 1, 12)] and popups == ["digest:2026-01-12"]
    opened.on_notification_action(popups[0], "open")
    assert opened.view_mode == "digest" and opened.page_digest.monday == date(2026, 1, 12)


def test_notifications_open_the_right_page(opened, call, monkeypatch):
    opened.show_ask()
    opened.on_notification_action(f"call:{call.id}", "default")
    assert opened.view_mode == "calls" and opened.current_id() == call.id
    opened._tray_click = ("call", call.id)
    opened.show_ask()
    opened.on_tray_message_clicked()
    assert opened.view_mode == "calls"
    popups = []
    monkeypatch.setattr(opened, "_popup", lambda tag, *a, **kw: popups.append(tag))
    monkeypatch.setattr(opened, "isActiveWindow", lambda: False)
    monkeypatch.setattr(opened.tray, "isVisible", lambda: True)
    for mode, expected in (("none", 0), ("summary", 1), ("all", 2)):
        popups.clear()
        opened.cfg["notifications"] = mode
        opened.notify("a", "b")
        opened.notify("a", "b", kind="summary", call_id=call.id)
        assert len(popups) == expected


def test_help(opened, wait, monkeypatch):
    opened.show_help("14-troubleshooting")
    page = opened.help_window
    assert page.current == "14-troubleshooting"
    page.search.setText("прокси")
    assert 0 < page.list.count() < len(help_view.topics()) and page.view.extraSelections()
    page.search.setText("ъъъ")
    assert "Ничего не найдено" in page.view.toPlainText()
    page._on_link(QUrl("help:14-troubleshooting"))
    page._on_link(QUrl("https://example.com"))
    page.show_topic("нет такой")
    assert page.current == "14-troubleshooting"
    code = "import sys; open(sys.argv[-1], 'w').write('OK'); sys.exit('--self-check' not in sys.argv)"
    monkeypatch.setattr(osdeps, "app_command", lambda: [sys.executable, "-c", code])
    page.self_check()
    page.self_check()  # вторая проверка не начинается
    wait(lambda: page.proc is None)
    assert page.status.text() == "Всё в порядке." and "OK" in page.view.toPlainText()
    page._check_done(1, Path("/нет"))
    assert "Отчёт не получен" in page.view.toPlainText()
    page.close()


# ---------------- настройки ----------------

def choose(combo: QComboBox, value):
    combo.setCurrentIndex(combo.findData(value))
    assert combo.currentData() == value


def test_settings_are_applied(opened, monkeypatch):
    def save(dlg):
        choose(dlg.theme, "dark")
        choose(dlg.retention, "30")
        dlg.proxy.setText("ftp://x")
        dlg.accept()
        assert not dlg.result() and "Прокси должен" in dlg.proxy_status.text()
        dlg.proxy.setText("")
        dlg.accept()
        return dlg.result()
    monkeypatch.setattr(SettingsDialog, "exec", save)
    for show in (opened.show_ask, opened.show_digest):
        show()
        opened.open_settings("Общие")
    saved = config.load()
    assert (saved["theme"], saved["audio_retention_days"]) == ("dark", 30) and "сохранены" in opened.toast.text()
    opened.cfg["proxy"] = "ftp://x"
    opened.apply_proxy()


@pytest.fixture
def settings(opened):
    dlg = SettingsDialog(config.load(), opened)
    yield dlg
    dlg.close()


def test_cloud_settings(settings, server, wait):
    dlg = settings
    choose(dlg.backend, "custom")
    choose(dlg.stt_backend, "custom")
    dlg.cloud_url.setText(f"{server.url}/v1")
    dlg.stt_url.setText(f"{server.url}/v1")
    dlg._set_cloud_key("custom", "k")
    assert dlg.cloud_key.text() == "k"
    server.reply({"data": [{"id": "big"}, {"id": "small"}]})
    dlg.cloud_load.click()
    wait(lambda: "Найдено моделей: 2" in dlg.cloud_status.text())
    dlg.cloud_model.setCurrentText("small")
    server.replies.clear()
    server.reply([{"choices": [{"delta": {"content": "да"}, "finish_reason": "stop"}]}, "[DONE]"])
    dlg.cloud_check.click()
    wait(lambda: dlg.cloud_status.text() == "Подключение работает (small).")
    server.replies.clear()
    server.reply({"text": ""})
    dlg.stt_check.click()
    wait(lambda: dlg.stt_status.text() == "Подключение работает (whisper-1).")
    server.replies.clear()
    server.reply({"data": []})
    dlg.cloud_load.click()
    wait(lambda: "ни одной модели" in dlg.cloud_status.text())
    result = dlg.result_config()
    assert result["cloud_models"] == {"custom": "small"} and result["cloud_keys"] == {"custom": "k"}
    for name in cloud.LLM_PROVIDERS:
        choose(dlg.backend, name)
    choose(dlg.stt_backend, "groq")
    assert "groq" in dlg.stt_status.text()


def test_ollama_settings(settings, server):
    server.reply({"models": [{"name": "qwen"}]})
    settings.ollama_url.setText(server.url)
    choose(settings.backend, "ollama")
    assert settings.ollama_model.currentText() == "qwen" and "Найдено моделей: 1" in settings.ollama_status.text()
    settings.ollama_model.setCurrentText("своя")
    settings._refresh_ollama()
    assert settings.result_config()["ollama_model"] == "своя"


def test_integrations_settings(settings, server, wait, monkeypatch, answer, tmp_path):
    dlg = settings
    dlg._check_youtrack()
    dlg._check_todoist()
    assert "Заполните" in dlg.yt_status.text() and "Вставьте токен" in dlg.td_status.text()
    dlg.yt_url.setText(server.url)
    dlg.yt_token.setText("t")
    dlg.yt_project.setText("CALL")
    dlg.todoist.setText("t")
    monkeypatch.setattr(trackers, "TODOIST_API", server.url)
    server.reply(b'[{"id": "0-1", "shortName": "CALL"}]')
    dlg._check_youtrack()
    wait(lambda: "проект найден" in dlg.yt_status.text())
    dlg._check_todoist()
    wait(lambda: dlg.td_status.text() == "Токен подходит.")
    dlg._check_calendar()
    wait(lambda: dlg.cal_status.text() == "Добавьте ссылку на календарь.")
    monkeypatch.setattr(osdeps, "check_proxy", lambda text: "отвечает")
    dlg._check_proxy()
    wait(lambda: dlg.proxy_status.text() == "отвечает")
    answer(file=tmp_path)
    dlg._pick_obsidian()
    assert dlg.obsidian.text() == str(tmp_path)
    press(dlg, "Скопировать JSON")
    assert "mcpServers" in QApplication.clipboard().text()
    press(dlg, "Освободить сейчас")
    assert "выгружена" in dlg.ram_status.text()


def test_recording_check_from_settings(settings, monkeypatch, wait):
    asked = []
    monkeypatch.setattr(audio, "check_recording", lambda mic, system: (asked.append((mic, system)), "работает")[1])
    settings.record_system.setChecked(False)
    settings.rec_check.click()
    wait(lambda: settings.rec_status.text() == "работает" and settings.rec_check.isEnabled())
    assert asked == [("", None)]

    def broken(*_a):
        raise audio.AudioError("нет звука")
    monkeypatch.setattr(audio, "check_recording", broken)
    settings.rec_check.click()
    wait(lambda: settings.rec_status.text() == "Не получилось: нет звука")


def test_voices_in_settings(opened, answer):
    for name in (voices.OWN_VOICE, "Ира", "Олег"):
        voices.remember(name, [1, 0])
    voices.remember("Ира", [0, 1])
    dlg = SettingsDialog(config.load(), opened)
    rows = [dlg.voices_list.item(i).text() for i in range(3)]
    assert rows[0].startswith("Я (ваш голос)") and "2 варианта голоса" in rows[1]
    dlg.voices_list.setCurrentRow(2)
    dlg.btn_forget.click()
    assert "Олег" not in voices.load()
    answer(yes=True)
    dlg.btn_forget_all.click()
    assert voices.load() == {} and not dlg.btn_forget.isEnabled()
    dlg.close()


# ---------------- обновления и вторая копия ----------------

RELEASE = updates.Release("99.0.0", "## Новое", "https://example.com", {
    "call-summarizer-99.0.0-linux-x86_64.tar.gz": updates.Asset("call-summarizer-99.0.0-linux-x86_64.tar.gz", "u", 2**21)})


def test_update_check(opened, settings, monkeypatch, wait):
    monkeypatch.setattr(updates, "latest", lambda cfg: RELEASE)
    opened.cfg["update_check"] = False
    opened.check_updates()
    opened.cfg |= {"update_check": True, "update_last_check": datetime.now().isoformat()}
    opened.check_updates()
    assert opened.release is None  # сегодня уже проверяли
    opened.check_updates(force=True)
    wait(lambda: opened.release)
    assert opened.btn_update.text() == "⬆ Версия 99.0.0" and not opened.btn_update.isHidden()
    settings._check_updates()
    wait(lambda: "Доступна версия 99.0.0" in settings.update_status.text())
    settings.btn_update_now.click()
    assert settings.update_release is RELEASE and settings.result()


def test_update_checker_reports_problems(app, monkeypatch, wait):
    checker, events = update_view.Checker(), []
    checker.none.connect(lambda: events.append("нет"))
    checker.failed.connect(events.append)
    answers = [updates.Release("0.1", "", ""), updates.UpdateError("нет сети"), ValueError("сбой")]

    def latest(_cfg):
        result = answers.pop(0)
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(updates, "latest", latest)
    for n in range(3):
        checker.run({})
        wait(lambda n=n: len(events) == n + 1)
    assert events == ["нет", "нет сети", "сбой"]


def test_update_is_installed_after_retry(opened, monkeypatch, wait):
    monkeypatch.setattr(installs, "current_kind", lambda: "user")
    attempts = []

    def download(_cfg, asset, on_progress):
        attempts.append(asset.name)
        on_progress(0.5)
        if len(attempts) == 1:
            raise updates.UpdateError("нет сети")
        return Path("a")
    monkeypatch.setattr(updates, "download", download)
    monkeypatch.setattr(updates, "install", lambda kind, path, on_status: f"/bin/{kind}")
    started, quits = [], []
    monkeypatch.setattr(updates, "restart", started.append)
    monkeypatch.setattr(opened, "quit_app", lambda: quits.append(1))

    def install(dlg):
        assert "Скачается 2 МБ" in dlg.info.text()
        dlg.btn_go.click()
        wait(lambda: "Не получилось обновить: нет сети" in dlg.info.text())
        dlg.btn_go.click()
        wait(dlg.result)
        return dlg.result()
    monkeypatch.setattr(update_view.UpdateDialog, "exec", install)
    opened.open_update()
    opened.open_update(RELEASE)
    assert started == ["/bin/user"] and quits == [1]


def test_update_can_be_skipped_or_wait(opened, monkeypatch):
    dlg = update_view.UpdateDialog(opened, RELEASE, {})
    assert dlg.btn_go.isHidden() and "git pull" in dlg.info.text()  # из исходников не обновляемся
    dlg.close()
    monkeypatch.setattr(installs, "current_kind", lambda: "user")
    busy = update_view.UpdateDialog(opened, RELEASE, {}, "Идёт запись")
    assert busy.info.text() == "Идёт запись" and not busy.btn_go.isEnabled()
    busy.close()
    opened.on_update_found(RELEASE)
    monkeypatch.setattr(update_view.UpdateDialog, "exec", lambda dlg: dlg.btn_skip.click() or dlg.result())
    opened.on_notification_action("update:", "open")
    assert config.load()["update_skipped"] == "99.0.0" and opened.btn_update.isHidden()


def test_second_copy(opened, monkeypatch, answer):
    conflict = installs.Conflict("Две копии", "Удалить", False)
    resolved = []
    monkeypatch.setattr(installs, "find", lambda: conflict)
    monkeypatch.setattr(installs, "resolve", resolved.append)
    shown = answer(box="Удалить")
    opened.check_installs()
    assert resolved == [conflict] and "Старая копия удалена" in opened.toast.text()
    conflict.restart = True
    opened.pipeline._pending.add("x")
    opened.check_installs()  # идёт обработка — спросим потом
    assert opened._install_conflict is conflict
    opened.pipeline._pending.clear()

    def busy(_conflict):
        raise OSError("файл занят")
    monkeypatch.setattr(installs, "resolve", busy)
    opened._ask_install_conflict()
    assert "файл занят" in shown[-1]
    answer(box="Не сейчас")
    opened.check_installs()
    opened.check_installs()
    assert shown.count("Две копии") == 3 and config.load()["install_conflict_dismissed"] == "Две копии"


# ---------------- окно и трей ----------------

def test_close_hides_to_tray(opened, monkeypatch, answer):
    monkeypatch.setattr(opened, "tray_available", lambda: True)
    opened.close()
    assert opened.isHidden() and config.load()["tray_hint_shown"]
    opened.handle_command("show")
    assert opened.isVisible()
    opened.toggle_window()
    opened.toggle_window()
    assert opened.isVisible()
    opened.pipeline._pending.add("x")
    shown = answer(yes=False)
    opened.quit_app()
    assert opened.isVisible() and "Идёт обработка" in shown[0]
    opened.pipeline._pending.clear()


def test_search_opens_the_found_place(opened, call, app):
    opened.search.setText("сервер обновим")
    opened._search_call = None
    opened.reload_list()
    assert opened.docs.currentIndex() == 1 and opened.transcript_view.extraSelections()
    opened.search.setText("такого нет")
    opened.reload_list()
    assert opened.list.item(0).text() == "Ничего не найдено"
    opened.resize(900, 600)
    opened.cfg["theme"] = "system"
    opened.on_scheme_changed()
    app.processEvents()
