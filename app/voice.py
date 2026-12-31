"""Push-to-talk voice input. Audio stays in memory, is never saved, logged or sent anywhere.

The microphone is open only between two presses of Talk (or 3 seconds of silence),
and never while voice is blocked for a field the user enters.
"""

import re
import threading
import time

from app.user_profile import InputError, reject_forbidden

SILENCE_SECONDS = 3.0
RATE = 16000
NO_ANSWER = "I didn’t hear an answer."
BLOCKED = "Voice is off while you enter this answer. Please use the keyboard."
NO_MIC = "I can’t use the microphone, so voice is off. Please use the keyboard."
SSN_DISCARDED = ("That sounded like a Social Security number, so I threw it away. "
                 "I never take those by voice. Please type it yourself.")
KEYBOARD = "I’m having trouble hearing that. Please type it with the keyboard instead."

COMMANDS = {"yes", "no", "repeat", "details", "skip", "go back", "change answer",
            "pause", "resume", "stop"}
_DIGITS = {w: str(i) for i, w in enumerate(
    "zero one two three four five six seven eight nine".split())} | {"oh": "0"}
_SPELLED = {"name", "email", "link", "number", "date", "phone"}


class Recorder:
    """sounddevice microphone. Chunks live in a list and are dropped by stop()."""

    LOUD = 0.01  # RMS level that counts as speech

    def __init__(self):
        self._stream, self._chunks, self._voice = None, [], False

    def start(self):
        import sounddevice  # lazy: not installed everywhere

        self._chunks, self._voice = [], False
        self._stream = sounddevice.InputStream(samplerate=RATE, channels=1, dtype="float32",
                                               callback=self._on_chunk)
        self._stream.start()

    def _on_chunk(self, data, frames, time_info, status):
        self._chunks.append(data.copy())
        if float((data ** 2).mean()) ** 0.5 > self.LOUD:
            self._voice = True

    def has_voice(self) -> bool:
        """True if speech was heard since the last call."""
        heard, self._voice = self._voice, False
        return heard

    def stop(self):
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.stop()
            finally:
                stream.close()  # even a failed stop must not leave the microphone open
        import numpy

        chunks, self._chunks = self._chunks, []
        return numpy.concatenate(chunks)[:, 0] if chunks else numpy.zeros(0, "float32")


class Recognizer:
    """faster-whisper with a small English model, run on this computer."""

    def __init__(self, model="base.en"):
        self._name, self._model = model, None

    def recognize(self, audio) -> str:
        if self._model is None:
            from faster_whisper import WhisperModel  # lazy

            self._model = WhisperModel(self._name, device="cpu", compute_type="int8")
        segments, _ = self._model.transcribe(audio, language="en")
        return " ".join(s.text.strip() for s in segments).strip()


class VoiceInput:
    def __init__(self, announcer, recorder, recognizer, clock=time.monotonic, sound=None,
                 on_result=None):
        self._ann, self._rec, self._reco = announcer, recorder, recognizer
        self._clock, self._sound_fn, self.on_result = clock, sound, on_result
        self._lock = threading.RLock()
        self._open = self._blocked = self._dead = self._told = self._heard = False
        self._last_voice = 0.0

    @property
    def is_open(self) -> bool:
        return self._open

    def _sound(self, name):
        try:
            if self._sound_fn:
                self._sound_fn(name)
        except Exception:  # a missing beep must not keep the microphone open
            pass

    def _unavailable(self):
        self._dead = True
        if not self._told:
            self._told = True
            self._ann.say(NO_MIC)

    def block(self):
        with self._lock:
            self._blocked = True
            if self._open:
                self._close(recognise=False)

    def unblock(self):
        with self._lock:
            self._blocked = False

    def press_talk(self):
        with self._lock:
            if self._blocked:
                self._ann.say(BLOCKED)
            elif self._open:
                audio = self._close(recognise=True)
                if audio is not None:
                    self._finish(audio)
            elif not self._dead:
                self._open_mic()

    def _open_mic(self):
        self._ann.stop_speech()
        self._ann.hold()
        try:
            self._sound("open")
            self._rec.start()
        except Exception:
            self._ann.release()
            self._unavailable()
            return
        self._open, self._heard, self._last_voice = True, False, self._clock()

    def tick(self):
        """Call a few times a second while the microphone is open."""
        with self._lock:
            if not self._open:
                return
            if self._rec.has_voice():
                self._heard, self._last_voice = True, self._clock()
            elif self._clock() - self._last_voice >= SILENCE_SECONDS:
                audio = self._close(recognise=True)
                if audio is not None:
                    self._finish(audio)

    def _close(self, recognise):
        """Stop recording and release the messages. Returns the audio to recognise, or None."""
        self._open = False
        audio = None
        try:
            self._heard = self._rec.has_voice() or self._heard
            audio = self._rec.stop()
            self._sound("close")
        except Exception:
            self._unavailable()
        finally:
            self._ann.release()
        return audio if recognise else None

    def _finish(self, audio):
        try:
            # speech models invent words from silence, so silence is never recognised
            text = self._reco.recognize(audio).strip() if self._heard else ""
        except Exception:
            self._unavailable()
            return
        finally:
            del audio  # drop the recording
        if self._blocked:
            return
        if not text:
            self._ann.say(NO_ANSWER)
        elif looks_like_ssn(text):
            self._ann.say(SSN_DISCARDED)
        elif self.on_result:
            self.on_result(text)


