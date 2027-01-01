"""Запись звука и аудиофайлы: настоящий ffmpeg, вместо звуковой карты — тон (см. sound в conftest)."""

import time

import numpy as np
import pytest

from callsum import audio, audio_base, audio_pulse, transcribe


def tone_file(path, seconds=1.0):
    wave = 0.3 * np.sin(np.arange(int(seconds * 16000)) / 5)
    path.write_bytes(transcribe._encode_ogg_bytes(wave))
    return path


def until_heard(rec):
    deadline = time.monotonic() + 20
    while any(t.peak_seen < audio.SILENT for t in rec.tracks.values()):
        assert time.monotonic() < deadline and not rec.errors()
        time.sleep(0.02)


def test_recording_with_pause_and_new_device(sound, tmp_path):
    rec = audio.Recorder(tmp_path, "", "")
    assert (rec.device("mic"), rec.device("system"), rec.device("нет")) == ("mic0", "out0.monitor", None)
    rec.start()
    until_heard(rec)
    rec.pause()
    elapsed = rec.elapsed
    assert rec.errors() == [] and rec.elapsed == elapsed > 0
    rec.switch_device("mic", "mic1")
    rec.resume()
    until_heard(rec)
    rec.switch_device("system", "out1.monitor")
    rec.switch_device("system", "out1.monitor")  # уже там — новый кусок не нужен
    until_heard(rec)
    assert rec.stop() > elapsed
    assert len(rec.segments["mic"]) == 3 and rec.silent_tracks() == []
    assert sorted(p.name for p in tmp_path.glob("*.ogg")) == ["mic.ogg", "system.ogg"]
    assert audio.probe_duration(tmp_path / "mic.ogg") > 0.5


def test_missing_device_is_reported_once(sound, tmp_path):
    rec = audio.Recorder(tmp_path, "missing", "missing")
    rec.start()
    deadline = time.monotonic() + 20
    while rec.errors() != ["Микрофон и собеседники: missing: No such device"]:
        assert time.monotonic() < deadline, rec.errors()
        time.sleep(0.02)
    rec.stop()
    assert rec.silent_tracks() == ["микрофон", "собеседники"]
    with pytest.raises(audio.AudioError, match="выключены оба"):
        audio.Recorder(tmp_path, None, None)


def test_sources(sound):
    assert audio.list_sources() == ([("mic0", "Микрофон")], [("out0.monitor", "out0.monitor")])
    sound("pactl", "raise SystemExit(1)")
    with pytest.raises(audio.AudioError, match="Не удалось выполнить pactl"):
        audio.default_mic()


def test_recorder_without_ffmpeg(tmp_path, monkeypatch):
    monkeypatch.setattr("callsum.osdeps._ffmpeg", str(tmp_path / "нет"))
    track = audio_pulse.TrackRecorder("mic0", tmp_path / "a.ogg", "Микрофон")
    with pytest.raises(audio.AudioError, match="Не удалось запустить ffmpeg"):
        track.start()
    track.stop()  # остановка незапущенной записи ничего не ломает
    assert track.error() is None


def test_check_recording(sound):
    assert "выключены оба" in audio.check_recording(None, None)
    assert audio.check_recording("", "", 2.5) == "Микрофон и собеседники: работает, звук есть."
    assert "No such device" in audio.check_recording("missing", None, 10)
    assert "звук не записался" in audio.check_recording("", None, 0)


def test_check_recording_notices_silence(sound, monkeypatch):
    monkeypatch.setattr(audio, "SILENT", 2.0)
    mic, system = audio.check_recording("", "", 2.5).splitlines()
    assert mic.startswith("Микрофон: пишется, но звука почти нет") and "включите во время проверки" in system


def test_extract_and_playback(tmp_path):
    src, out = tone_file(tmp_path / "a.ogg", 2), tmp_path / "out.ogg"
    audio.extract_audio(src, out)
    assert audio.probe_duration(out) == pytest.approx(2, abs=0.1)
    audio.make_playback({"mic": out, "system": tone_file(tmp_path / "b.ogg", 3)}, tmp_path / "play.ogg")
    assert audio.probe_duration(tmp_path / "play.ogg") == pytest.approx(3, abs=0.1)


@pytest.mark.parametrize("run", [audio.extract_audio, lambda src, dst, *a: audio.make_playback({"mic": src}, dst, *a)])
def test_failed_conversion_leaves_no_files(tmp_path, run):
    bad = tmp_path / "bad.ogg"
    bad.write_bytes(b"not audio")
    with pytest.raises(audio.AudioError):
        run(bad, tmp_path / "out.ogg")
    with pytest.raises(InterruptedError):
        run(bad, tmp_path / "out.ogg", lambda: True, InterruptedError)
    with pytest.raises(audio.AudioError, match="склеить"):
        audio._concat([bad], tmp_path / "out.ogg")
    assert audio.probe_duration(bad) == 0.0 and list(tmp_path.iterdir()) == [bad]


def test_duration_without_header(tmp_path):
    raw = tmp_path / "a.webm"
    from callsum import osdeps
    osdeps.run([osdeps.ffmpeg(), "-loglevel", "error", "-i", str(tone_file(tmp_path / "a.ogg", 2)), "-c", "copy",
                "-live", "1", "-f", "webm", str(raw)], check=True)
    assert audio.probe_duration(raw) == pytest.approx(2, abs=0.1)


def test_level():
    assert audio_base.level_of(np.zeros(0)) == audio_base.level_of(np.zeros(5)) == 0.0
    assert audio_base.level_of(np.full(10, 32768.0), 32768.0) == 1.0
