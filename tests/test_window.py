"""Настоящее окно без экрана: страницы, поиск, темы и настройки открываются и показывают данные."""

import pytest
from PySide6.QtGui import QIcon

from callsum import config, theme, ui
from callsum.help_view import HelpWindow, topics
from callsum.settings_dialog import SettingsDialog
from callsum.tasks_dialog import TasksDialog


@pytest.fixture
def window(app, call, monkeypatch):
    # уведомления и поиск звонков обращаются к системе — здесь проверяем только окно
    monkeypatch.setattr(ui.Notifier, "available", staticmethod(lambda: False))
    theme.apply(app, "light")
    w = ui.MainWindow(QIcon())
    w.show()
    app.processEvents()
    yield w
    w.watcher.stop()
    w._quitting = True
    w.close()
    w.deleteLater()
    app.processEvents()


def test_call_page_shows_summary_transcript_and_stats(app, window, call):
    window.open_call_at(call.id)
    app.processEvents()
    assert window.current_call().id == call.id
    for tab, text in ((0, "Обсудили релиз и сроки."), (1, "начнём с релиза"), (2, "Кто сколько говорил")):
        window.on_tab(tab)
        assert text in window.docs.currentWidget().toPlainText()


def test_search_filters_the_list(window, call):
    for query, found in (("сервер", [call.id]), ("бюджет", []), ("", [call.id])):
        window.search.setText(query)
        window.reload_list()
        ids = [window.list.item(i).data(ui.ROLE_ID) for i in range(window.list.count())]
        assert [i for i in ids if i] == found  # без заголовков с датами


def test_other_pages_and_dark_theme(app, window):
    window.show_ask()
    assert window.stack.currentWidget() is window.page_ask
    window.show_digest()
    assert window.stack.currentWidget() is window.page_digest
    window.cfg["theme"] = "dark"
    window.apply_theme()
    app.processEvents()


def test_settings_save_without_changes_keeps_config(window):
    cfg = config.load()
    dlg = SettingsDialog(cfg, window)
    result = dlg.result_config()
    assert {k: result[k] for k in config.DEFAULTS} == {k: cfg[k] for k in config.DEFAULTS}
    dlg.close()


def test_tasks_dialog_and_help(window, call):
    TasksDialog(window, call, config.load(), lambda *_: None).close()
    help_window = HelpWindow(window)
    assert len(topics()) >= 10
    help_window.close()
