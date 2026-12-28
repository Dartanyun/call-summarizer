"""Распознавание речи: локально (faster-whisper или GigaAM) либо в облаке (Groq / OpenAI Whisper API)."""

import os
import sys
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from . import gigaam, osdeps, speakers

SAMPLE_RATE = 16000
CLOUD_CHUNK_SECONDS = 900  # 15 минут в Opus 32k ≈ 3.6 МБ — с большим запасом ниже лимита 25 МБ

GROQ_STT_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_STT_MODEL = "whisper-large-v3-turbo"
OPENAI_STT_URL = "https://api.openai.com/v1/audio/transcriptions"
OPENAI_STT_MODEL = "whisper-1"

_model = None
_model_key = None
_model_lock = threading.Lock()
device_used = ""  # где работает модель: "cpu", "cuda", "groq" или "cloud"


class Cancelled(Exception):
    pass


def cuda_available() -> bool:
    try:
        import ctranslate2

        return ctranslate2.get_cuda_device_count() > 0
    except (ImportError, RuntimeError, OSError):
        return False


def model_cached(name: str) -> bool:
    """Модель уже скачана в кэш Hugging Face — тогда её можно грузить без интернета."""
    from faster_whisper.utils import download_model

    try:
        download_model(name, local_files_only=True)
        return True
    except (OSError, ValueError):
        return False


def unload_model() -> None:
    """Выгружает модель распознавания из оперативной памяти и возвращает страницы системе."""
    global _model, _model_key
    had_gigaam = gigaam.loaded()
    gigaam.unload()
    with _model_lock:
        if _model is None and _model_key is None and not had_gigaam:
            return
        _model = None
        _model_key = None
    vad_mod = sys.modules.get("faster_whisper.vad")
    if vad_mod is not None and hasattr(vad_mod, "get_vad_model"):
        cache_clear = getattr(vad_mod.get_vad_model, "cache_clear", None)
        if callable(cache_clear):
            cache_clear()
    osdeps.trim_memory()


def _load_model(name: str, device: str = "auto", local: bool = False, cpu_threads: int | None = None):
    """device: auto — видеокарта NVIDIA, если она есть и для неё стоят библиотеки CUDA, иначе процессор.
    local: модель уже в кэше — не спрашиваем Hugging Face о новой версии."""
    global _model, _model_key, device_used
    want = "cuda" if device == "cuda" or (device == "auto" and cuda_available()) else "cpu"
    threads = cpu_threads or max(1, (os.cpu_count() or 4) - 2)
    key = (name, want, threads if want == "cpu" else 0)
    with _model_lock:
        if _model_key != key:
            from faster_whisper import WhisperModel

            _model = None  # освобождаем память от предыдущей модели
            osdeps.trim_memory()
            if want == "cuda":
                osdeps.load_cuda_libs()
                try:
                    model = WhisperModel(name, device="cuda", compute_type="float16", local_files_only=local)
                    # библиотеки CUDA (cuBLAS, cuDNN) подгружаются только при работе — проверяем сразу
                    list(model.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32), language="ru")[0])
                    _model, _model_key, device_used = model, key, "cuda"
                    return _model
                except (RuntimeError, OSError, ValueError) as e:
                    if device == "cuda":
                        raise RuntimeError(
                            "Не получилось распознавать на видеокарте: нет драйвера NVIDIA или библиотек CUDA "
                            "(cuBLAS 12, cuDNN 9). Выберите в настройках «Процессор» или см. справку → «Видеокарта».") from e
                    want = "cpu"
                    key = (name, want, threads)
            _model = WhisperModel(name, device="cpu", compute_type="int8", cpu_threads=threads, local_files_only=local)
            _model_key, device_used = key, "cpu"
        return _model


# Шумоподавление: срезаем гул ниже 80 Гц и убираем постоянный шум (вентилятор, улица).
# Длительность не меняется, так что таймкоды остаются точными.
DENOISE_FILTER = "highpass=f=80,afftdn=nr=12:nf=-30:tn=1"


