"""Фоновое распознавание прямо во время записи и сводка «Что я пропустил?»."""

import json
import os
import threading
from collections.abc import Callable
from pathlib import Path

import numpy as np

from . import audio, config, llm, transcribe

CHUNK_SECONDS = 45.0     # размер порции для фонового распознавания
TAIL_MARGIN = 4.0        # не читаем самые последние секунды, пока ffmpeg ещё не сбросил Ogg-страницу
CATCH_UP_SECONDS = 180.0  # окно для «Что я пропустил?» — последние 3 минуты
LIVE_FILE = "live_words.json"

CATCH_UP_SYSTEM = """\
Пользователь находится на рабочем созвоне и отвлёкся на пару минут.
Тебе дан черновой транскрипт последних минут разговора (без точного разделения по спикерам).
Дай очень короткую и полезную выжимку на русском в формате Markdown:
- 3–5 коротких пунктов: о чём говорили прямо сейчас;
- если прозвучали решения, вопросы или к кому-то обратились с задачей — выдели это отдельно.
Без воды и вступлений, только суть.\
"""


def _read_track_window(parts: list[Path], start_sec: float, duration_sec: float,
                       denoise: bool, cancelled: Callable[[], bool],
                       closed_durations: dict[Path, float]) -> np.ndarray:
    """Читает окно [start_sec, start_sec + duration_sec] из списка сегментов дорожки (seg0, seg1…)."""
    existing = [p for p in parts if p.exists() and p.stat().st_size > 0]
    if not existing or duration_sec <= 0.5:
        return np.zeros(0, dtype=np.float32)
    if len(existing) == 1:
        try:
            return transcribe.decode(
                existing[0], denoise=denoise, cancelled=cancelled,
                start_sec=start_sec, duration_sec=duration_sec,
            )
        except RuntimeError:
            return np.zeros(0, dtype=np.float32)

    pieces: list[np.ndarray] = []
    cursor = 0.0
    want_end = start_sec + duration_sec
    last_idx = len(existing) - 1
    for i, path in enumerate(existing):
        if cancelled():
            raise transcribe.Cancelled()
        if i < last_idx:
            dur = closed_durations.get(path)
            if dur is None:
                dur = audio.probe_duration(path)
                closed_durations[path] = dur
        else:
            dur = float("inf")
        seg_end = cursor + dur
        if seg_end > start_sec and cursor < want_end:
            local_start = max(0.0, start_sec - cursor)
            local_dur = min(dur - local_start, want_end - (cursor + local_start))
            try:
                pcm = transcribe.decode(
                    path, denoise=denoise, cancelled=cancelled,
                    start_sec=local_start, duration_sec=local_dur if local_dur < 1e9 else None,
                )
                if pcm.size:
                    pieces.append(pcm)
            except RuntimeError:
                pass
        cursor = seg_end
        if cursor >= want_end:
            break
    return np.concatenate(pieces) if pieces else np.zeros(0, dtype=np.float32)


def read_live_mix(segments: dict[str, list[Path]], start_sec: float, duration_sec: float,
                  denoise: bool = False, cancelled: Callable[[], bool] = lambda: False,
                  closed_durations: dict[Path, float] | None = None) -> np.ndarray:
    """Смешивает окно [start_sec, start_sec + duration_sec] из всех активных дорожек записи."""
    cache = closed_durations if closed_durations is not None else {}
    tracks = []
    for parts in segments.values():
        pcm = _read_track_window(list(parts), start_sec, duration_sec, denoise, cancelled, cache)
        if pcm.size > transcribe.SAMPLE_RATE // 2:
            tracks.append(pcm)
    return transcribe.mix(tracks) if tracks else np.zeros(0, dtype=np.float32)


def merge_words(prefix: list[dict], tail: list[dict], seam_sec: float) -> list[dict]:
    """Стыкует предварительно распознанные слова с хвостом без дублей на границе."""
    kept = [w for w in prefix if float(w["e"]) <= seam_sec + 0.15]
    cutoff = kept[-1]["e"] - 0.1 if kept else -1.0
    extra = [w for w in tail if float(w["s"]) >= cutoff]
    return kept + extra


def save_live_cache(call_dir: Path, words: list[dict], until: float) -> None:
    if not words or until < 15.0:
        return
    tmp = call_dir / f"{LIVE_FILE}.tmp"
    tmp.write_text(json.dumps({"until": round(until, 2), "words": words}, ensure_ascii=False), encoding="utf-8")
    tmp.replace(call_dir / LIVE_FILE)


def load_live_cache(call_dir: Path) -> tuple[list[dict], float] | None:
    path = call_dir / LIVE_FILE
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        words = data.get("words") or []
        until = float(data.get("until") or 0.0)
        return (words, until) if words and until > 0 else None
    except (OSError, ValueError, TypeError):
        return None


def clear_live_cache(call_dir: Path) -> None:
    (call_dir / LIVE_FILE).unlink(missing_ok=True)


