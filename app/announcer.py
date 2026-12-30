"""Speech through NVDA's controller client, plus the fixed message templates.

The Announcer's speech thread is the only code that touches the output.
Templates take no value for user_enters fields, so none can be spoken.
"""

import ctypes
import re
import threading
import time
from collections import deque
from xml.sax.saxutils import escape

PRIORITY_NOW = 2
SYMBOLS_UNCHANGED = -1
NOT_SUPPORTED = 1717
CODES = {
    0: "accepted",
    1717: "not supported by this NVDA version",
    87: "bad SSML or value",
    1223: "synchronous speech was cancelled",
    5: "the focused app is in NVDA sleep mode",
}
_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")


class SpeechError(Exception):
    """Carries the NVDA return code and its meaning, never the message text."""

    def __init__(self, code: int):
        self.code = code
        super().__init__(f"NVDA returned {code}: {CODES.get(code, 'unknown error')}")


class NvdaOutput:
    def __init__(self, dll_path, lib=None):
        self._path, self._lib = dll_path, lib

    def _dll(self):
        if self._lib is None:  # lazy: WinDLL exists only on Windows
            lib = ctypes.WinDLL(self._path)
            self._setup(lib)
            self._lib = lib
        elif not getattr(self, "_ready", False):
            self._setup(self._lib)
        return self._lib

    def _setup(self, lib):
        w, i, b = ctypes.c_wchar_p, ctypes.c_int, ctypes.c_ubyte
        sigs = {
            "testIfRunning": [],
            "speakText": [w],
            "speakSsml": [w, i, i, b],
            "isSpeaking": [ctypes.POINTER(b)],
            "cancelSpeech": [],
            "brailleMessage": [w],
        }
        for name, args in sigs.items():
            fn = getattr(lib, "nvdaController_" + name)
            fn.argtypes, fn.restype = args, ctypes.c_ulong
        self._ready = True

    def _call(self, name, *args, ok=(0,)):
        code = int(getattr(self._dll(), "nvdaController_" + name)(*args))
        if code not in ok:
            raise SpeechError(code)
        return code

    def is_running(self) -> bool:
        return getattr(self._dll(), "nvdaController_testIfRunning")() == 0

    def speak(self, text):
        self._call("speakText", text)

    def speak_urgent(self, text):
        ssml = "<speak>" + escape(_XML_BAD.sub("", text)) + "</speak>"
        code = self._call("speakSsml", ssml, SYMBOLS_UNCHANGED, PRIORITY_NOW, 1, ok=(0, NOT_SUPPORTED))
        if code == NOT_SUPPORTED:
            self.speak(text)

    def is_speaking(self) -> bool:
        flag = ctypes.c_ubyte(0)
        self._call("isSpeaking", ctypes.byref(flag))
        return bool(flag.value)

    def cancel(self):
        self._call("cancelSpeech")

    def braille(self, text):
        self._call("brailleMessage", text)


class FakeOutput:
    """Records (kind, text) calls. Kinds: speak, urgent, braille, cancel."""

    def __init__(self):
        self.running, self.speaking = True, False
        self.calls = []
        self._cond = threading.Condition()

    def _rec(self, kind, text=""):
        with self._cond:
            self.calls.append((kind, text))
            self._cond.notify_all()

    def wait_for(self, n, timeout=3.0):
        """Block until at least n calls are recorded; True if they were."""
        with self._cond:
            return self._cond.wait_for(lambda: len(self.calls) >= n, timeout)

    def is_running(self):
        return self.running

    def is_speaking(self):
        return self.speaking

    def speak(self, text):
        self._rec("speak", text)

    def speak_urgent(self, text):
        self._rec("urgent", text)

    def cancel(self):
        self._rec("cancel")

    def braille(self, text):
        self._rec("braille", text)