def decode(path: Path, denoise: bool = False, cancelled: Callable[[], bool] | None = None,
           start_sec: float | None = None, duration_sec: float | None = None) -> np.ndarray:
    # системный ffmpeg вместо PyAV: не зависим от несовместимых версий av
    cmd = [osdeps.ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin"]
    if start_sec is not None and start_sec > 0:
        cmd += ["-ss", f"{start_sec:.3f}"]
    if duration_sec is not None and duration_sec > 0:
        cmd += ["-t", f"{duration_sec:.3f}"]
    cmd += [
        "-i", str(path),
        *(["-af", DENOISE_FILTER] if denoise else []),
        "-f", "f32le", "-ac", "1", "-ar", str(SAMPLE_RATE), "pipe:1",
    ]
    r = osdeps.run_cancellable(cmd, cancelled=cancelled, on_cancel=Cancelled, capture_output=True)
    if r.returncode != 0:
        raise RuntimeError(f"Не удалось прочитать {path.name}: {r.stderr.decode(errors='replace').strip()}")
    return np.frombuffer(r.stdout, dtype=np.float32)


def decode_tracks(tracks: dict[str, Path], denoise: bool = False,
                  cancelled: Callable[[], bool] = lambda: False) -> dict[str, np.ndarray]:
    """Декодирует дорожки (параллельно, если их две) и возвращает {ключ: float32 PCM}."""
    if len(tracks) <= 1:
        out: dict[str, np.ndarray] = {}
        for k, p in tracks.items():
            if cancelled():
                raise Cancelled()
            out[k] = decode(p, denoise, cancelled=cancelled)
        return out
    with ThreadPoolExecutor(max_workers=len(tracks)) as pool:
        futs = {k: pool.submit(decode, p, denoise, cancelled) for k, p in tracks.items()}
        return {k: f.result() for k, f in futs.items()}


def mix(tracks: list[np.ndarray]) -> np.ndarray:
    n = max(len(t) for t in tracks)
    out = np.zeros(n, dtype=np.float32)
    for t in tracks:
        out[: len(t)] += t
    return np.clip(out, -1.0, 1.0)


def _encode_ogg_bytes(audio: np.ndarray, cancelled: Callable[[], bool] = lambda: False) -> bytes:
    """Кодирует float32 PCM (16 kHz моно) в компактный Ogg/Opus в памяти для облачного STT."""
    r = osdeps.run_cancellable(
        [osdeps.ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin",
         "-f", "f32le", "-ar", str(SAMPLE_RATE), "-ac", "1", "-i", "pipe:0",
         "-c:a", "libopus", "-b:a", "32k", "-application", "voip", "-f", "ogg", "pipe:1"],
        cancelled=cancelled,
        on_cancel=Cancelled,
        input=audio.astype(np.float32, copy=False).tobytes(),
        capture_output=True,
    )
    if r.returncode != 0:
        raise RuntimeError(f"Не удалось сжать звук для распознавания: {r.stderr.decode(errors='replace').strip()}")
    return r.stdout


def cloud_stt_endpoint(cfg: dict) -> tuple[str, str, str]:
    """Возвращает (url, model, api_key) для выбранного облачного STT."""
    backend = (cfg.get("stt_backend") or "local").strip()
    key = (cfg.get("stt_api_key") or "").strip()
    if backend == "groq":
        url = (cfg.get("stt_url") or GROQ_STT_URL).strip()
        model = (cfg.get("stt_model") or GROQ_STT_MODEL).strip()
        key = key or os.environ.get("GROQ_API_KEY", "")
    else:
        url = (cfg.get("stt_url") or OPENAI_STT_URL).strip()
        model = (cfg.get("stt_model") or OPENAI_STT_MODEL).strip()
        key = key or os.environ.get("OPENAI_API_KEY", "")
    return url, model, key


def check_cloud_stt(cfg: dict) -> str:
    """Проверяет ключ и доступность облачного STT (пробный запрос 1 с тишины)."""
    import httpx2

    url, model, key = cloud_stt_endpoint(cfg)
    if not key:
        raise RuntimeError("Укажите API-ключ.")
    ogg = _encode_ogg_bytes(np.zeros(SAMPLE_RATE, dtype=np.float32))
    try:
        with httpx2.Client(timeout=20) as client:
            r = client.post(
                url,
                headers={"Authorization": f"Bearer {key}"},
                data={"model": model, "response_format": "json"},
                files={"file": ("check.ogg", ogg, "audio/ogg")},
            )
    except httpx2.HTTPError as e:
        raise RuntimeError(f"Нет соединения: {e}") from e
    if r.status_code == 401:
        raise RuntimeError("API-ключ не подошёл (401).")
    if r.status_code >= 400:
        raise RuntimeError(f"Ошибка {r.status_code}: {r.text[:240]}")
    return f"Подключение работает ({model})."


def _transcribe_cloud(
    audio: np.ndarray,
    cfg: dict,
    language: str,
    on_status: Callable[[str, float | None], None],
    cancelled: Callable[[], bool],
    vocabulary: list[str],
    time_offset: float = 0.0,
) -> list[dict]:
    global device_used
    import httpx2

    url, model, key = cloud_stt_endpoint(cfg)
    if not key:
        raise RuntimeError("Не задан API-ключ для облачного распознавания речи (Настройки → Распознавание).")
    backend = cfg.get("stt_backend") or "openai"
    device_used = "groq" if backend == "groq" else "cloud"

    chunk_samples = CLOUD_CHUNK_SECONDS * SAMPLE_RATE
    total_samples = max(1, audio.size)
    prompt = ", ".join(vocabulary)[:300]
    words: list[dict] = []

    with httpx2.Client(timeout=180) as client:
        for offset in range(0, audio.size, chunk_samples):
            if cancelled():
                raise Cancelled()
            piece = audio[offset:offset + chunk_samples]
            if piece.size < SAMPLE_RATE // 2:
                continue
            chunk_t0 = time_offset + offset / SAMPLE_RATE
            on_status("Облачное распознавание речи…", min(0.95, offset / total_samples))
            ogg = _encode_ogg_bytes(piece, cancelled=cancelled)
            if cancelled():
                raise Cancelled()
            data: list[tuple[str, str]] = [
                ("model", model),
                ("response_format", "verbose_json"),
                ("timestamp_granularities[]", "word"),
            ]
            if language:
                data.append(("language", language))
            if prompt:
                data.append(("prompt", prompt))
            try:
                r = client.post(
                    url,
                    headers={"Authorization": f"Bearer {key}"},
                    data=data,
                    files={"file": ("audio.ogg", ogg, "audio/ogg")},
                )
            except httpx2.HTTPError as e:
                if cancelled():
                    raise Cancelled() from e
                raise RuntimeError(f"Ошибка облачного распознавания: {e}") from e
            if r.status_code == 401:
                raise RuntimeError("API-ключ облачного распознавания не подошёл (401).")
            if r.status_code >= 400:
                raise RuntimeError(f"Облачное распознавание вернуло ошибку {r.status_code}: {r.text[:300]}")
            payload = r.json()
            if payload.get("words"):
                for w in payload["words"]:
                    text = str(w.get("word") or "")
                    if not text.strip():
                        continue
                    s = chunk_t0 + float(w.get("start") or 0.0)
                    e = chunk_t0 + float(w.get("end") or s + 0.05)
                    words.append({
                        "s": round(s, 2),
                        "e": round(max(e, s + 0.05), 2),
                        "w": text if text.startswith(" ") else " " + text,
                    })
            elif payload.get("segments"):
                for seg in payload["segments"]:
                    text = str(seg.get("text") or "").strip()
                    if not text:
                        continue
                    s = chunk_t0 + float(seg.get("start") or 0.0)
                    e = chunk_t0 + float(seg.get("end") or s + 0.1)
                    words.append({"s": round(s, 2), "e": round(max(e, s + 0.05), 2), "w": " " + text})
            on_status("Облачное распознавание речи…", min(1.0, (offset + piece.size) / total_samples))
    return words


def _transcribe_gigaam(audio: np.ndarray, on_status: Callable[[str, float | None], None],
                       cancelled: Callable[[], bool], time_offset: float, cpu_threads: int | None) -> list[dict]:
    global device_used
    if _model is not None:
        unload_model()  # модель сменили в настройках — не держим в памяти обе
    try:
        words = gigaam.transcribe(audio, on_status, cancelled, time_offset, cpu_threads)
    except speakers.Cancelled as e:
        raise Cancelled() from e
    device_used = "cpu"
    return words


def transcribe_pcm(
    audio: np.ndarray,
    model_name: str,
    language: str,
    on_status: Callable[[str, float | None], None],
    cancelled: Callable[[], bool] = lambda: False,
    vocabulary: list[str] = (),
    device: str = "auto",
    time_offset: float = 0.0,
    cpu_threads: int | None = None,
    stt_cfg: dict | None = None,
) -> list[dict]:
    """Распознаёт уже декодированный float32 PCM (16 kHz моно) и сдвигает таймкоды на time_offset."""
    if stt_cfg and (stt_cfg.get("stt_backend") or "local") != "local":
        return _transcribe_cloud(audio, stt_cfg, language, on_status, cancelled, list(vocabulary), time_offset)
    if model_name == gigaam.MODEL_NAME:
        return _transcribe_gigaam(audio, on_status, cancelled, time_offset, cpu_threads)
    gigaam.unload()

    local = True
    if not _model_key or _model_key[0] != model_name:
        # «скачивается» пишем, только если модели правда нет в кэше: иначе это просто загрузка в память
        local = model_cached(model_name)
        on_status(f"Загрузка модели {model_name}…" if local else
                  f"Скачивание модели {model_name} (один раз, это может занять несколько минут)…", None)
    model = _load_model(model_name, device, local, cpu_threads=cpu_threads)
    if cancelled():
        raise Cancelled()

    kwargs = dict(
        language=language or None,
        beam_size=5,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 700},
        # без этого Whisper на длинных записях иногда зацикливается на одной фразе
        condition_on_previous_text=False,
        # таймкоды слов нужны, чтобы разделить речь по говорящим
        word_timestamps=True,
        # словарь пользователя: подсказка в каждом окне распознавания (длина подсказки ограничена)
        hotwords=", ".join(vocabulary)[:300] or None,
    )
    if device_used == "cuda":
        # На видеокарте батчевый пайплайн даёт 3–4× ускорение; на CPU он раздувает RAM почти без выигрыша
        from faster_whisper import BatchedInferencePipeline

        batched = BatchedInferencePipeline(model=model)
        kwargs.pop("vad_filter", None)
        kwargs.pop("condition_on_previous_text", None)
        segments, info = batched.transcribe(audio, batch_size=8, **kwargs)
    else:
        segments, info = model.transcribe(audio, **kwargs)

    total = info.duration or 1.0
    words: list[dict] = []
    for seg in segments:
        if cancelled():
            raise Cancelled()
        if seg.words:
            for w in seg.words:
                if w.word.strip():
                    s = time_offset + float(w.start)
                    e = time_offset + float(max(w.end, w.start + 0.05))
                    words.append({"s": round(s, 2), "e": round(e, 2), "w": w.word})
        elif seg.text.strip():
            s = time_offset + float(seg.start)
            e = time_offset + float(seg.end)
            words.append({"s": round(s, 2), "e": round(e, 2), "w": " " + seg.text.strip()})
        on_status("Распознавание речи…", min(1.0, seg.end / total))
    return words