class LiveTranscriber:
    """Распознаёт созвон кусками в фоне, пока идёт запись.

    После остановки записи остаётся распознать только последние несколько секунд вместо всего часа.
    """

    def __init__(self, recorder: audio.Recorder, get_config: Callable[[], dict],
                 on_progress: Callable[[float, int], None] | None = None):
        self._recorder = recorder
        self._get_config = get_config
        self._on_progress = on_progress
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._words: list[dict] = []
        self._done_until = 0.0
        self._closed_durations: dict[Path, float] = {}
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> tuple[list[dict], float]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
        return self.snapshot()

    def snapshot(self) -> tuple[list[dict], float]:
        with self._lock:
            return list(self._words), self._done_until

    def _loop(self) -> None:
        # Оставляем запас ядер под сам звонок (Discord/Zoom/Chrome), чтобы звук не заикался
        bg_threads = max(1, (os.cpu_count() or 4) // 3)
        while not self._stop.wait(4.0):
            rec = self._recorder
            if rec.paused:
                continue
            target = rec.elapsed - TAIL_MARGIN
            if target - self._done_until < CHUNK_SECONDS:
                continue
            start_sec = self._done_until
            dur = target - start_sec
            cfg = self._get_config()
            segs = {k: list(v) for k, v in rec.segments.items()}
            try:
                pcm = read_live_mix(
                    segs, start_sec, dur, denoise=bool(cfg.get("denoise")),
                    cancelled=self._stop.is_set, closed_durations=self._closed_durations,
                )
                if pcm.size < transcribe.SAMPLE_RATE:
                    with self._lock:
                        self._done_until = target
                    continue
                words = transcribe.transcribe_pcm(
                    pcm,
                    model_name=cfg["whisper_model"],
                    language=cfg["language"],
                    on_status=lambda _t, _f: None,
                    cancelled=self._stop.is_set,
                    vocabulary=config.vocabulary_terms(cfg),
                    device=cfg.get("whisper_device", "auto"),
                    time_offset=start_sec,
                    cpu_threads=bg_threads,
                    stt_cfg=cfg,
                )
                with self._lock:
                    self._words.extend(words)
                    self._done_until = target
                    total_words = len(self._words)
                if self._on_progress:
                    self._on_progress(target, total_words)
            except transcribe.Cancelled:
                return
            except Exception:  # noqa: BLE001 — фоновый поток не должен ронять запись
                continue


def catch_up(
    recorder: audio.Recorder,
    cfg: dict,
    live_transcriber: LiveTranscriber | None,
    on_status: Callable[[str], None],
    on_text: Callable[[str], None],
    cancelled: Callable[[], bool] = lambda: False,
    window_sec: float = CATCH_UP_SECONDS,
) -> str:
    """Сводка последних минут текущего созвона («Что я пропустил?»)."""
    if not llm.ready(cfg):
        raise llm.LLMError(f"Чтобы сделать сводку, {llm.not_ready_text(cfg)}.")
    elapsed = max(0.0, recorder.elapsed - 1.5)
    if elapsed < 5.0:
        return "Запись только началась — пока нечего пересказывать."
    start_sec = max(0.0, elapsed - window_sec)
    words: list[dict] = []
    covered_until = start_sec

    if live_transcriber is not None:
        snap_words, snap_until = live_transcriber.snapshot()
        if snap_until > start_sec:
            words = [w for w in snap_words if float(w["e"]) >= start_sec]
            covered_until = min(elapsed, snap_until)

    if elapsed - covered_until >= 6.0:
        on_status("Распознаю последние минуты…")
        segs = {k: list(v) for k, v in recorder.segments.items()}
        pcm = read_live_mix(segs, covered_until, elapsed - covered_until,
                            denoise=bool(cfg.get("denoise")), cancelled=cancelled)
        if pcm.size >= transcribe.SAMPLE_RATE:
            tail_words = transcribe.transcribe_pcm(
                pcm,
                model_name=cfg["whisper_model"],
                language=cfg["language"],
                on_status=lambda _t, _f: None,
                cancelled=cancelled,
                vocabulary=config.vocabulary_terms(cfg),
                device=cfg.get("whisper_device", "auto"),
                time_offset=covered_until,
                cpu_threads=max(1, (os.cpu_count() or 4) // 2),
                stt_cfg=cfg,
            )
            words = merge_words(words, tail_words, covered_until)

    text = "".join(w["w"] for w in words).strip()
    if len(text) < 15:
        return "За последние пару минут речи почти не было."
    on_status(f"{llm.who(cfg)} собирает сводку…")
    vocab = config.vocabulary_terms(cfg)
    note = ("Словарь терминов и имён: " + ", ".join(vocab) + ".\n\n") if vocab else ""
    prompt = f"{note}<transcript>\n{text}\n</transcript>\n\nКратко перескажи, что обсуждали в эти последние минуты."
    result, _truncated = llm.stream(
        cfg, CATCH_UP_SYSTEM, [{"role": "user", "content": prompt}],
        on_text=on_text, cancelled=cancelled, max_tokens=2048,
    )
    return result