class Announcer:
    HISTORY, WAIT_SPEAKING, FIRST_WORKING, NEXT_WORKING = 100, 3.0, 10.0, 30.0

    def __init__(self, output, clock=time.monotonic, on_message=None, on_lost=None):
        self._out, self._clock = output, clock
        self._on_message, self._on_lost = on_message, on_lost
        self._cond = threading.Condition()
        self._urgent, self._routine = deque(), deque()
        self._history = []
        self._held = self._closed = self._lost = self._working = False
        self._next_working = 0.0
        self._thread = threading.Thread(target=self._run, name="speech", daemon=True)
        self._thread.start()

    @property
    def history(self):
        with self._cond:
            return list(self._history)

    def say(self, text, urgent=False):
        with self._cond:
            self._history = (self._history + [text])[-self.HISTORY:]
        if self._on_message:
            self._on_message(text)
        self._enqueue(("say", text), urgent)

    def _enqueue(self, item, urgent):
        with self._cond:
            if self._working:
                self._next_working = self._clock() + self.FIRST_WORKING
            (self._urgent if urgent else self._routine).append(item)
            self._cond.notify_all()

    def repeat(self):
        with self._cond:
            last = self._history[-1] if self._history else None
        if last is not None:
            self._enqueue(("repeat", last), True)

    def stop_speech(self):
        with self._cond:
            self._urgent.appendleft(("cancel", ""))
            self._cond.notify_all()

    def hold(self):
        with self._cond:
            self._held = True

    def release(self):
        with self._cond:
            self._held = False
            self._cond.notify_all()

    def reconnect(self):
        """Try speech again after a loss. Call when the user presses Resume."""
        self._lost = False

    def clear_queue(self):
        with self._cond:
            self._urgent.clear()
            self._routine.clear()

    def start_working(self):
        with self._cond:
            self._working = True
            self._next_working = self._clock() + self.FIRST_WORKING

    def stop_working(self):
        with self._cond:
            self._working = False

    def close(self):
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        if threading.current_thread() is not self._thread:
            self._thread.join(2)

    def _tick(self):
        """Emit 'Still working' if due. Called by the speech loop."""
        with self._cond:
            if not (self._working and self._clock() >= self._next_working):
                return
            self._next_working = self._clock() + self.NEXT_WORKING
        self.say("Still working.")
        with self._cond:  # say() restarts the 10 s timer; keep the 30 s one
            self._next_working = self._clock() + self.NEXT_WORKING

    def _next(self):
        with self._cond:
            while not self._closed:
                # cancel passes a hold: NVDA must go quiet before the microphone records
                cancel = self._urgent and self._urgent[0][0] == "cancel"
                if cancel or (not self._held and (self._urgent or self._routine)):
                    q = self._urgent or self._routine
                    return q.popleft(), q is self._urgent
                self._cond.wait(0.05)
                self._cond.release()
                try:
                    self._tick()
                finally:
                    self._cond.acquire()
        return None

    def _run(self):
        while (got := self._next()) is not None:
            (kind, text), urgent = got
            if self._lost:
                continue
            try:
                if not self._out.is_running():
                    raise SpeechError(-1)
                self._send(kind, text, urgent)
            except Exception:  # never raise on the speech thread
                self._lost = True
                if self._on_lost:
                    self._on_lost()

    def _send(self, kind, text, urgent):
        if kind == "cancel":
            return self._out.cancel()
        if kind == "repeat":
            self._out.cancel()
            urgent = False  # replay as plain speech; the cancel already cleared the voice
        if kind == "say" and not urgent:
            start = self._clock()
            while self._out.is_speaking() and self._clock() - start < self.WAIT_SPEAKING:
                with self._cond:
                    if self._closed:
                        return
                    if self._urgent:  # let it go first; this one waits its turn again
                        self._routine.appendleft((kind, text))
                        return
                    self._cond.wait(0.01)
        (self._out.speak_urgent if urgent else self._out.speak)(text)
        try:
            self._out.braille(text)
        except Exception:  # braille is best effort
            pass


def _s(n, word):
    return f"{n} {word}" + ("" if n == 1 else "s")


def _join(items):
    items = list(items)
    if len(items) <= 2:
        return " and ".join(items)
    return ", ".join(items[:-1]) + ", and " + items[-1]


def start(title, company, domain):
    return f"{title} at {company}, on {domain}. Is that right?"


def page_plan(step, total, section, fields, fillable, questions):
    head = f"Step {step} of {total}" if total else f"Step {step}"
    head += f", {section}." if section else "."
    return (f"{head} {_s(fields, 'field')}. I can fill {fillable} from your profile "
            f"and have {_s(questions, 'question')}.")


def question(text, options=()):
    if not options:
        return text
    return f"{text} The {'option is' if len(options) == 1 else 'options are'} {_join(options)}."


def page_result(groups, filled, answers=(), blanks=(), next_step=None):
    """answers: (label, value) pairs; value None means sensitive, so only 'answered' is said."""
    parts = []
    if filled:
        src = f"your {_join(groups)} " if groups else "your fields "
        parts.append(f"I filled {src}from your profile, {_s(filled, 'field')}.")
    if answers:
        parts.append(f"You answered {len(answers)} yourself.")
        parts += [f"{label}: {'answered' if value is None else value}." for label, value in answers]
    if blanks:
        parts.append(f"{_join(blanks)} {'is' if len(blanks) == 1 else 'are'} blank.")
    parts.append(f"Continue to step {next_step}?" if next_step else "Continue?")
    return " ".join(parts)


def page_error(message, ask=""):
    return " ".join(p for p in (f"The page didn't move on. It says {message.rstrip('.')}.", ask) if p)


def sensitive_stop(kind, domain, required):
    return (f"This page asks for your {kind}. It is marked {'required' if required else 'optional'}. "
            f"The site is {domain}. I can't confirm who runs this site. "
            "I won't enter it or read it.")


def unlabeled_control(guess=None):
    if not guess:
        return "There's a button with no label, and I can't tell what it does."
    return f"There's a button with no label. From the screen, it looks like {guess}. I'm not certain."


def before_submit(answered, company):
    return f"Everything is ready. You answered {_s(answered, 'question')} yourself. Submit to {company}?"


def success(confirmation=None, receipt_saved=True):
    shown = f" The page shows confirmation number {confirmation}." if confirmation else ""
    return f"Submitted.{shown}" + (" Your receipt is saved." if receipt_saved else "")


def unclear():
    return "I pressed Submit, but I can't confirm it went through. I won't press it again."
