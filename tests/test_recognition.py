"""Распознавание речи и определение говорящих. Модели подменены, остальное настоящее."""

import hashlib
import io
import tarfile
import urllib.error
from types import SimpleNamespace as NS

import numpy as np
import pytest

from callsum import config, gigaam, live, llm, speakers, transcribe

RATE = 16000


def tone(seconds: float, level: float = 0.3, hz: float = 440) -> np.ndarray:
    return (level * np.sin(2 * np.pi * hz * np.arange(int(seconds * RATE)) / RATE)).astype(np.float32)


def word(start, end, text, **kw):
    return {"s": start, "e": end, "w": f" {text}", **kw}


def quiet(_text, _frac):
    pass


@pytest.fixture
def no_wait(monkeypatch):
    """Повторы запросов без настоящего ожидания."""
    now = [0.0]
    monkeypatch.setattr(transcribe, "time", NS(monotonic=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s)))
    return now


# ---------------- звук ----------------

def test_encode_and_decode_keep_length(tmp_path):
    path = tmp_path / "a.ogg"
    path.write_bytes(transcribe._encode_ogg_bytes(tone(2)))
    assert transcribe.decode(path).size == pytest.approx(2 * RATE, abs=500)
    assert transcribe.decode(path, denoise=True, start_sec=0.5, duration_sec=1).size == pytest.approx(RATE, abs=500)
    both = transcribe.decode_tracks({"mic": path, "system": path})
    assert set(both) == {"mic", "system"} and set(transcribe.decode_tracks({"audio": path})) == {"audio"}


def test_broken_file_and_cancel(tmp_path):
    bad = tmp_path / "bad.ogg"
    bad.write_bytes(b"not audio")
    with pytest.raises(RuntimeError, match=r"Не удалось прочитать bad\.ogg"):
        transcribe.decode(bad)
    with pytest.raises(transcribe.Cancelled):
        transcribe.decode_tracks({"audio": bad}, cancelled=lambda: True)


def test_mix_pads_and_clips():
    out = transcribe.mix([np.array([0.8, 0.5], np.float32), np.array([0.8, 0.1, -0.2], np.float32)])
    assert out.tolist() == pytest.approx([1.0, 0.6, -0.2])


# ---------------- облачное распознавание ----------------

@pytest.fixture
def stt(server):
    return {**config.load(), "stt_backend": "custom", "stt_url": f"{server.url}/v1/", "cloud_keys": {"stt_custom": "k"}}


def recognize(cfg, sound=None, **kw):
    return transcribe.transcribe_pcm(tone(2) if sound is None else sound, "", "ru", kw.pop("on_status", quiet),
                                     stt_cfg=cfg, **kw)


def test_cloud_words(stt, server):
    server.reply({"words": [{"word": "Привет", "start": 0.1, "end": 0.5}, {"word": " ", "start": 1},
                            {"word": "всем.", "start": 0.6, "end": 0.6}]})
    seen = []
    words = recognize(stt, time_offset=10, vocabulary=["API"], on_status=lambda t, f: seen.append(f))
    assert words == [word(10.1, 10.5, "Привет"), word(10.6, 10.65, "всем.")]
    path, headers, body = server.requests[0]
    assert path == "/v1/audio/transcriptions" and headers["Authorization"] == "Bearer k"
    assert b"OggS" in body and b"API" in body and b"verbose_json" in body and seen[-1] == 1.0
    assert transcribe.device_used == "custom"


def test_long_recording_is_sent_in_parts(stt, server, monkeypatch):
    monkeypatch.setattr(transcribe, "CLOUD_CHUNK_SECONDS", 2)
    server.reply({"words": [{"word": "раз", "start": 0, "end": 1}]})
    assert [w["s"] for w in recognize(stt, tone(4.3))] == [0, 2]  # хвост короче полсекунды не отправляем
    with pytest.raises(transcribe.Cancelled):
        recognize(stt, cancelled=lambda: True)


