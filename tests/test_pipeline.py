"""Очередь обработки: импорт → распознавание → говорящие → саммари. Модели подменены."""

import threading

import numpy as np
import pytest

from callsum import calendar_ics, config, live, llm, pipeline, speakers, storage, summarize, transcribe, voices

RATE = 16000
ICS = ("BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:1\r\nSUMMARY:Планёрка\r\nDTSTART:20260115T100000\r\nDTEND:20260115T103000\r\n"
       "ATTENDEE;CN=Ира:mailto:i@e.com\r\nATTENDEE;CN=Олег:mailto:o@e.com\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")


def word(start, end, text):
    return {"s": start, "e": end, "w": f" {text}"}


def sound_file(path, seconds=8.0):
    path.write_bytes(transcribe._encode_ogg_bytes(0.3 * np.sin(np.arange(int(seconds * RATE)) / 5)))
    return path


@pytest.fixture
def cfg():
    return {**config.load(), "api_key": "k"}


@pytest.fixture
def pipe(app, cfg):
    p = pipeline.Pipeline(lambda: cfg)
    p.events = []
    p.status.connect(lambda cid, text, frac: p.events.append(text))
    p.stage_done.connect(lambda cid, stage: p.events.append(f"готово: {stage}"))
    p.failed.connect(lambda cid, stage, msg: p.events.append(f"ошибка {stage}: {msg}"))
    p.idle.connect(lambda: p.events.append("простой"))
    return p


@pytest.fixture
def models(monkeypatch):
    """Вместо моделей: два предложения, два собеседника и саммари."""
    heard = [word(0, 3, "Привет."), word(3, 6, "Пока."), word(6, 7.5, "Угу.")]
    monkeypatch.setattr(transcribe, "transcribe", lambda *a, **kw: list(heard))
    monkeypatch.setattr(speakers, "ensure_models", lambda *a, **kw: ("seg", "emb"))
    monkeypatch.setattr(speakers, "diarize", lambda *a: [(0, 3, 0), (3, 6, 1)])
    monkeypatch.setattr(speakers, "merge_clusters", lambda turns, *a, **kw: turns)
    monkeypatch.setattr(speakers, "voice_embeddings", lambda *a, **kw: {"S1": [1, 0, 0], "S2": [0, 1, 0]})
    monkeypatch.setattr(summarize, "identify_speakers", lambda *a, **kw: {"Спикер 2": ("Олег", True)})
    monkeypatch.setattr(llm, "stream", lambda cfg, system, messages, on_text, *a: (on_text("# Ит"), ("# Итог", False))[1])
    return heard


def new_call(*tracks, source="import"):
    c = storage.new_call(source)
    c.save(created="2026-01-15T10:00:00", duration=8.0)
    for t in tracks:
        sound_file(c.path / f"{t}.ogg")
    return c


def run(pipe, wait, call, stages, src=None):
    pipe.events.clear()
    pipe.enqueue(call, stages, src)
    wait(lambda: pipe.events[-1:] == ["простой"])
    assert not pipe.is_busy()
    return pipe.events


def test_file_goes_through_all_stages(pipe, models, wait, tmp_path):
    voices.remember("Ира", [1, 0, 0])
    call = new_call()
    chunks = []
    pipe.summary_chunk.connect(lambda cid, text: chunks.append(text))
    events = run(pipe, wait, call, ["import", "transcribe", "speakers", "summarize"], sound_file(tmp_path / "Созвон.ogg"))
    assert [e for e in events if e.startswith(("готово", "ошибка"))] == [
        "готово: import", "готово: transcribe", "готово: speakers", "готово: summarize"]
    done = storage.Call(call.path)
    assert (done.status, done.title, done.duration) == ("done", "Итог", pytest.approx(8, abs=0.1))
    # Ира узнана по голосу, Олега назвала модель
    assert done.speaker_names() == {"S1": "Ира", "S2": "Олег"} and chunks == ["# Ит"]
    assert done.meta["summary_label"] == "Claude Opus 5.6"


