"""Локальное распознавание моделью GigaAM-v4 (Сбер, MIT) через onnxruntime.

Русский и английский, пунктуация и заглавные буквы. Работает только на процессоре: модель сжата
до int8 и распознаёт в разы быстрее реального времени. Подсказок-словаря у модели нет.
"""

import os
import threading
import urllib.error
from collections.abc import Callable
from pathlib import Path

import numpy as np

from . import speakers

MODEL_NAME = "gigaam-v4"  # значение настройки whisper_model
SAMPLE_RATE = 16000

# ONNX-версия https://huggingface.co/ai-sage/GigaAM-v4; ревизия закреплена, файлы сверяются по SHA-256
_REPO = "https://huggingface.co/istupakov/gigaam-v4-onnx/resolve/8dc5855a691fb7f77081a46bf74c33980647c137"
FILES = {
    "v4_rnnt_encoder.int8.onnx": "2709bd3955d33d3f966e2ede092f957bf629010f48fbc120e3773343d8c7f922",
    "v4_rnnt_e2e_decoder.int8.onnx": "8a2c5bda3f593e74edca88a63fc1fc29925a78f37ca31ec4a1183ba6449d6612",
    "v4_rnnt_e2e_joint.int8.onnx": "b8a9206d22d64530a1ec8171f5a346da40da12f7af5d3a02d49c6fd0e4b19d03",
    "v4_rnnt_e2e_vocab.txt": "4af4f59269ff664ea6a55838b12fa0cb5e07bd5e019202b4d38b3fbc9275e923",
}
MODEL_DIR = speakers.MODELS_DIR / MODEL_NAME

N_FFT = 320           # окно 20 мс
HOP = 160             # шаг 10 мс
N_MELS = 64
FRAME_SECONDS = 0.04  # один кадр энкодера: 4 шага по 10 мс
STATE_SIZE = 320
MAX_TOKENS_PER_FRAME = 10
MAX_CHUNK_SECONDS = 25.0  # короткие куски: быстрая отмена и небольшой расход памяти
MAX_GAP_SECONDS = 1.5     # тишину длиннее в модель не отправляем
MAX_WORD_TAIL = 0.24      # сколько может длиться последний слог слова

_model: "_Model | None" = None
_model_threads = 0
_lock = threading.Lock()


def cached() -> bool:
    return all((MODEL_DIR / name).exists() for name in FILES)


def ensure_model(on_status: Callable[[str, float | None], None], cancelled: Callable[[], bool]) -> None:
    """Скачивает недостающие файлы модели. При отмене — speakers.Cancelled."""
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    for name, sha256 in FILES.items():
        dst = MODEL_DIR / name
        if dst.exists():
            continue
        try:
            speakers._download(f"{_REPO}/{name}", sha256, dst, on_status,
                               "Скачивание модели GigaAM-v4 (~250 МБ, только в первый раз)…", cancelled)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            raise RuntimeError(f"Не удалось скачать модель GigaAM-v4 с Hugging Face: {e}. "
                               "Проверьте интернет или прокси и попробуйте ещё раз.") from e


def load(threads: int) -> "_Model":
    global _model, _model_threads
    with _lock:
        if _model is None or _model_threads != threads:
            _model = None  # освобождаем память от предыдущей копии
            _model = _Model(MODEL_DIR, threads)
            _model_threads = threads
        return _model


def loaded() -> bool:
    return _model is not None


def unload() -> None:
    global _model
    with _lock:
        _model = None