def test_segments_are_spread_into_words(stt, server):
    server.reply({"segments": [{"start": 1, "end": 2, "text": "ab cd"}, {"start": 3, "end": 3, "text": ""}]})
    assert recognize(stt) == [word(1.0, 1.5, "ab"), word(1.5, 2.0, "cd")]


def test_text_without_times_is_resent_by_phrases(stt, server, monkeypatch):
    monkeypatch.setattr(gigaam, "speech_chunks", lambda a: [(0, RATE), (RATE, 2 * RATE)])
    server.reply({"text": "привет"})
    assert recognize(stt) == [word(0, 1, "привет"), word(1, 2, "привет")]
    assert len(server.requests) == 3
    with pytest.raises(transcribe.Cancelled):
        transcribe._cloud_phrases(tone(2), stt, "", quiet, lambda: True, [], 0)


def send(cfg, **kw):
    import httpx2

    with httpx2.Client() as client:
        return transcribe._stt_request(client, cfg, b"ogg", "ru", ["Kafka"], **kw)


def test_each_service_gets_its_own_parameters(server, monkeypatch):
    server.reply({"text": ""})
    sent = {}
    for name, model in (("deepgram", ""), ("mistral", ""), ("openai", ""), ("openai", "gpt-other"), ("groq", "")):
        monkeypatch.setitem(transcribe.CLOUD_STT, name, (f"{server.url}/{name}", transcribe.CLOUD_STT[name][1]))
        send({"stt_backend": name, "cloud_keys": {name: "k"}, "stt_models": {name: model}})
        sent[name, model] = server.requests[-1]
    path, headers, body = sent["deepgram", ""]
    assert "keyterm=Kafka" in path and "language=ru" in path and headers["Authorization"] == "Token k" and body == b"ogg"
    assert b"segment" in sent["mistral", ""][2] and b'name="language"' not in sent["mistral", ""][2]
    assert b'"languages[]"' in sent["openai", ""][2] and b'"keywords[]"' in sent["openai", ""][2]
    other = sent["openai", "gpt-other"][2]
    assert b'name="language"' in other and b'name="prompt"' in other and b"verbose_json" not in other


def test_deepgram_words():
    words = [{"word": "привет", "punctuated_word": "Привет,", "start": 0, "end": 1}]
    payload = {"results": {"channels": [{"alternatives": [{"words": words}]}]}}
    assert transcribe._payload_words(payload, 5) == [word(5, 6, "Привет,")]


def test_overload_is_retried(stt, server, no_wait):
    server.reply({}, 429, retry_after="3")
    server.reply({}, 503, retry_after="скоро".encode().hex())
    server.reply({"text": "ок"})
    assert send(stt) == {"text": "ок"}
    assert no_wait[0] == pytest.approx(5, abs=0.5)


def test_cloud_failures(stt, server, no_wait):
    server.reply({}, 500)
    with pytest.raises(RuntimeError, match="ошибка 500"):
        send(stt)
    assert len(server.requests) == transcribe.CLOUD_RETRIES + 1
    asked = iter([False, True])
    with pytest.raises(transcribe.Cancelled):
        send(stt, cancelled=lambda: next(asked))
    for reply, text in ((b"<html>", "непонятный ответ"), ([], "непонятный ответ")):
        server.replies.clear()
        server.reply(reply)
        with pytest.raises(RuntimeError, match=text):
            send(stt)
    with pytest.raises(RuntimeError, match="нет соединения"):
        send({**stt, "stt_url": "http://127.0.0.1:1"})


def test_cloud_check_needs_address_and_key(stt, server):
    server.reply({"text": ""})
    assert transcribe.check_cloud_stt(stt) == "Подключение работает (whisper-1)."
    with pytest.raises(RuntimeError, match="Укажите адрес"):
        transcribe.check_cloud_stt({**stt, "stt_url": "server"})
    with pytest.raises(RuntimeError, match="Не задан API-ключ"):
        transcribe.check_cloud_stt({"stt_backend": "groq"})


# ---------------- распознавание на компьютере ----------------