def test_recording_has_my_track_and_playback(pipe, cfg, models, monkeypatch, wait, tmp_path):
    (tmp_path / "a.ics").write_text(ICS, encoding="utf-8")
    cfg["calendar_urls"] = str(tmp_path / "a.ics")
    limits = []
    monkeypatch.setattr(speakers, "merge_clusters", lambda turns, *a, max_speakers, **kw: (limits.append(max_speakers), turns)[1])
    monkeypatch.setattr(speakers, "voice_embeddings", lambda *a, **kw: {
        "me": [0, 0, 1], "S1": [1, 0, 0], "S2": [0.95, 0.1, 0]})
    voices.remember("Ира", [1, 0.05, 0])
    call = new_call("mic", "system", source="recording")
    run(pipe, wait, call, ["transcribe", "speakers"])
    call = storage.Call(call.path)
    assert (call.status, call.title) == ("transcribed", "Планёрка") and call.playback_path().exists()
    assert limits == [1]  # в приглашении двое, один из них — вы
    # оба «спикера» — Ира, поэтому это один человек; остальное сказано в микрофон
    assert call.speaker_names() == {"S1": "Ира", "me": "Я"}
    assert voices.OWN_VOICE in voices.load()


def test_one_to_one_and_no_diarization(pipe, cfg, models, monkeypatch, wait):
    monkeypatch.setattr(speakers, "diarize", lambda *a: pytest.fail("кластеризация не нужна"))
    monkeypatch.setattr(speakers, "voice_embeddings", lambda *a, **kw: {})
    call = new_call("mic", "system")
    call.save(num_speakers=1)
    run(pipe, wait, call, ["transcribe", "speakers"])
    assert set(call.speaker_names()) == {"S1"}  # вторая дорожка звучит всё время
    cfg["diarize"] = False
    run(pipe, wait, call, ["speakers"])
    assert set(call.speaker_names()) == {"S1"}


def test_live_words_need_only_the_tail(pipe, models, monkeypatch, wait):
    asked = []
    monkeypatch.setattr(transcribe, "transcribe_pcm", lambda pcm, time_offset, on_status, **kw: (
        on_status("Распознавание", 0.5), asked.append((time_offset, round(pcm.size / RATE))),
        [word(16, 19, "хвост.")])[2])
    call = new_call()
    sound_file(call.path / "audio.ogg", 20)
    live.save_live_cache(call.path, [word(0, 15, "начало")], 15.5)
    run(pipe, wait, call, ["transcribe"])
    assert call.transcript().endswith("начало хвост.") and asked == [(14.0, 6)]
    assert live.load_live_cache(call.path) is None
    live.save_live_cache(call.path, [word(0, 15, "всё")], 19)
    run(pipe, wait, call, ["transcribe"])
    assert call.transcript().endswith("всё") and len(asked) == 1


@pytest.mark.parametrize("tracks, stage, heard, error", [
    ([], "transcribe", [], "У этого созвона нет аудиозаписи."),
    (["audio"], "transcribe", [], "Речь в записи не найдена"),
    ([], "summarize", [], "Транскрипт пустой"),
])
def test_errors_are_saved(pipe, models, monkeypatch, wait, tracks, stage, heard, error):
    monkeypatch.setattr(transcribe, "transcribe", lambda *a, **kw: heard)
    call = new_call(*tracks)
    events = run(pipe, wait, call, [stage, "speakers"])
    assert events[-2].startswith(f"ошибка {stage}: {error}")
    assert call.status == "error" and call.meta["failed_stage"] == stage and error in call.meta["error"]


def test_cancel_running_and_queued(pipe, models, monkeypatch, wait, call):
    started, go = threading.Event(), threading.Event()

    def slow(*_a, cancelled, **_kw):
        started.set()
        go.wait(20)
        if cancelled():
            raise transcribe.Cancelled()

    monkeypatch.setattr(transcribe, "transcribe", slow)
    first, second = new_call("audio"), new_call("audio")
    pipe.enqueue(first, ["transcribe"])
    assert started.wait(20)
    pipe.enqueue(call, ["transcribe"])
    pipe.enqueue(second, ["transcribe"])
    assert pipe.is_busy(call.id) and call.status == "queued"
    pipe.cancel(call.id)  # ждал в очереди — снимается сразу, готовое саммари остаётся
    assert not pipe.is_busy(call.id) and call.status == "done"
    pipe.cancel(second.id)
    pipe.cancel(first.id)
    assert pipe.is_cancelling(first.id)
    go.set()
    wait(lambda: pipe.events[-1:] == ["простой"])
    assert pipe.events[-2] == "ошибка transcribe: Отменено." and first.status == "recorded"
    pipe.cancel(first.id)  # уже не в обработке
    assert not pipe.is_cancelling(first.id)