def _mel_filters() -> np.ndarray:
    def mel(hz: float) -> float:
        return 2595 * np.log10(1 + hz / 700)

    edges = 700 * (10 ** (np.linspace(0, mel(SAMPLE_RATE / 2), N_MELS + 2) / 2595) - 1)
    slopes = edges[:, None] - np.linspace(0, SAMPLE_RATE / 2, N_FFT // 2 + 1)
    width = np.diff(edges)[:, None]
    return np.maximum(0, np.minimum(-slopes[:-2] / width[:-1], slopes[2:] / width[1:])).astype(np.float32)


class _Model:
    def __init__(self, folder: Path, threads: int):
        import onnxruntime as ort

        def session(name: str, n: int):
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = n
            opts.inter_op_num_threads = 1
            opts.enable_cpu_mem_arena = False  # куски разной длины раздували бы кэш памяти
            return ort.InferenceSession(str(folder / name), opts, providers=["CPUExecutionProvider"])

        self._encoder = session("v4_rnnt_encoder.int8.onnx", threads)
        self._decoder = session("v4_rnnt_e2e_decoder.int8.onnx", 1)
        self._joint = session("v4_rnnt_e2e_joint.int8.onnx", 1)
        self._tokens: dict[int, str] = {}
        for line in (folder / "v4_rnnt_e2e_vocab.txt").read_text(encoding="utf-8").splitlines():
            token, _, idx = line.rpartition(" ")
            if idx:
                self._tokens[int(idx)] = token
        self._blank = next(i for i, t in self._tokens.items() if t == "<blk>")
        self._window = np.hanning(N_FFT + 1)[:-1].astype(np.float32)
        self._filters = _mel_filters()

    def _features(self, audio: np.ndarray) -> np.ndarray:
        frames = np.lib.stride_tricks.sliding_window_view(audio, N_FFT)[::HOP]
        power = np.abs(np.fft.rfft(frames * self._window, axis=1)).astype(np.float32) ** 2
        return np.log(np.clip(self._filters @ power.T, 1e-9, 1e9)).astype(np.float32)[None]

    def tokens(self, audio: np.ndarray) -> list[tuple[float, str]]:
        """Распознаёт кусок звука: [(секунда от начала куска, фрагмент слова)]."""
        if audio.size < N_FFT:
            return []
        feats = self._features(audio)
        encoded, length = self._encoder.run(
            ["encoded", "encoded_len"],
            {"audio_signal": feats, "length": np.array([feats.shape[2]], dtype=np.int64)})
        h = c = np.zeros((1, 1, STATE_SIZE), dtype=np.float32)
        last, dec, out = self._blank, None, []
        for t in range(int(length[0])):
            frame = encoded[:, :, t:t + 1]
            for _ in range(MAX_TOKENS_PER_FRAME):
                if dec is None:  # после «пусто» состояние не меняется — считать заново незачем
                    dec, next_h, next_c = self._decoder.run(
                        ["dec", "h", "c"], {"x": np.array([[last]], dtype=np.int64), "h.1": h, "c.1": c})
                    dec = dec.transpose(0, 2, 1)
                best = int(self._joint.run(["joint"], {"enc": frame, "dec": dec})[0].argmax())
                if best == self._blank:
                    break
                out.append((t * FRAME_SECONDS, self._tokens[best]))
                last, h, c, dec = best, next_h, next_c, None
        return out


def join_tokens(tokens: list[tuple[float, str]], offset: float, limit: float) -> list[dict]:
    """Собирает фрагменты («▁со», «зв», «он») в слова с таймкодами в формате transcribe.

    offset — начало куска в записи, limit — его конец: слова за него не выходят.
    """
    words: list[dict] = []
    for t, token in tokens:
        if token.startswith("<") and token.endswith(">"):
            continue  # служебные: <unk>
        start = offset + t
        if token.startswith("▁") or not words:
            words.append({"s": start, "e": start, "w": " " + token.removeprefix("▁")})
        else:
            words[-1]["w"] += token
            words[-1]["e"] = start
    words = [w for w in words if w["w"].strip()]
    for i, w in enumerate(words):
        after = words[i + 1]["s"] if i + 1 < len(words) else limit
        end = max(min(w["e"] + MAX_WORD_TAIL, after), w["s"] + 0.05)
        w["s"], w["e"] = round(w["s"], 2), round(end, 2)
    return words


def group_speech(speech: list[dict]) -> list[tuple[int, int]]:
    """Склеивает соседние отрезки речи в куски до MAX_CHUNK_SECONDS: с контекстом модель точнее."""
    chunks: list[tuple[int, int]] = []
    for s in speech:
        start, end = int(s["start"]), int(s["end"])
        if (chunks and end - chunks[-1][0] <= MAX_CHUNK_SECONDS * SAMPLE_RATE
                and start - chunks[-1][1] <= MAX_GAP_SECONDS * SAMPLE_RATE):
            chunks[-1] = (chunks[-1][0], end)
        else:
            chunks.append((start, end))
    return chunks


def speech_chunks(audio: np.ndarray) -> list[tuple[int, int]]:
    """Отрезки речи (начало и конец в отсчётах), разрезанные по паузам."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    return group_speech(get_speech_timestamps(audio, VadOptions(
        max_speech_duration_s=MAX_CHUNK_SECONDS - 1, min_silence_duration_ms=500, speech_pad_ms=200)))


def transcribe(audio: np.ndarray, on_status: Callable[[str, float | None], None],
               cancelled: Callable[[], bool], time_offset: float = 0.0,
               cpu_threads: int | None = None) -> list[dict]:
    """Распознаёт float32 PCM (16 кГц моно). При отмене — speakers.Cancelled."""
    if not cached():
        ensure_model(on_status, cancelled)
    threads = cpu_threads or max(1, (os.cpu_count() or 4) - 2)
    if not loaded():
        on_status("Загрузка модели GigaAM-v4…", None)
    model = load(threads)
    if cancelled():
        raise speakers.Cancelled()
    on_status("Распознавание речи…", 0.0)
    chunks = speech_chunks(audio)
    words: list[dict] = []
    for start, end in chunks:
        if cancelled():
            raise speakers.Cancelled()
        words += join_tokens(model.tokens(audio[start:end]),
                             time_offset + start / SAMPLE_RATE, time_offset + end / SAMPLE_RATE)
        on_status("Распознавание речи…", min(1.0, end / audio.size))
    return words