class FakeWhisper:
    """Вместо faster_whisper.WhisperModel: возвращает заранее известные фразы."""
    made: list = []
    fail_cuda = False

    def __init__(self, name, device, **kw):
        self.name, self.device, self.kw = name, device, kw
        self.made.append(self)

    def transcribe(self, _audio, **kw):
        if self.device == "cuda" and self.fail_cuda:
            raise RuntimeError("no cuBLAS")
        self.asked = kw
        words = [NS(word=" Привет", start=0.0, end=0.5), NS(word=" ", start=0.5, end=0.6), NS(word=" всем", start=1.0, end=1.0)]
        return iter([NS(words=words, text="", start=0, end=1), NS(words=None, text=" Пока. ", start=1.5, end=2)]), NS(duration=2)


@pytest.fixture
def whisper(monkeypatch):
    import faster_whisper

    monkeypatch.setattr(FakeWhisper, "made", [])
    monkeypatch.setattr(FakeWhisper, "fail_cuda", False)
    monkeypatch.setattr(faster_whisper, "WhisperModel", FakeWhisper)
    monkeypatch.setattr(faster_whisper, "BatchedInferencePipeline", lambda model: NS(
        transcribe=lambda a, batch_size, **kw: model.transcribe(a, batch_size=batch_size, **kw)))
    monkeypatch.setattr(transcribe, "model_cached", lambda name: name != "new")
    monkeypatch.setattr(transcribe, "cuda_available", lambda: False)
    yield FakeWhisper
    transcribe.unload_model()


SPOKEN = [word(0, 0.5, "Привет"), word(1, 1.05, "всем"), word(1.5, 2, "Пока.")]


def test_whisper_words_and_model_reuse(whisper):
    seen = []
    for _ in range(2):
        words = transcribe.transcribe_pcm(tone(2), "small", "", lambda t, f: seen.append(t), vocabulary=["Kafka", "API"])
        assert words == SPOKEN
    assert seen.count("Загрузка модели small…") == 1 and len(whisper.made) == 1
    model = whisper.made[0]
    assert model.kw["local_files_only"] and model.asked["hotwords"] == "Kafka, API" and model.asked["language"] is None
    transcribe.unload_model()
    assert transcribe._model is None


def test_whisper_download_is_announced_and_cancelled(whisper):
    seen = []
    with pytest.raises(transcribe.Cancelled):
        transcribe.transcribe_pcm(tone(1), "new", "ru", lambda t, f: seen.append(t), cancelled=lambda: True)
    assert seen[0].startswith("Скачивание модели new")
    asked = iter([False, True])
    with pytest.raises(transcribe.Cancelled):
        transcribe.transcribe_pcm(tone(1), "new", "ru", quiet, cancelled=lambda: next(asked))


def test_video_card_and_fallback_to_processor(whisper, monkeypatch):
    monkeypatch.setattr(transcribe, "cuda_available", lambda: True)
    assert transcribe.transcribe_pcm(tone(2), "small", "ru", quiet) == SPOKEN
    assert transcribe.device_used == "cuda" and whisper.made[-1].asked["batch_size"] == 8
    transcribe.unload_model()
    monkeypatch.setattr(whisper, "fail_cuda", True)
    assert transcribe.transcribe_pcm(tone(2), "small", "ru", quiet) == SPOKEN
    assert transcribe.device_used == "cpu"
    transcribe.unload_model()
    with pytest.raises(RuntimeError, match="Не получилось распознавать на видеокарте"):
        transcribe.transcribe_pcm(tone(2), "small", "ru", quiet, device="cuda")


def test_transcribe_mixes_tracks(whisper, tmp_path):
    path = tmp_path / "a.ogg"
    path.write_bytes(transcribe._encode_ogg_bytes(tone(2)))
    seen = []
    words = transcribe.transcribe({"mic": path, "system": path}, "small", "ru", lambda t, f: seen.append(t), denoise=True)
    assert words == SPOKEN and "Подготовка звука и шумоподавление…" in seen
    with pytest.raises(RuntimeError, match="нет звука"):
        transcribe.transcribe({}, "small", "ru", quiet, decoded_tracks={"audio": tone(0.1)})
    with pytest.raises(transcribe.Cancelled):
        transcribe.transcribe({}, "small", "ru", quiet, decoded_tracks={"audio": tone(1)}, cancelled=lambda: True)


