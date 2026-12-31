import os
import sys
import tempfile
import types

import pytest

from app import voice
from app.voice import (NO_ANSWER, VoiceInput, confirm_heard, is_submit_phrase, parse_command,
                       spell_out, spoken_to_text)

SSN = "000-12-3456"  # never valid


class FakeAnnouncer:
    def __init__(self):
        self.log, self.said = [], []

    def stop_speech(self): self.log.append("stop_speech")
    def hold(self): self.log.append("hold")
    def release(self): self.log.append("release")
    def say(self, text, urgent=False): self.said.append(text)


class FakeRecorder:
    def __init__(self, ann=None):
        self.opened = False
        self.voice = []  # scripted has_voice answers
        self.fail_start = self.fail_stop = False
        self.starts = 0

    def start(self):
        if self.fail_start:
            raise OSError("no mic")
        self.opened, self.starts = True, self.starts + 1

    def has_voice(self):
        return self.voice.pop(0) if self.voice else False

    def stop(self):
        self.opened = False
        if self.fail_stop:
            raise RuntimeError("boom")
        return b"audio"


class FakeRecognizer:
    def __init__(self, text="hello there"):
        self.text, self.calls, self.fail = text, 0, False

    def recognize(self, audio):
        self.calls += 1
        if self.fail:
            raise ImportError("faster_whisper")
        return self.text


class Clock:
    t = 100.0
    def __call__(self): return self.t


@pytest.fixture
def rig():
    ann, rec, reco, clock, got, sounds = FakeAnnouncer(), FakeRecorder(), FakeRecognizer(), Clock(), [], []
    v = VoiceInput(ann, rec, reco, clock, sound=sounds.append, on_result=got.append)
    return types.SimpleNamespace(v=v, ann=ann, rec=rec, reco=reco, clock=clock, got=got, sounds=sounds)


def test_mic_closed_until_talk(rig):
    rig.v.tick()
    rig.clock.t += 50
    rig.v.tick()
    assert not rig.rec.opened and rig.rec.starts == 0 and rig.ann.log == []


def test_open_and_second_press_close(rig):
    rig.v.press_talk()
    assert rig.rec.opened and rig.v.is_open
    assert rig.ann.log == ["stop_speech", "hold"] and rig.sounds == ["open"]
    rig.rec.voice = [True]
    rig.v.press_talk()
    assert not rig.rec.opened and rig.ann.log[-1] == "release"
    assert rig.sounds == ["open", "close"] and rig.got == ["hello there"]


def test_silence_closes_after_three_seconds(rig):
    rig.v.press_talk()
    rig.rec.voice = [True]
    rig.v.tick()
    rig.clock.t += 2.9
    rig.v.tick()
    assert rig.rec.opened
    rig.clock.t += 0.1
    rig.v.tick()
    assert not rig.rec.opened and rig.got == ["hello there"]


def test_speech_resets_silence_timer(rig):
    rig.v.press_talk()
    rig.clock.t += 2.5
    rig.rec.voice = [True]
    rig.v.tick()
    rig.clock.t += 2.5
    rig.v.tick()
    assert rig.rec.opened
    rig.clock.t += 0.6
    rig.v.tick()
    assert not rig.rec.opened


def test_silence_result_message(rig):
    rig.reco.text = "  "
    rig.v.press_talk()
    rig.v.press_talk()
    assert rig.ann.said == [NO_ANSWER] == ["I didn’t hear an answer."] and rig.got == []


def test_blocked_never_opens_and_explains(rig):
    rig.v.block()
    rig.v.press_talk()
    assert rig.rec.starts == 0 and not rig.v.is_open
    assert rig.ann.said == [voice.BLOCKED] and rig.ann.log == []
    rig.v.unblock()
    rig.v.press_talk()
    assert rig.rec.opened


def test_block_closes_open_mic_and_drops_audio(rig):
    rig.v.press_talk()
    rig.v.block()
    assert not rig.rec.opened and rig.reco.calls == 0 and rig.got == []
    assert rig.ann.log[-1] == "release"
    rig.clock.t += 10
    rig.v.tick()
    assert rig.reco.calls == 0


def test_result_dropped_if_blocked_during_recognition(rig):
    rig.reco.recognize = lambda audio: (rig.v.block(), "text")[1]
    rig.v.press_talk()
    rig.v.press_talk()
    assert rig.got == []


def test_released_when_start_crashes_and_told_once(rig):
    rig.rec.fail_start = True
    rig.v.press_talk()
    rig.v.press_talk()
    assert rig.ann.log.count("hold") == 1 and rig.ann.log.count("release") == 1
    assert rig.ann.said == [voice.NO_MIC] and rig.rec.starts == 0 and not rig.v.is_open


def test_released_when_stop_crashes(rig):
    rig.v.press_talk()
    rig.rec.fail_stop = True
    rig.v.press_talk()
    assert rig.ann.log[-1] == "release" and rig.reco.calls == 0 and not rig.v.is_open
    assert rig.ann.said == [voice.NO_MIC]


def test_released_when_recognition_crashes(rig):
    rig.reco.fail = True
    rig.v.press_talk()
    rig.rec.voice = [True]
    rig.v.press_talk()
    assert rig.ann.log[-1] == "release" and rig.ann.said == [voice.NO_MIC]
    rig.v.press_talk()  # stays quiet afterwards
    assert rig.ann.said == [voice.NO_MIC] and rig.rec.starts == 1


def test_sound_crash_does_not_leave_mic_open():
    ann, rec = FakeAnnouncer(), FakeRecorder()
    def bad(name): raise RuntimeError
    v = VoiceInput(ann, rec, FakeRecognizer(), Clock(), sound=bad)
    v.press_talk()
    v.press_talk()
    assert not rec.opened and ann.log[-1] == "release"