def test_error_after_cancel_is_a_cancel(pipe, monkeypatch, wait, call):
    def broken(*_a):
        pipe.cancel(call.id)
        raise RuntimeError("поток закрыт")
    monkeypatch.setattr(pipe, "_do_summarize", broken, raising=False)
    assert run(pipe, wait, call, ["summarize"])[-2] == "ошибка summarize: Отменено." and call.status == "done"


def test_model_is_unloaded_when_idle(pipe, models, monkeypatch, wait, call):
    unloaded = []
    monkeypatch.setattr(transcribe, "unload_model", lambda: unloaded.append(1))
    pipe.IDLE_UNLOAD_SECONDS = 0.05
    run(pipe, wait, call, ["summarize"])
    wait(lambda: unloaded)
    pipe._pending.add("x")
    pipe._unload_if_idle()
    assert unloaded == [1]


def test_notes_for_the_model(cfg, call):
    call.add_bookmark(5, "важно")
    call.add_bookmark(70)
    assert "[00:00:05] («важно»), [00:01:10]" in pipeline.Pipeline._bookmarks_note(call)
    later = storage.new_call("record", title="Созвон")
    later.save(created="2026-01-20T10:00:00")
    note = pipeline.Pipeline._prev_call_note
    assert note(later, cfg) == ""  # ничего общего
    later.write_paragraphs([{"start": 0, "end": 1, "text": "да", "speaker": "S1"}])
    later.rename_speaker("S1", "Ира")
    text = note(later, cfg)
    assert "список изменений" in text and "обновить сервер" not in text and "Кто дежурит" in text
    assert note(later, {**cfg, "summary_context_prev": False}) == ""
    call.save(calendar={"title": "Планёрка"})
    later.write_paragraphs([])
    later.save(calendar={"title": "планёрка"})
    assert "список изменений" in note(later, cfg)
    later.save(created="2026-03-20T10:00:00")
    assert note(later, cfg) == ""  # прошло больше двух недель


def test_names_are_asked_once_and_failures_do_not_matter(pipe, cfg, call, monkeypatch):
    hints = []

    def failed(*_a, **_kw):
        raise llm.LLMError("нет сети")
    monkeypatch.setattr(summarize, "identify_speakers", failed)
    pipe._name_speakers(call, cfg, "…")
    monkeypatch.setattr(summarize, "identify_speakers", lambda *a, hint, **kw: (hints.append(hint), {"Спикер 2": ("Олег", False)})[1])
    call.save(calendar={"title": "x", "attendees": ["Олег"]})
    for _ in range(2):
        pipe._name_speakers(call, cfg, "…")
    assert len(hints) == 1 and "Олег" in hints[0]
    assert call.meta["speaker_suggestions"] == {"S2": "Олег"} and call.speaker_names()["S2"] == "Спикер 2"


def test_calendar_problems_do_not_stop_processing(pipe, cfg, monkeypatch):
    call = new_call(source="recording")
    cfg["calendar_urls"] = "https://host/a.ics"

    def broken(*_a):
        raise ValueError("плохой календарь")
    monkeypatch.setattr(calendar_ics, "find_meeting", broken)
    pipe._match_calendar(call, cfg)
    assert "calendar_key" not in call.meta  # попробуем ещё раз
    monkeypatch.setattr(calendar_ics, "find_meeting", lambda *a: None)
    pipe._match_calendar(call, cfg)
    monkeypatch.setattr(calendar_ics, "find_meeting", broken)
    pipe._match_calendar(call, cfg)  # в этих календарях уже искали
    assert call.meta["calendar"] == {}


def test_import_of_broken_file(pipe, wait, tmp_path):
    src = tmp_path / "a.txt"
    src.write_text("не звук", encoding="utf-8")
    call = new_call()
    assert "ffmpeg не смог прочитать файл" in run(pipe, wait, call, ["import", "transcribe"], src)[-2]
    assert call.tracks() == {}