def test_model_cache_lookup(monkeypatch):
    import faster_whisper.utils as utils

    monkeypatch.setattr(utils, "download_model", lambda name, local_files_only: name)
    assert transcribe.model_cached("small")

    def missing(*_a, **_kw):
        raise OSError("нет в кэше")
    monkeypatch.setattr(utils, "download_model", missing)
    assert not transcribe.model_cached("small")


# ---------------- GigaAM ----------------

def test_gigaam_tokens_become_words():
    tokens = [(0.0, "▁При"), (0.2, "вет"), (0.3, "<unk>"), (0.4, "▁"), (0.5, "▁всем")]
    assert gigaam.join_tokens(tokens, 10, 10.6) == [word(10, 10.44, "Привет"), word(10.5, 10.6, "всем")]


def test_gigaam_groups_speech_by_pauses():
    speech = [{"start": s * RATE, "end": e * RATE} for s, e in ((0, 5), (6, 10), (13, 20), (21, 39))]
    assert gigaam.group_speech(speech) == [(0, 10 * RATE), (13 * RATE, 20 * RATE), (21 * RATE, 39 * RATE)]


def test_silence_has_no_speech():
    assert gigaam.speech_chunks(np.zeros(3 * RATE, np.float32)) == []


def fake_gigaam(tmp_path, monkeypatch, answers):
    """Настоящий _Model, но сети вместо трёх файлов ONNX отвечают по списку."""
    import onnxruntime as ort

    (tmp_path / "v4_rnnt_e2e_vocab.txt").write_text("▁да 0\nм 1\n<blk> 2\n", encoding="utf-8")
    monkeypatch.setattr(gigaam, "MODEL_DIR", tmp_path)
    answers = iter(answers)

    class Session:
        def __init__(self, path, *_a, **_kw):
            self.path = path

        def run(self, _names, inputs):
            if "encoder" in self.path:
                n = inputs["audio_signal"].shape[2] // 4
                return np.zeros((1, 4, n), np.float32), np.array([min(n, 3)])
            if "decoder" in self.path:
                return np.zeros((1, 1, 320), np.float32), inputs["h.1"], inputs["c.1"]
            return [np.eye(3)[next(answers, 2)]]

    monkeypatch.setattr(ort, "InferenceSession", Session)


def test_gigaam_recognizes(tmp_path, monkeypatch):
    fake_gigaam(tmp_path, monkeypatch, [0, 1, 2, 2, 0, 2])
    monkeypatch.setattr(gigaam, "cached", lambda: True)
    monkeypatch.setattr(gigaam, "speech_chunks", lambda a: [(RATE, 2 * RATE)])
    seen = []
    words = transcribe.transcribe_pcm(tone(2), gigaam.MODEL_NAME, "ru", lambda t, f: seen.append(t), time_offset=5)
    assert words == [word(6, 6.08, "дам"), word(6.08, 6.32, "да")]
    assert gigaam.loaded() and seen[0] == "Загрузка модели GigaAM-v4…"
    with pytest.raises(transcribe.Cancelled):
        transcribe.transcribe_pcm(tone(2), gigaam.MODEL_NAME, "ru", quiet, cancelled=lambda: True)
    assert gigaam._Model(tmp_path, 1).tokens(np.zeros(10, np.float32)) == []
    transcribe.unload_model()
    assert not gigaam.loaded()


