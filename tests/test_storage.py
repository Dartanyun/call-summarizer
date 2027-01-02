"""Библиотека созвонов: транскрипт, имена участников, исправления, хранение аудио."""

from datetime import datetime, timedelta

import pytest

from callsum import speakers, storage, tags, theme


def test_new_calls_get_separate_folders_and_come_back_newest_first():
    first, second = storage.new_call("record"), storage.new_call("import", "Импорт")
    first.save(created="2026-01-01T10:00:00")
    assert first.path != second.path
    assert [c.id for c in storage.list_calls()] == [second.id, first.id]
    assert second.title == "Импорт"


def test_broken_meta_does_not_break_the_call(tmp_path):
    (tmp_path / "meta.json").write_text("{не json", encoding="utf-8")
    c = storage.Call(tmp_path)
    assert c.title == "Без названия" and c.duration == 0 and c.transcript() == "" and c.summary() == ""


def test_title_comes_from_summary_unless_user_or_calendar_set_it(call):
    assert call.title == "Планирование релиза"
    call.save(title="Моё название", title_manual=True)
    call.write_summary("# Другое\n")
    assert call.title == "Моё название"
    call.save(title="Из календаря", title_manual=False, title_source="calendar")
    call.write_summary("# Третье\n")
    assert call.title == "Из календаря"


def test_rename_changes_transcript_and_summary(call):
    assert call.participants() == ["Я", "Ира", "Спикер 2"]
    call.write_summary("# Релиз\n\nСпикер 2 обновит сервер. Спикер 20 ни при чём.")
    call.rename_speaker("S2", " Олег ")
    assert "[00:00:09] Олег: А сервер" in call.transcript()
    assert "Олег обновит сервер. Спикер 20 ни при чём." in call.summary()
    call.rename_speaker("S2", "")
    assert call.speaker_names()["S2"] == "Спикер 2"


def test_model_sees_standard_labels_not_names(call):
    assert "Спикер 1:" in call.label_transcript() and "Ира" not in call.label_transcript()


def test_merge_speakers_keeps_name_and_averages_voice(call):
    call.write_voice_embeddings({"S1": [1.0, 0.0], "S2": [0.0, 1.0]})
    call.merge_speakers(["S1"], into="S2")
    assert speakers.speaker_ids(call.paragraphs()) == ["me", "S2"]
    assert call.speaker_names() == {"me": "Я", "S2": "Ира"}
    assert call.voice_embeddings() == {"S2": pytest.approx([0.70711, 0.70711])}


def test_user_cannot_be_merged_into_someone(call):
    before = call.paragraphs()
    call.merge_speakers(["me"], into="S1")
    call.merge_speakers(["S1"], into="me")
    assert call.paragraphs() == before


def test_correction_replaces_whole_words_everywhere(call):
    call.add_correction("релиза", "выпуска")
    assert "начнём с выпуска." in call.transcript()
    assert call.summary().startswith("# Планирование выпуска")
    assert storage.apply_corrections("Ира и Ирак, ИРА", {"ира": r"Ир\1"}) == r"Ир\1 и Ирак, Ир\1"


def test_bookmarks_are_sorted_and_never_negative(call):
    call.add_bookmark(30.04, " важно ")
    call.add_bookmark(-5)
    assert call.bookmarks() == [{"t": 0.0, "note": ""}, {"t": 30.0, "note": "важно"}]


def test_playback_needs_mixed_file_for_two_tracks(call):
    (call.path / "mic.ogg").touch()
    assert call.playback_path().name == "mic.ogg"
    (call.path / "system.ogg").touch()
    assert call.playback_path() is None
    (call.path / "playback.ogg").touch()
    assert call.playback_path().name == "playback.ogg"


def test_cleanup_deletes_only_old_unprotected_audio():
    calls = {}
    for name, age, extra in (("old", 40, {}), ("fresh", 1, {}), ("kept", 40, {"keep_audio": True}),
                             ("busy", 40, {}), ("queued", 40, {"status": "queued"})):
        c = calls[name] = storage.new_call("record")
        created = datetime.now() - timedelta(days=age)
        c.save(created=created.isoformat(timespec="seconds"), **{"status": "done", **extra})
        (c.path / "mic.ogg").touch()
    every = list(calls.values())
    assert storage.cleanup_audio(every, 0, set()) == []
    assert storage.cleanup_audio(every, 30, {calls["busy"].id}) == [calls["old"]]
    assert [n for n, c in calls.items() if not c.tracks()] == ["old"]


def test_speaker_fragments_match_their_text(call):
    words = [{"s": 10 + i, "e": 10.9 + i, "w": " слово"} for i in range(60)]
    call.write_words([{"s": 0, "e": 1, "w": " До"}, *words])
    call.write_paragraphs([{"start": 0, "end": 1, "text": "До", "speaker": "S1"},
                           {"start": 5, "end": 6, "text": "Другой", "speaker": "S2"},
                           {"start": 10, "end": 69.9, "text": " ".join(["слово"] * 60), "speaker": "S1"}])
    long, short = call.fragments(["S1"])
    assert short == {"start": 0, "end": 1, "text": "До"}
    shown = long["text"].count("слово")
    assert long["text"].endswith("…") and shown < 30 and long["end"] == pytest.approx(9.9 + shown)
    (call.path / "words.json").unlink()  # старые записи: времени слов нет — играем реплику целиком
    assert call.fragments(["S1"], count=1)[0]["end"] == 69.9


def test_tags_survive_broken_files(call):
    assert [t.name for t in tags.load()] == ["Работа", "Личное"]
    tags.save([])
    assert tags.load() == []  # все теги удалены — стандартные сами не возвращаются
    tags.TAGS_FILE.write_text('{"tags": [{"id": "a", "name": "А", "color": "\\"/><x"}]}', encoding="utf-8")
    assert tags.load() == [tags.Tag("a", "А", "muted")]
    tags.TAGS_FILE.write_text("[]", encoding="utf-8")
    assert tags.load() == tags.DEFAULTS
    call.save(tags="мусор")
    assert call.tag_ids() == []
    assert tags.next_color(tags.DEFAULTS) == "spk3"
    full = [tags.Tag(c, c, c) for c, _name in tags.COLORS]
    assert tags.next_color(full) == "accent"


def test_custom_tag_color_is_visible_in_both_themes(monkeypatch):
    for dark, color in ((True, "#101010"), (False, "#fafafa")):
        monkeypatch.setattr(theme, "is_dark", dark)
        assert theme.tag_color(color) != color and theme.tag_color("#3070c0") == "#3070c0"
