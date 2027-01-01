"""Разбор саммари, шаблоны, статистика разговора, сборка абзацев и поиск по созвонам."""

from datetime import date, datetime

import pytest

from callsum import ask, sections, speakers, stats, templates


def test_chapters_and_tasks_from_summary(call):
    assert call.chapters() == [(0, "Приветствие"), (70, "Сроки релиза")]
    ira, oleg, nobody = call.tasks()
    assert (ira.assignee, ira.what, ira.due_date, ira.at) == (
        "Ира", "подготовить список изменений", date(2026, 1, 16), 5)
    assert oleg.done and oleg.deadline == "" and oleg.due_date is None
    assert nobody.assignee == "" and nobody.what == "Написать в поддержку"


def test_without_section_removes_only_that_section(call):
    text = sections.without_section(call.summary(), sections.CHAPTER_HEADINGS)
    assert "Хронология" not in text and "Сроки" not in text and "Кто дежурит" in text


@pytest.mark.parametrize("due, expected", [
    ("16.01.2026", date(2026, 1, 16)),
    ("до 20.12.25", date(2025, 12, 20)),
    ("05.01", date(2026, 1, 5)),  # сказано в декабре — значит, следующий год
    ("31.02.2026", None),
    ("к пятнице", None),
])
def test_parse_due(due, expected):
    assert sections.parse_due(due, date(2025, 12, 20)) == expected


@pytest.mark.parametrize("text, rest, key", [
    ("<!-- template: standup -->\n# Планёрка", "# Планёрка", "standup"),
    ("<!-- template: unknown -->\n# Встреча", "# Встреча", ""),
    ("# Встреча", "# Встреча", ""),
])
def test_template_marker(text, rest, key):
    assert templates.split_marker(text) == (rest, key)


def test_partial_template_marker_is_hidden():
    assert templates.hide_partial_marker("<!-- templ") == ""
    assert templates.hide_partial_marker("<!-- template: standup -->\n# Пл") == "# Пл"
    assert templates.hide_partial_marker("# Пл") == "# Пл"


def test_instructions_follow_the_chosen_template():
    when = datetime(2026, 1, 15, 10)
    assert "По участникам" in templates.instructions("standup", "", when)
    assert templates.instructions(templates.CUSTOM, " Коротко. ", when).startswith("Коротко.\n")
    auto = templates.instructions(templates.AUTO, "", when)
    assert all(f"### {key} —" in auto for key in templates.NAMES) and "четверг, 15.01.2026" in auto


def test_stats(call):
    st = stats.compute(call.paragraphs(), call.speaker_names(), call.duration)
    me, ira, other = st.people
    assert (me.name, me.talk, me.turns, me.longest_at) == ("Я", 9.0, 2, 70.0)
    assert me.fillers == {"ну": 1, "значит": 1}
    assert ira.interruptions == 0
    assert other.interruptions == st.interruptions == 1  # Ира не договорила фразу
    assert st.silence == pytest.approx(80 - st.talk_total)
    assert stats.compute([{"start": 0, "end": 1, "text": "а", "speaker": None}], {}, 1) is None


def test_build_paragraphs_splits_on_speaker_and_pause():
    words = [{"s": s, "e": s + 0.5, "w": w} for s, w in ((0, " Да,"), (0.6, " начнём."), (1.2, " Хорошо."), (9, " Итак"))]
    paras = speakers.build_paragraphs(words, ["me", "me", "S1", "S1"])
    assert [(p["speaker"], p["text"]) for p in paras] == [("me", "Да, начнём."), ("S1", "Хорошо."), ("S1", "Итак")]


def test_single_remote_speaker_is_just_the_other_side():
    assert speakers.default_names(["me", "S1"]) == {"me": "Я", "S1": "Собеседник"}
    assert speakers.default_names(["S1", "S2"]) == {"S1": "Спикер 1", "S2": "Спикер 2"}


def test_search_finds_other_word_forms(call):
    index = ask.Index([call])
    assert [c.call.id for c in index.search("изменение сервера")] == [call.id]
    assert index.search("бюджет") == [] and index.search("и в на") == []


def test_question_context_has_catalog_summary_and_excerpts(call):
    text = ask.context([call], "когда обновим сервер?")
    assert f"- {call.id} | 15.01.2026 10:00 | Планирование релиза | участники: Ира, Спикер 2" in text
    assert f'<summary call="{call.id}">' in text and "[00:00:09] Спикер 2: А сервер" in text
    assert "<transcript>" in ask.context([call], "сроки", scope=call)