def test_gigaam_download(tmp_path, monkeypatch):
    got = []
    monkeypatch.setattr(gigaam, "MODEL_DIR", tmp_path / "m")
    monkeypatch.setattr(speakers, "_download", lambda url, sha, dst, *a: (got.append(dst.name), dst.write_bytes(b"x")))
    gigaam.ensure_model(quiet, lambda: False)
    gigaam.ensure_model(quiet, lambda: False)
    assert got == list(gigaam.FILES) and gigaam.cached()
    (tmp_path / "m" / got[0]).unlink()

    def offline(*_a):
        raise urllib.error.URLError("нет сети")
    monkeypatch.setattr(speakers, "_download", offline)
    with pytest.raises(RuntimeError, match="Проверьте интернет или прокси"):
        gigaam.ensure_model(quiet, lambda: False)


def test_mel_filters_cover_the_band():
    filters = gigaam._mel_filters()
    assert filters.shape == (64, 161) and filters.min() >= 0 and (filters.sum(axis=0)[2:-1] > 0).all()


# ---------------- загрузка моделей говорящих ----------------

def test_speaker_models_download(tmp_path, server, monkeypatch):
    monkeypatch.setattr(speakers, "MODELS_DIR", tmp_path)
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:bz2") as tar:
        info = tarfile.TarInfo(speakers.SEGMENTATION["member"])
        info.size = 3
        tar.addfile(info, io.BytesIO(b"seg"))
    for model, data in ((speakers.SEGMENTATION, packed.getvalue()), (speakers.EMBEDDING, b"emb")):
        server.reply(data)
        monkeypatch.setitem(model, "url", server.url)
        monkeypatch.setitem(model, "sha256", hashlib.sha256(data).hexdigest())
    progress = []
    seg, emb = speakers.ensure_models(lambda t, f: progress.append(f))
    assert (seg.read_bytes(), emb.read_bytes(), progress[-1]) == (b"seg", b"emb", 1.0)
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([seg.name, emb.name])
    speakers.ensure_models(quiet)
    assert len(server.requests) == 2  # во второй раз ничего не качаем


def test_damaged_or_cancelled_download_leaves_nothing(tmp_path, server):
    server.reply(b"data")
    with pytest.raises(RuntimeError, match="повреждённой"):
        speakers._download(server.url, "0", tmp_path / "m", quiet, "")
    asked = iter([False, True])
    with pytest.raises(speakers.Cancelled):
        speakers._download(server.url, "0", tmp_path / "m", quiet, "", lambda: next(asked))
    with pytest.raises(speakers.Cancelled):
        speakers._download(server.url, "0", tmp_path / "m", quiet, "", lambda: True)
    assert list(tmp_path.iterdir()) == []


# ---------------- кто говорит ----------------

def test_diarize(monkeypatch):
    import sherpa_onnx as so

    class Config:
        def __init__(self, **kw):
            self.__dict__.update(kw)

        def validate(self):
            return self.segmentation.pyannote.model == "seg"

    class Diarization:
        def __init__(self, cfg):
            self.cfg = cfg

        def process(self, _audio, callback):
            callback(1, 2)
            return NS(sort_by_start_time=lambda: [NS(start=0.0, end=1.0, speaker=self.cfg.clustering.num_clusters)])

    for name in ("OfflineSpeakerSegmentationModelConfig", "OfflineSpeakerSegmentationPyannoteModelConfig",
                 "SpeakerEmbeddingExtractorConfig", "FastClusteringConfig"):
        monkeypatch.setattr(so, name, lambda **kw: NS(**kw))
    monkeypatch.setattr(so, "OfflineSpeakerDiarizationConfig", Config)
    monkeypatch.setattr(so, "OfflineSpeakerDiarization", Diarization)
    progress = []
    assert speakers.diarize(tone(3), 0, progress.append, lambda: False, ("seg", "emb")) == [(0.0, 1.0, -1)]
    assert speakers.diarize(tone(3), 2, progress.append, lambda: False, ("seg", "emb")) == [(0.0, 1.0, 2)]
    assert progress == [0.5, 0.5] and speakers.diarize(tone(1), 0, print, lambda: False, ("seg", "emb")) == []
    with pytest.raises(RuntimeError, match="Не удалось загрузить"):
        speakers.diarize(tone(3), 0, print, lambda: False, ("", ""))
    for after in (0, 1, 2):
        asked = iter([False] * after + [True])
        with pytest.raises(speakers.Cancelled):
            speakers.diarize(tone(3), 0, progress.append, lambda asked=asked: next(asked), ("seg", "emb"))