def test_ssn_discarded_without_repeating(rig):
    for said in (SSN, "my number is 000 12 3456", "zero zero zero one two three four five six"):
        rig.reco.text = said
        rig.v.press_talk()
        rig.rec.voice = [True]
        rig.v.press_talk()
    assert rig.got == [] and rig.ann.said == [voice.SSN_DISCARDED] * 3
    assert not any(c.isdigit() for c in voice.SSN_DISCARDED)


def test_spoken_digit_words_are_ssn():
    assert voice.looks_like_ssn("one two three four five six seven eight nine")
    assert voice.looks_like_ssn("oh oh oh, one two, three four five six")
    assert not voice.looks_like_ssn("three oh one five five five zero one four two")
    assert not voice.looks_like_ssn("I worked there for ten years")


def test_nothing_written_to_disk(rig, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmpdir))
    for text in ("hello", "", SSN):
        rig.reco.text = text
        rig.v.press_talk()
        rig.v.press_talk()
    rig.v.press_talk()
    rig.v.block()
    assert os.listdir(tmp_path) == ["tmp"] and os.listdir(tmpdir) == []


@pytest.mark.parametrize("said,cmd", [
    ("yes", "yes"), ("Yes.", "yes"), ("No!", "no"), ("repeat", "repeat"), ("Details", "details"),
    ("skip", "skip"), ("go back", "go back"), ("Go back, please", "go back"),
    ("change answer", "change answer"), ("Please pause", "pause"), ("resume", "resume"), ("STOP", "stop"),
])
def test_commands(said, cmd):
    assert parse_command(said) == cmd


@pytest.mark.parametrize("said", [
    "yes I worked there", "no thanks", "please", "", "go", "back", "stop it now", "yes yes",
    "submit", "skipping", "change", "I said yes",
])
def test_near_miss_commands(said):
    assert parse_command(said) is None


def test_submit_phrase():
    assert is_submit_phrase("Submit application.")
    assert is_submit_phrase("please submit application")
    for said in ("yes", "submit", "application", "submit the application", "yes submit application", ""):
        assert not is_submit_phrase(said)


@pytest.mark.parametrize("said,kind,want", [
    ("sam at example dot com", "email", "sam@example.com"),
    ("Sam Lee dash Jones at example dot com.", "email", "samlee-jones@example.com"),
    ("three oh one five five five zero one four two", "phone", "301-555-0142"),
    ("three oh one five five five", "phone", "301555"),
    ("https colon slash slash example dot com slash jobs", "link", "https://example.com/jobs"),
    ("four two", "number", "42"),
    ("three point five", "number", "3.5"),
    ("two zero two five dash zero six", "date", "2025-06"),
    ("June two zero two four", "date", "june 2024"),
    ("hello there", "name", "hello there"),
])
def test_spoken_to_text(said, kind, want):
    assert spoken_to_text(said, kind) == want


def test_spell_out():
    assert spell_out("sam@ex.com") == "s a m at e x dot c o m"
    assert spell_out("Sam Lee") == "S a m, L e e"
    assert spell_out("2025-06") == "2 0 2 5 dash 0 6"
    assert spell_out("example.com/jobs") == "e x a m p l e dot c o m slash j o b s"


@pytest.fixture
def prompts(monkeypatch):
    asked, answers = [], []
    mod = types.ModuleType("app.prompts")
    mod.ask_yes_no = lambda prompt, text: (asked.append(text), answers.pop(0))[1]
    monkeypatch.setitem(sys.modules, "app.prompts", mod)
    prompt = types.SimpleNamespace(said=[], say=lambda t: prompt.said.append(t))
    return prompt, asked, answers


def test_confirm_yes_spells_email(prompts):
    prompt, asked, answers = prompts
    answers.append(True)
    assert confirm_heard(prompt, "sam at example dot com", "email", prompt.said.append) == "sam@example.com"
    assert asked == ["I heard s a m at e x a m p l e dot c o m. Is that right?"]


def test_confirm_plain_text_not_spelled(prompts):
    prompt, asked, answers = prompts
    answers.append(True)
    assert confirm_heard(prompt, "I led a team", "text", prompt.said.append) == "I led a team"
    assert asked == ["I heard I led a team. Is that right?"]


def test_confirm_two_failures_suggest_keyboard(prompts):
    prompt, asked, answers = prompts
    answers += [False, False]
    tries = iter(["sam at example dot com", "sam at example dot org"])
    assert confirm_heard(prompt, lambda: next(tries), "email", prompt.said.append) is None
    assert len(asked) == 2 and prompt.said == [voice.KEYBOARD]


def test_confirm_second_try_can_succeed(prompts):
    prompt, asked, answers = prompts
    answers += [False, True]
    tries = iter(["one two", "four two"])
    assert confirm_heard(prompt, lambda: next(tries), "number", prompt.said.append) == "42"
    assert prompt.said == []


def test_confirm_no_means_no_value(prompts):
    prompt, asked, answers = prompts
    answers.append(False)
    assert confirm_heard(prompt, "June", "date", prompt.said.append) is None and prompt.said == [voice.KEYBOARD]


def test_silence_is_never_sent_to_the_recogniser(rig):
    rig.reco.text = "Thank you."  # what speech models tend to invent
    rig.v.press_talk()
    rig.v.press_talk()
    assert rig.reco.calls == 0 and rig.got == [] and rig.ann.said == [NO_ANSWER]


def test_microphone_is_closed_even_if_stopping_fails():
    closed = []

    class Stream:
        def stop(self): raise OSError("device gone")
        def close(self): closed.append(True)

    rec = voice.Recorder()
    rec._stream = Stream()
    with pytest.raises(OSError):
        rec.stop()
    assert closed == [True]
