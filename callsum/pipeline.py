"""Фоновая очередь обработки: импорт → распознавание → говорящие → саммари."""

import hashlib
import re
import threading
import traceback
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

from PySide6.QtCore import QObject, Signal

from . import (
    audio, calendar_ics, config, live, llm, osdeps, sections, speakers, storage, summarize, templates, transcribe, voices,
)
from .storage import Call

_DEFAULT_SPEAKER = re.compile(r"^(я|собеседник|спикер\s+\d+)$", re.IGNORECASE)
_WORD_RE = re.compile(r"[а-яёa-z0-9]{4,}", re.IGNORECASE)
_OPEN_Q_HEADINGS = ("открытые вопросы", "open questions", "вопросы")


class Pipeline(QObject):
    # call_id, текст, доля 0..1 (или -1, если прогресс неизвестен)
    status = Signal(str, str, float)
    summary_chunk = Signal(str, str)
    # call_id, этап
    stage_done = Signal(str, str)
    # call_id, этап, сообщение
    failed = Signal(str, str, str)
    idle = Signal()

    # Через сколько секунд простоя выгрузить модель Whisper из RAM (чтобы приложение в трее не держало 3+ ГБ)
    IDLE_UNLOAD_SECONDS = 60.0

    def __init__(self, get_config: Callable[[], dict]):
        super().__init__()
        self._get_config = get_config
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._queue: deque[tuple[Call, list[str], Path | None]] = deque()
        self._cancel: set[str] = set()
        self._pending: set[str] = set()
        self._unload_timer: threading.Timer | None = None
        self.current: str | None = None
        threading.Thread(target=self._loop, daemon=True).start()

    def is_busy(self, call_id: str | None = None) -> bool:
        with self._lock:
            if call_id is None:
                return bool(self._pending)
            return call_id in self._pending

    def is_cancelling(self, call_id: str) -> bool:
        with self._lock:
            return call_id in self._cancel

    def _cancel_unload_locked(self) -> None:
        if self._unload_timer is not None:
            self._unload_timer.cancel()
            self._unload_timer = None

    def _schedule_unload_locked(self) -> None:
        self._cancel_unload_locked()
        if self.IDLE_UNLOAD_SECONDS <= 0:
            return
        timer = threading.Timer(self.IDLE_UNLOAD_SECONDS, self._unload_if_idle)
        timer.daemon = True
        timer.start()
        self._unload_timer = timer

    def _unload_if_idle(self) -> None:
        with self._lock:
            if self._pending:
                return
            self._unload_timer = None
        transcribe.unload_model()

    def enqueue(self, call: Call, stages: list[str], src: Path | None = None):
        with self._cond:
            self._cancel_unload_locked()
            self._cancel.discard(call.id)
            self._pending.add(call.id)
            call.save(status="queued", error="", failed_stage="")
            self._queue.append((call, stages, src))
            self._cond.notify()

    def cancel(self, call_id: str):
        removed: Call | None = None
        became_idle = False
        with self._lock:
            if call_id not in self._pending:
                return
            if call_id != self.current:
                # Запись ещё ждёт в очереди — снимаем сразу, не дожидаясь окончания текущей
                kept: deque[tuple[Call, list[str], Path | None]] = deque()
                for item in self._queue:
                    if item[0].id == call_id and removed is None:
                        removed = item[0]
                    else:
                        kept.append(item)
                self._queue = kept
                if removed is not None:
                    self._pending.discard(call_id)
                    self._cancel.discard(call_id)
                    became_idle = not self._pending
                    if became_idle:
                        self._schedule_unload_locked()
            if removed is None:
                self._cancel.add(call_id)
        if removed is not None:
            self._restore_status(removed)
            self.failed.emit(call_id, "", "Отменено.")
            if became_idle:
                self.idle.emit()

    def _loop(self):
        while True:
            with self._cond:
                while not self._queue:
                    self._cond.wait()
                self._cancel_unload_locked()
                call, stages, src = self._queue.popleft()
                self.current = call.id
            cancelled = lambda cid=call.id: self.is_cancelling(cid)  # noqa: E731
            stage = ""
            # Кэш декодированных PCM-дорожек на время одного прогона (чтобы не гонять ffmpeg 4 раза)
            self._job_pcm: dict[tuple[str, bool], object] = {}
            # Последний сигнал отправляем, только когда запись уже не числится в обработке: окно может
            # принять сигнал раньше, чем этот поток дойдёт до следующей строки, и тогда баннер
            # «идёт обработка» с кнопкой «Отменить» так и остался бы на экране.
            final = None
            try:
                for i, stage in enumerate(stages):
                    if cancelled():
                        raise transcribe.Cancelled()
                    getattr(self, f"_do_{stage}")(call, src, cancelled)
                    if i < len(stages) - 1:
                        self.stage_done.emit(call.id, stage)
                    else:
                        final = (self.stage_done, (call.id, stage))
            except (transcribe.Cancelled, speakers.Cancelled):
                self._restore_status(call)
                final = (self.failed, (call.id, stage, "Отменено."))
            except Exception as e:  # noqa: BLE001 — показываем пользователю любую ошибку
                if cancelled():
                    self._restore_status(call)
                    final = (self.failed, (call.id, stage, "Отменено."))
                else:
                    traceback.print_exc()
                    msg = str(e) or e.__class__.__name__
                    call.save(status="error", error=msg, failed_stage=stage)
                    final = (self.failed, (call.id, stage, msg))
            finally:
                self._job_pcm.clear()
                osdeps.trim_memory()
                with self._lock:
                    self._pending.discard(call.id)
                    self._cancel.discard(call.id)
                    self.current = None
                    became_idle = not self._pending
                    if became_idle:
                        self._schedule_unload_locked()
            if final:
                final[0].emit(*final[1])
            if became_idle:
                self.idle.emit()

    @staticmethod
    def _restore_status(call: Call):
        if call.summary():
            call.save(status="done", error="", failed_stage="")
        elif call.has_transcript():
            call.save(status="transcribed", error="", failed_stage="")
        else:
            call.save(status="recorded", error="", failed_stage="")

    def _emit(self, call: Call, text: str, frac: float | None):
        if not self.is_cancelling(call.id):
            self.status.emit(call.id, text, -1.0 if frac is None else frac)

    # этапы

    def _do_import(self, call: Call, src: Path | None, cancelled):
        assert src is not None
        call.save(status="importing")
        self._emit(call, f"Извлечение звука из «{src.name}»…", None)
        dst = call.path / "audio.ogg"
        audio.extract_audio(src, dst, cancelled=cancelled, on_cancel=transcribe.Cancelled)
        call.save(duration=audio.probe_duration(dst), original_file=str(src))

    def _do_transcribe(self, call: Call, _src, cancelled):
        cfg = self._get_config()
        tracks = call.tracks()
        if not tracks:
            raise RuntimeError("У этого созвона нет аудиозаписи.")
        call.save(status="transcribing")
        self._match_calendar(call, cfg)

        denoise = bool(cfg.get("denoise"))
        need_playback = len(tracks) > 1 and call.playback_path() is None
        playback_pool = ThreadPoolExecutor(max_workers=1) if need_playback else None
        playback_fut = None
        if playback_pool is not None:
            playback_fut = playback_pool.submit(
                audio.make_playback, tracks, call.path / "playback.ogg", cancelled, transcribe.Cancelled,
            )

        try:
            self._emit(call, "Подготовка звука" + (" и шумоподавление…" if denoise else "…"), None)
            decoded_tracks = transcribe.decode_tracks(tracks, denoise=denoise, cancelled=cancelled)
            for k, pcm in decoded_tracks.items():
                self._job_pcm[(k, denoise)] = pcm
            if cancelled():
                raise transcribe.Cancelled()

            live_cached = live.load_live_cache(call.path)
            if live_cached is not None:
                prefix_words, live_until = live_cached
                active = [a for a in decoded_tracks.values() if a.size > transcribe.SAMPLE_RATE // 2]
                if not active:
                    raise RuntimeError("В записи нет звука.")
                mixed = transcribe.mix(active)
                total_sec = mixed.size / transcribe.SAMPLE_RATE
                if live_until < total_sec - 2.0:
                    tail_start = max(0.0, live_until - 1.5)
                    tail_pcm = mixed[int(tail_start * transcribe.SAMPLE_RATE):]
                    tail_words = transcribe.transcribe_pcm(
                        tail_pcm,
                        model_name=cfg["whisper_model"],
                        language=cfg["language"],
                        on_status=lambda text, frac: self._emit(call, text, frac),
                        cancelled=cancelled,
                        vocabulary=config.vocabulary_terms(cfg),
                        device=cfg.get("whisper_device", "auto"),
                        time_offset=tail_start,
                        stt_cfg=cfg,
                    )
                    words = live.merge_words(prefix_words, tail_words, live_until)
                else:
                    words = prefix_words
            else:
                words = transcribe.transcribe(
                    tracks,
                    model_name=cfg["whisper_model"],
                    language=cfg["language"],
                    on_status=lambda text, frac: self._emit(call, text, frac),
                    cancelled=cancelled,
                    vocabulary=config.vocabulary_terms(cfg),
                    device=cfg.get("whisper_device", "auto"),
                    denoise=denoise,
                    decoded_tracks=decoded_tracks,
                    stt_cfg=cfg,
                )
            if cancelled():
                raise transcribe.Cancelled()
            call.save(whisper_device=transcribe.device_used)
            if playback_fut is not None:
                if not playback_fut.done():
                    self._emit(call, "Подготовка записи для прослушивания…", None)
                playback_fut.result()
        finally:
            if playback_pool is not None:
                playback_pool.shutdown(wait=False)

        if cancelled():
            raise transcribe.Cancelled()
        if not words:
            raise RuntimeError("Речь в записи не найдена. Проверьте, что звук действительно записался.")
        call.write_words(words)
        live.clear_live_cache(call.path)
        # транскрипт без разметки появляется сразу, говорящих расставит следующий этап
        call.write_paragraphs(speakers.build_paragraphs(words, [None] * len(words)), reset_names=True)
        call.save(status="transcribed")

    def _do_speakers(self, call: Call, _src, cancelled):
        cfg = self._get_config()
        tracks = call.tracks()
        words = call.words()
        if not words:
            return
        call.save(status="diarizing")
        # запись созвона: «Я» — по дорожке микрофона, собеседники — по голосу на своей дорожке
        me_by_track = "mic" in tracks and "system" in tracks
        source_key = "system" if me_by_track else next(iter(tracks), None)
        source = tracks.get(source_key) if source_key else None
        turns = None
        models = None
        audio_data = None
        if source is not None and (cfg["diarize"] or me_by_track):
            audio_data = self._job_pcm.get((source_key, False))
            if audio_data is None:
                self._emit(call, "Подготовка звука…", None)
                audio_data = transcribe.decode(source, cancelled=cancelled)
                self._job_pcm[(source_key, False)] = audio_data
            if cancelled():
                raise speakers.Cancelled()
            if cfg["diarize"]:
                models = speakers.ensure_models(lambda text, frac: self._emit(call, text, frac), cancelled=cancelled)
                if cancelled():
                    raise speakers.Cancelled()
                wanted = int(call.meta.get("num_speakers") or 0)
                if me_by_track and wanted == 1:
                    # 1-на-1: один собеседник на отдельной дорожке — кластеризация не нужна
                    self._emit(call, "Разметка речи собеседника…", None)
                    turns = speakers.activity_turns(audio_data)
                else:
                    label = "Определение говорящих по голосу…"
                    self._emit(call, label, 0.0)
                    turns = speakers.diarize(
                        audio_data, wanted,
                        lambda frac: self._emit(call, label, frac), cancelled, models,
                    )
                    if not wanted:
                        # один человек нередко распадается на нескольких «спикеров» — склеиваем похожие голоса;
                        # если в календаре известен список приглашённых, больше их спикеров быть не должно
                        if cancelled():
                            raise speakers.Cancelled()
                        self._emit(call, "Объединение похожих голосов…", None)
                        invited = len((call.meta.get("calendar") or {}).get("attendees") or [])
                        turns = speakers.merge_clusters(turns, audio_data, models,
                                                        max_speakers=max(0, invited - 1) if me_by_track else invited,
                                                        cancelled=cancelled)
            else:
                turns = speakers.activity_turns(audio_data)
        if cancelled():
            raise speakers.Cancelled()
        labels = speakers.label_words(words, turns, me_by_track) if turns is not None else [None] * len(words)
        paragraphs = speakers.build_paragraphs(words, labels)
        call.write_paragraphs(paragraphs, reset_names=True)
        if cfg["diarize"] and source is not None and models is not None and audio_data is not None:
            self._recognize_voices(call, cfg, paragraphs, tracks, me_by_track, audio_data, models, cancelled)
        call.save(status="transcribed")

    def _recognize_voices(self, call: Call, cfg: dict, paragraphs, tracks, me_by_track, source_audio, models,
                          cancelled=lambda: False):
        """Считает «отпечатки» голосов и подписывает тех, кого уже знаем."""
        if cancelled():
            raise speakers.Cancelled()
        self._emit(call, "Сравнение голосов с запомненными…", None)
        mic_audio = None
        if me_by_track:
            mic_audio = self._job_pcm.get(("mic", False))
            if mic_audio is None:
                mic_audio = transcribe.decode(tracks["mic"], cancelled=cancelled)
                self._job_pcm[("mic", False)] = mic_audio

        def audio_for(sid):
            return mic_audio if sid == speakers.ME else source_audio

        embs = speakers.voice_embeddings(paragraphs, audio_for, models, cancelled=cancelled)
        call.write_voice_embeddings(embs)
        if not cfg.get("remember_voices", True):
            return
        if me_by_track and speakers.ME in embs and not call.meta.get("own_voice_saved"):
            # свой голос в записи с микрофона известен точно — пополняем профиль «Я» (один раз на созвон)
            voices.remember(voices.OWN_VOICE, embs[speakers.ME])
            call.save(own_voice_saved=True)
        remote = {sid: e for sid, e in embs.items() if sid != speakers.ME}
        # на дорожке собеседников вашего голоса нет — не даём спутать собеседника с вами
        exclude = {voices.OWN_VOICE} if me_by_track else set()
        by_name: dict[str, list[str]] = {}
        for sid, (name, _sim) in voices.match_all(remote, exclude).items():
            by_name.setdefault(name, []).append(sid)
        talk = speakers.talk_time(paragraphs)
        for name, sids in by_name.items():
            keep = max(sids, key=lambda s: talk.get(s, 0.0))
            # несколько говорящих узнаны как один человек — это он, разбитый на части;
            # склеиваем только тех, кто похож и друг на друга, остальных не трогаем
            same = [s for s in sids if s != keep and voices.similarity(remote[s], remote[keep]) >= 0.5]
            if same:
                call.merge_speakers(same, keep)
            call.rename_speaker(keep, name, auto=True, source="voice")

    def _match_calendar(self, call: Call, cfg: dict):
        """Ищем в календаре встречу, во время которой шла запись: её название и участники."""
        sources = calendar_ics.urls(cfg)
        if call.meta.get("source") != "recording" or not sources:
            return
        key = hashlib.sha1("\n".join(sources).encode()).hexdigest()[:12]
        if call.meta.get("calendar_key") == key:
            return  # уже искали в этих календарях
        try:
            event = calendar_ics.find_meeting(cfg, call.created, call.duration)
        except Exception:  # noqa: BLE001 — календарь необязателен, его ошибки не должны мешать обработке
            traceback.print_exc()
            return
        call.save(calendar=calendar_ics.describe(event) if event else {}, calendar_key=key)
        if event and not call.meta.get("title_manual"):
            call.save(title=event.title[:120], title_source="calendar")

    @staticmethod
    def _bookmarks_note(call: Call) -> str:
        marks = call.bookmarks()
        if not marks:
            return ""
        items = ", ".join(f"[{transcribe._ts(b['t'])}]" + (f" («{b['note']}»)" if b.get("note") else "")
                          for b in marks)
        return ("Во время созвона пользователь отметил важные моменты: " + items + ". После раздела «Кратко» "
                "добавь раздел «## Отмеченные моменты»: для каждой отметки — её таймкод и что обсуждалось "
                "в этот момент (отметку обычно ставят через несколько секунд после важной фразы).")

    @staticmethod
    def _prev_call_note(call: Call, cfg: dict) -> str:
        """Открытые задачи и вопросы с недавнего похожего созвона — для преемственности в саммари."""
        if not cfg.get("summary_context_prev", True):
            return ""
        cal_title = ((call.meta.get("calendar") or {}).get("title") or "").strip().lower()
        my_people = {p.lower() for p in call.participants() if not _DEFAULT_SPEAKER.match(p)}
        my_words = {w.lower() for w in _WORD_RE.findall(call.title)}
        border = call.created - timedelta(days=14)

        best: Call | None = None
        best_score = 0
        for other in storage.list_calls():
            if other.id == call.id or other.created >= call.created or other.created < border:
                continue
            if not other.summary():
                continue
            score = 0
            other_cal = ((other.meta.get("calendar") or {}).get("title") or "").strip().lower()
            if cal_title and other_cal and cal_title == other_cal:
                score += 10
            other_people = {p.lower() for p in other.participants() if not _DEFAULT_SPEAKER.match(p)}
            shared_people = my_people & other_people
            if shared_people:
                score += 3 * len(shared_people)
            other_words = {w.lower() for w in _WORD_RE.findall(other.title)}
            if len(my_words & other_words) >= 2:
                score += 2
            if score > best_score:
                best_score = score
                best = other
        if best is None:
            return ""
        open_tasks = [t.text for t in best.tasks() if not t.done][:8]
        open_q = sections.section(best.summary(), _OPEN_Q_HEADINGS)
        if open_q.strip() in ("", "—", "-"):
            open_q = ""
        if not open_tasks and not open_q:
            return ""
        parts = [f"Контекст прошлого похожего созвона «{best.title}» ({best.created:%d.%m}):"]
        if open_tasks:
            parts.append("Открытые задачи: " + "; ".join(open_tasks) + ".")
        if open_q:
            parts.append("Открытые вопросы: " + " ".join(open_q.splitlines())[:400])
        parts.append("Если сегодня к ним возвращались — коротко отметь статус (закрыто / в работе / перенесено). "
                     "Если их сегодня не упоминали, не добавляй их в задачи этого созвона.")
        return " ".join(parts)[:1400]

    def _name_speakers(self, call: Call, cfg: dict, transcript: str, cancelled=lambda: False):
        """Просит модель узнать имена участников из разговора; уверенные — сразу подставляет."""
        names = call.speaker_names()
        defaults = speakers.default_names(list(names))
        unnamed = [sid for sid in names if sid.startswith("S") and names[sid] == defaults[sid]]
        if not unnamed or call.meta.get("names_checked"):
            return
        self._emit(call, f"{llm.who(cfg)} определяет имена участников…", None)
        invited = (call.meta.get("calendar") or {}).get("attendees") or []
        hint = ("По приглашению из календаря на встрече были: " + ", ".join(invited) + ". Если по разговору "
                "видно, кто из них говорит под меткой, используй это имя.") if invited else ""
        try:
            found = summarize.identify_speakers(
                cfg, transcript, [defaults[sid] for sid in unnamed],
                vocabulary=config.vocabulary_terms(cfg), hint=hint, cancelled=cancelled,
            )
        except llm.LLMError:
            return  # без имён саммари всё равно получится
        by_label = {defaults[sid]: sid for sid in unnamed}
        suggestions = dict(call.meta.get("speaker_suggestions") or {})
        for label, (name, confident) in found.items():
            sid = by_label[label]
            if confident:
                call.rename_speaker(sid, name, auto=True, source="claude")
            else:
                suggestions[sid] = name
        call.save(speaker_suggestions=suggestions, names_checked=True)

    def _do_summarize(self, call: Call, _src, cancelled):
        cfg = self._get_config()
        if not call.paragraphs():
            raise RuntimeError("Транскрипт пустой — сначала распознайте запись.")
        call.save(status="summarizing")
        self._match_calendar(call, cfg)
        transcript = call.label_transcript()
        self._name_speakers(call, cfg, transcript, cancelled)
        if cancelled():
            raise transcribe.Cancelled()

        names = call.speaker_names()
        defaults = speakers.default_names(list(names))
        known = [f"{defaults[sid]} — {names[sid]}" for sid in names if names[sid] != defaults[sid]]
        names_note = ("Имена участников (метка в транскрипте — имя): " + "; ".join(known) + ". "
                      "В саммари называй людей по именам.") if known else ""

        choice = call.meta.get("template_choice") or cfg.get("summary_template") or templates.AUTO
        self._emit(call, f"{llm.who(cfg)} пишет саммари…", None)
        text = summarize.summarize(
            cfg, transcript,
            instructions=templates.instructions(choice, cfg["summary_prompt"], call.created),
            on_text=lambda chunk: self.summary_chunk.emit(call.id, chunk),
            cancelled=cancelled,
            notes=[
                names_note,
                calendar_ics.note(call.meta.get("calendar") or {}),
                self._bookmarks_note(call),
                self._prev_call_note(call, cfg),
            ],
            vocabulary=config.vocabulary_terms(cfg),
        )
        text, used = templates.split_marker(text)
        call.write_summary(text)
        call.save(status="done", summary_model=cfg["claude_model"] if llm.backend(cfg) == "claude" else "",
                  summary_label=llm.model_label(cfg), template=used if choice == templates.AUTO else choice)
        from . import export

        export.auto_obsidian(call, cfg)