@pytest.fixture
def by_volume(monkeypatch):
    """«Голос» — это громкость куска: от 0.1 до 0.6 вектор поворачивается на 90°."""
    def piece(_extractor, chunk):
        angle = (float(np.abs(chunk).max()) - 0.1) * np.pi
        return np.array([np.cos(angle), np.sin(angle)], np.float32)
    monkeypatch.setattr(speakers, "_extractor", lambda models: None)
    monkeypatch.setattr(speakers, "_embed_piece", piece)


def talk(*parts):
    """(секунды, громкость, номер) → звук и отрезки речи."""
    turns, at = [], 0
    for seconds, _level, k in parts:
        turns.append((at, at + seconds, k))
        at += seconds
    return turns, np.concatenate([tone(s, v) for s, v, _k in parts])


@pytest.mark.parametrize("people, parts, expected", [
    (0, [(8, 0.1, 0), (8, 0.15, 1), (8, 0.6, 2)], [0, 0, 2]),       # 0 и 1 звучат почти одинаково
    (0, [(8, 0.1, 0), (8, 0.4, 1), (8, 0.9, 2)], [0, 1, 2]),        # голоса разные
    (2, [(8, 0.1, 0), (8, 0.4, 1), (8, 0.9, 2)], [0, 0, 2]),        # но в календаре двое — сливаем самых похожих
    (0, [(8, 0.1, 0), (8, 0.6, 1), (4, 0.2, 2)], [0, 1, 0]),        # короткая речь уходит похожему голосу
    (0, [(8, 0.1, 0), (8, 0.6, 1), (1, 0.1, 2)], [0, 1, 1]),        # обрывок — тому, кто говорил рядом
    (0, [(8, 0.1, 0)], [0]),
])
def test_clusters_are_merged_by_voice(by_volume, people, parts, expected):
    turns, sound = talk(*parts)
    assert [k for _s, _e, k in speakers.merge_clusters(turns, sound, None, people)] == expected


def test_merge_can_be_cancelled(by_volume):
    turns, sound = talk((8, 0.1, 0), (8, 0.6, 1))
    for after in (0, 1):
        asked = iter([False] * after + [True])
        with pytest.raises(speakers.Cancelled):
            speakers.merge_clusters(turns, sound, None, cancelled=lambda asked=asked: next(asked))


def test_voice_embeddings(by_volume):
    _turns, sound = talk((70, 0.1, 0), (3, 0.6, 1))
    paragraphs = [{"start": 0, "end": 70, "speaker": "me"}, {"start": 70, "end": 73, "speaker": "S1"},
                  {"start": 72, "end": 73, "speaker": "S2"}, {"start": 0, "end": 9, "speaker": "S3"}]
    found = speakers.voice_embeddings(paragraphs, lambda sid: None if sid == "S3" else sound, None)
    assert set(found) == {"me", "S1"}
    assert found["me"] == pytest.approx([1, 0], abs=0.01) and found["S1"] == pytest.approx([0, 1], abs=0.01)
    with pytest.raises(speakers.Cancelled):
        speakers.voice_embeddings(paragraphs, lambda sid: sound, None, lambda: True)


def test_embed_splits_long_audio(by_volume):
    assert speakers._embed(None, tone(2, 0.1)) == pytest.approx([1, 0], abs=0.01)
    assert speakers._embed(None, tone(60.5, 0.6)) == pytest.approx([0, 1], abs=0.01)
    for seconds in (2, 40):
        with pytest.raises(speakers.Cancelled):
            speakers._embed(None, tone(seconds), lambda: True)