def transcribe(
    tracks: dict[str, Path],
    model_name: str,
    language: str,
    on_status: Callable[[str, float | None], None],
    cancelled: Callable[[], bool] = lambda: False,
    vocabulary: list[str] = (),
    device: str = "auto",
    denoise: bool = False,
    decoded_tracks: dict[str, np.ndarray] | None = None,
    stt_cfg: dict | None = None,
) -> list[dict]:
    """Распознаёт созвон и возвращает слова с таймкодами: [{"s": начало, "e": конец, "w": " слово"}].

    tracks: {"mic": путь, "system": путь} для записи или {"audio": путь} для импорта.
    Дорожки смешиваются: так речь не задваивается, даже если микрофон слышит колонки.
    on_status(текст, доля 0..1 или None для неопределённого прогресса).
    """
    use_cloud = bool(stt_cfg and (stt_cfg.get("stt_backend") or "local") != "local")
    if not use_cloud and model_name != gigaam.MODEL_NAME and (not _model_key or _model_key[0] != model_name):
        local = model_cached(model_name)
        on_status(f"Загрузка модели {model_name}…" if local else
                  f"Скачивание модели {model_name} (один раз, это может занять несколько минут)…", None)
        _load_model(model_name, device, local)
        if cancelled():
            raise Cancelled()

    if decoded_tracks is None:
        on_status("Подготовка звука" + (" и шумоподавление…" if denoise else "…"), None)
        decoded_tracks = decode_tracks(tracks, denoise=denoise, cancelled=cancelled)
    if cancelled():
        raise Cancelled()
    decoded = [a for a in decoded_tracks.values() if a.size > SAMPLE_RATE // 2]
    if not decoded:
        raise RuntimeError("В записи нет звука.")
    audio = mix(decoded)
    return transcribe_pcm(
        audio, model_name=model_name, language=language, on_status=on_status,
        cancelled=cancelled, vocabulary=vocabulary, device=device, stt_cfg=stt_cfg,
    )


def _ts(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def format_transcript(paragraphs: list[dict], names: dict[str, str]) -> str:
    """Транскрипт текстом: «[00:01:23] Ира: …»."""
    lines = []
    for p in paragraphs:
        sid = p.get("speaker")
        who = f"{names.get(sid, sid)}: " if sid else ""
        lines.append(f"[{_ts(p['start'])}] {who}{p['text']}")
    return "\n\n".join(lines)