def _words(text):
    return re.sub(r"[^\w\s']", " ", text.lower().replace("’", "'")).split()


def parse_command(text):
    """The whole utterance must be one command, ignoring case, punctuation and 'please'."""
    said = " ".join(w for w in _words(text) if w != "please")
    return said if said in COMMANDS else None


def is_submit_phrase(text) -> bool:
    return " ".join(w for w in _words(text) if w != "please") == "submit application"


def looks_like_ssn(text) -> bool:
    """Also catches digits spoken as words, with or without gaps between them."""
    s = re.sub(r"\b(" + "|".join(_DIGITS) + r")\b", lambda m: _DIGITS[m[1]], text.lower())
    s = re.sub(r"(?<=\d)[\s,.\-]+(?=\d)", "", s)
    try:
        reject_forbidden(s)
    except InputError:
        return True
    return False


_SYMBOLS = {
    "email": {"at": "@", "dot": ".", "dash": "-", "hyphen": "-", "underscore": "_"},
    "link": {"dot": ".", "dash": "-", "hyphen": "-", "underscore": "_", "slash": "/", "colon": ":"},
    "number": {"point": ".", "dot": "."},
    "date": {"dash": "-", "slash": "/"},
    "phone": {},
}


def spoken_to_text(text, kind):
    """Turn 'sam at example dot com' into 'sam@example.com'. Unknown kinds pass through.

    shortcut: digits and symbols only, no 'twenty five' style numbers; upgrade if tests with real users need it.
    """
    if kind not in _SYMBOLS:
        return text.strip()
    syms = _SYMBOLS[kind]
    out, prev_glue = "", False
    for tok in text.strip().rstrip(".?!,").lower().replace(",", " ").split():
        piece = _DIGITS.get(tok) or syms.get(tok) or tok
        glue = piece.isdigit() or tok in syms or kind in ("email", "link", "number")
        out += ("" if not out or (glue and prev_glue) or kind in ("email", "link", "number") else " ") + piece
        prev_glue = glue
    if kind == "phone":
        d = re.sub(r"\D", "", out)
        return f"{d[:3]}-{d[3:6]}-{d[6:]}" if len(d) == 10 else d
    return out


_NAMES = {"@": "at", ".": "dot", "-": "dash", "_": "underscore", "/": "slash", ":": "colon",
          "+": "plus", "#": "number sign", "'": "apostrophe"}


def spell_out(value) -> str:
    """'sam@a.com' -> 's a m at a dot c o m'. Words are separated by commas."""
    return ", ".join(" ".join(_NAMES.get(c, c) for c in word) for word in str(value).split())


def confirm_heard(prompt, heard, kind, say):
    """Say what was heard and return it only after a yes.

    heard is a text, or a function that listens again and returns new text (for the second try).
    After two failed tries, suggest the keyboard and return None.
    """
    from app.prompts import ask_yes_no

    tries = 2 if callable(heard) else 1
    for _ in range(tries):
        text = spoken_to_text(heard() if callable(heard) else heard, kind)
        if not text:
            continue
        shown = spell_out(text) if kind in _SPELLED else text
        if ask_yes_no(prompt, f"I heard {shown}. Is that right?"):
            return text
    say(KEYBOARD)
    return None