def test_extractor_gives_unit_vectors(monkeypatch):
    import sherpa_onnx as so

    got = []
    stream = NS(accept_waveform=lambda rate, chunk: got.append((rate, chunk.size)), input_finished=lambda: None)
    monkeypatch.setattr(so, "SpeakerEmbeddingExtractorConfig", lambda **kw: NS(**kw))
    monkeypatch.setattr(so, "SpeakerEmbeddingExtractor", lambda cfg: NS(
        cfg=cfg, create_stream=lambda: stream, compute=lambda s: [3.0, 4.0]))
    extractor = speakers._extractor(("seg", "emb"))
    assert extractor.cfg.model == "emb"
    assert speakers._embed_piece(extractor, tone(1)).tolist() == pytest.approx([0.6, 0.8]) and got == [(RATE, RATE)]


def test_me_is_what_the_other_track_does_not_hear():
    words = [word(i, i + 0.9, t) for i, t in enumerate("я говорю сам. а теперь он отвечает долго. вот".split())]
    labels = speakers.label_words(words, [(3, 8, 4)], me_by_track=True)
    assert labels == ["me"] * 3 + ["S1"] * 5 + ["me"]


def test_labels_without_tracks():
    words = [word(0, 3.5, "раз."), word(4.2, 4.4, "два."), word(6, 9.5, "три.")]
    assert speakers.label_words(words, [(0, 4, 7), (5.5, 10, 3)], False) == ["S1", "S1", "S2"]
    assert speakers.label_words(words, [], False) == [None] * 3 and speakers.label_words([], [], True) == []


def test_short_flicker_and_late_switch_are_fixed():
    words = [word(0, 1, "a"), word(1, 1.2, "b"), word(1.2, 2, "c")]
    assert speakers._smooth(words, ["_1", "_2", "_1"]) == ["_1"] * 3
    assert speakers._smooth(words, ["_1", "me", "_1"]) == ["_1", "me", "_1"]
    words = [word(i, i + 1, t) for i, t in enumerate(("Так", "вот.", "А", "я", "думаю"))]
    assert speakers._snap_to_sentences(words, ["a", "a", "a", "b", "b"]) == ["a", "a", "b", "b", "b"]
    assert speakers._snap_to_sentences(words, ["a", "b", "b", "b", "b"]) == ["a", "a", "b", "b", "b"]
    assert speakers._snap_to_sentences(words[2:], ["a", "b", "b"]) == ["a", "b", "b"]


def test_one_word_speaker_goes_to_the_neighbour():
    words = [word(0, 4, "a"), word(4, 5, "b"), word(20, 24, "c")]
    assert speakers._fold_fragments(words, ["_1", "_2", "_3"]) == ["_1", "_1", "_3"]


def test_activity_by_volume():
    sound = np.concatenate([tone(1), np.zeros(RATE // 5, np.float32), tone(1), np.zeros(RATE, np.float32), tone(1)])
    assert speakers.activity_turns(sound) == [(0.0, 2.2, 0), (3.2, 4.2, 0)]
    assert speakers.activity_turns(np.zeros(10, np.float32)) == []


# ---------------- во время записи ----------------

def segment(path, seconds):
    path.write_bytes(transcribe._encode_ogg_bytes(tone(seconds)))
    return path


def test_live_window_spans_segments(tmp_path):
    parts = [segment(tmp_path / f"{i}.ogg", 2) for i in range(3)]
    durations = {}
    sound = live.read_live_mix({"mic": parts, "system": [tmp_path / "нет.ogg"]}, 1, 2, closed_durations=durations)
    assert sound.size == pytest.approx(2 * RATE, abs=800) and set(durations) == set(parts[:2])
    assert live.read_live_mix({"mic": parts[:1]}, 0.5, 1).size == pytest.approx(RATE, abs=500)
    broken = tmp_path / "bad.ogg"
    broken.write_bytes(b"not audio")
    assert live.read_live_mix({"mic": [broken]}, 0, 2).size == 0
    assert live.read_live_mix({"mic": [broken, parts[0]]}, 0, 1).size == pytest.approx(RATE, abs=500)
    with pytest.raises(transcribe.Cancelled):
        live.read_live_mix({"mic": parts}, 0, 2, cancelled=lambda: True)


def test_live_words_join_without_duplicates(tmp_path):
    prefix = [word(0, 1, "раз"), word(1, 2, "два"), word(2, 3, "обрывок")]
    tail = [word(1.5, 1.8, "два"), word(2, 3, "три")]
    joined = live.merge_words(prefix, tail, 2)
    assert [w["w"] for w in joined] == [" раз", " два", " три"]
    live.save_live_cache(tmp_path, joined, 10)
    assert live.load_live_cache(tmp_path) is None  # меньше 15 секунд не храним
    live.save_live_cache(tmp_path, joined, 20)
    assert live.load_live_cache(tmp_path) == (joined, 20)
    (tmp_path / live.LIVE_FILE).write_text("{", encoding="utf-8")
    assert live.load_live_cache(tmp_path) is None
    live.clear_live_cache(tmp_path)
    assert list(tmp_path.iterdir()) == []


class NoWait:
    """threading.Event, у которого паузы между проверками кончаются сразу, и останавливается через n кругов."""

    def __init__(self, rounds):
        self.rounds = rounds

    def wait(self, _seconds):
        self.rounds -= 1
        return self.rounds < 0

    def is_set(self):
        return self.rounds < 0

    def set(self):
        self.rounds = 0


def test_live_transcriber_goes_on_after_errors(monkeypatch):
    rec = NS(paused=False, elapsed=60.0, segments={"mic": []})
    answers = iter([RuntimeError("сбой"), [word(0, 1, "раз")]])
    offsets, progress = [], []

    def recognized(_pcm, time_offset, **_kw):
        offsets.append(time_offset)
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(live, "read_live_mix", lambda *a, **kw: tone(2))
    monkeypatch.setattr(transcribe, "transcribe_pcm", recognized)
    lt = live.LiveTranscriber(rec, config.load, lambda until, n: progress.append((until, n)))
    lt._stop = NoWait(3)  # ошибка, удача и круг, на котором новой порции ещё нет
    lt._loop()
    assert (offsets, progress, lt.snapshot()) == ([0.0, 0.0], [(56.0, 1)], ([word(0, 1, "раз")], 56.0))
    rec.elapsed = 120.0
    monkeypatch.setattr(live, "read_live_mix", lambda *a, **kw: np.zeros(0))
    lt._stop = NoWait(1)
    lt._loop()
    assert lt.snapshot()[1] == 116.0  # тишину пропускаем
    rec.paused = True
    lt._stop = NoWait(1)
    lt._loop()
    lt = live.LiveTranscriber(rec, config.load)
    lt.start()
    assert lt.stop() == ([], 0.0) and not lt._thread.is_alive()


def test_catch_up(tmp_path, monkeypatch):
    cfg = {**config.load(), "api_key": "k", "vocabulary": "Kafka"}
    rec = NS(elapsed=3.0, segments={"mic": [segment(tmp_path / "a.ogg", 12)]})
    statuses, prompts = [], []
    monkeypatch.setattr(llm, "stream", lambda cfg, system, messages, **kw: (
        prompts.append(messages[0]["content"]), ("- итог", False))[1])
    monkeypatch.setattr(transcribe, "transcribe_pcm", lambda pcm, time_offset, **kw: [
        word(time_offset + 1, time_offset + 2, "обсуждаем релиз в пятницу")])

    def run(lt=None, cfg=cfg):
        return live.catch_up(rec, cfg, lt, statuses.append, print)

    with pytest.raises(llm.LLMError, match="Чтобы сделать сводку"):
        run(cfg=config.load())
    assert "только началась" in run()
    rec.elapsed = 12.0
    assert run() == "- итог" and "Kafka" in prompts[0] and "релиз" in prompts[0]
    assert statuses == ["Распознаю последние минуты…", "Claude собирает сводку…"]
    done = NS(snapshot=lambda: ([word(0, 2, "короче")], 10.5))
    assert "почти не было" in run(done)  # всё уже распознано в фоне, но слов мало
