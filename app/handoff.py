"""The user types a private value straight into the page. The app never sees it.

While this runs, nothing reads page content: only the control's type, whether it is
still visible, and verifier.user_enters_state's two booleans.
"""

import ctypes
import time
from ctypes import wintypes
from typing import Literal

from playwright.sync_api import Error as PlaywrightError

from app import announcer as messages
from app.prompts import Question
from app.reader import FieldGone, find
from app.verifier import user_enters_state

Outcome = Literal["entered", "skipped", "stopped", "not_confirmed", "submitted_by_user"]

_MS = 800
_KINDS = {"ssn": "Social Security number", "ssn_pattern": "Social Security number",
          "password": "password", "password_input": "password", "bank": "bank details",
          "one_time_code": "one-time code", "government_id": "government ID number"}
GO, STOP, CONTINUE = "Go to field", "Stop", "Continue"
BACK, LEAVE = "Go back to the field", "Leave it and continue"
ALT_TAB = "Press Alt+Tab to reach the browser."
FAILED = "The hand-over for a private field failed."
GUARD_NOTICE = ("While you type, I turn off Enter and form submission in the browser. "
                "When you have finished, press the Done hotkey, or come back here and choose Done.")
RESTORE = "If you turned off typed characters, press NVDA+2 to turn them back on."

# Listeners live only in this closure: no globals and no attributes. The only thing
# looked at is whether a key is Enter; nothing is kept. Returns the remover.
_GUARD = """els => {
  const roots = new Set([window, ...els.map(e => e.getRootNode()).filter(r => r !== document)]);
  const block = e => { e.preventDefault(); e.stopImmediatePropagation(); };
  const enter = e => {
    if (e.key !== "Enter") return;
    const t = e.composedPath()[0];
    if (t.localName === "input" && !["button", "submit", "reset", "image", "file"].includes(t.type)) block(e);
  };
  const keys = ["keydown", "keypress", "keyup"];
  keys.forEach(k => window.addEventListener(k, enter, true));
  roots.forEach(r => r.addEventListener("submit", block, true));
  // form.submit() fires no event, so the method itself is swapped out
  const proto = HTMLFormElement.prototype, original = proto.submit, off = () => {};
  proto.submit = off;
  return () => {
    keys.forEach(k => window.removeEventListener(k, enter, true));
    roots.forEach(r => r.removeEventListener("submit", block, true));
    if (proto.submit === off) proto.submit = original;
  };
}"""


class HandoffError(Exception):
    """Fixed text only: Playwright errors can contain field values."""


def kind_of(field) -> str:
    return _KINDS.get(field.sensitivity_reason.removeprefix("rule:"), "private information")


def private_entry(page, fields, *, domain, prompt, say, voice=None, switch, should_stop) -> Outcome:
    """fields: one Field, or all boxes of one split number. say: like Announcer.say(text, urgent=False)."""
    fields = list(fields) if isinstance(fields, (list, tuple)) else [fields]
    kind = kind_of(fields[0])
    optional = not any(f.required for f in fields)
    warned = failed = submitted = posted = navigated = False
    removers, watched = [], [page.main_frame]
    outcome = "not_confirmed"

    def on_navigation(frame):
        nonlocal navigated
        navigated = navigated or frame in watched

    def on_request(request):
        nonlocal posted
        posted = posted or request.method in ("POST", "PUT", "PATCH")

    def ask(text, kind_="choice", options=(), can_skip=False):
        """The chosen option, "done", "skip" or "stop"."""
        q = Question(text=text, kind=kind_, options=list(options), can_skip=can_skip, voice_allowed=False)
        while not should_stop():
            a = prompt.ask(q)
            if should_stop() or a.action == "stop" or a.value == STOP:
                break
            if a.action == "skip" and can_skip:
                return "skip"
            if a.action == "done" and kind_ == "handoff":
                return "done"
            if a.action == "answer" and a.value in options:
                return a.value
        return "stop"

    def gone():
        try:
            return not all(find(page, f).first.is_visible() for f in fields)
        except (FieldGone, PlaywrightError):
            return True

    def guard():
        boxes = {}
        for f in fields:
            handle = find(page, f).element_handle(timeout=_MS)
            boxes.setdefault(handle.owner_frame(), []).append(handle)
        boxes.setdefault(page.main_frame, [])
        watched.extend(boxes)
        for frame, handles in boxes.items():
            removers.append(frame.evaluate_handle(_GUARD, handles))
        page.on("framenavigated", on_navigation)
        page.on("request", on_request)

    def problem_text(bad):
        if len(fields) == 1:
            return f"The {kind} box has a problem: it is empty or the page shows an error."
        names = ", and ".join(f"box {i} of {len(fields)}, {fields[i - 1].label}" for i in bad)
        return f"There is a problem with {names}: empty, or the page shows an error."

    def entry():
        nonlocal warned
        say(messages.sensitive_stop(kind, domain, not optional), urgent=True)
        choice = ask(f"Your {kind}: go to the field?", options=(GO, STOP), can_skip=optional)
        if choice != GO:
            return "skipped" if choice == "skip" else "stopped"
        plain = [find(page, f).evaluate("e => !(e.localName === 'input' && e.type === 'password')",
                                        timeout=_MS) for f in fields]
        if any(plain):
            warned = True
            if ask(f"This is not a password box, so NVDA may speak or braille each character of your "
                   f"{kind}. Use headphones. NVDA+2 turns speaking typed characters off and on. Continue?",
                   options=(CONTINUE, STOP)) != CONTINUE:
                return "stopped"
        if len(fields) > 1:
            say(f"Your {kind} is split into {len(fields)} boxes.")
        say(GUARD_NOTICE)
        guard()  # before the field gets focus
        target = 0
        while True:
            if should_stop():
                return "stopped"
            switched = switch.to_browser()
            find(page, fields[target]).focus(timeout=_MS)
            if not switched:
                say(ALT_TAB)
            if ask(f"Type your {kind} in the browser, then press Done.", "handoff") != "done":
                return "stopped"
            switch.to_app()
            page.wait_for_timeout(200)  # lets a navigation that is under way arrive
            if navigated or gone():
                return "not_confirmed"
            for f in fields:  # many sites validate only when a box loses focus
                find(page, f).evaluate("e => { e.focus(); e.blur(); }", timeout=_MS)
            page.wait_for_timeout(500)
            if navigated or gone():
                return "not_confirmed"
            states = [user_enters_state(page, f) for f in fields]
            bad = [i for i, (filled, error) in enumerate(states, 1) if error or not filled]
            if not bad:
                return "entered"
            text = problem_text(bad)
            say(text, urgent=True)
            choice = ask(f"{text} What now?", options=(BACK, LEAVE, STOP),
                         can_skip=optional and not any(filled for filled, _ in states))
            if choice != BACK:
                return {"skip": "skipped", LEAVE: "not_confirmed"}.get(choice, "stopped")
            target = bad[0] - 1

    try:
        if voice:
            voice.block()
        outcome = entry()
    except FieldGone:
        outcome = "not_confirmed"
    except Exception:
        failed = True
    finally:
        try:
            if removers:
                try:
                    page.wait_for_timeout(200)  # delivers events queued while the user typed
                    # a request alone may be autosave or analytics; with the field gone it was a submit
                    submitted = navigated or (posted and gone())
                except PlaywrightError:
                    submitted = navigated
                for remover in removers:
                    try:
                        remover.evaluate("remove => remove()")
                        remover.dispose()
                    except PlaywrightError:
                        pass  # that document is gone, and the guard with it
                for event, handler in (("framenavigated", on_navigation), ("request", on_request)):
                    try:
                        page.remove_listener(event, handler)
                    except KeyError:
                        pass  # the guard failed before this listener was added
            if warned:
                say(RESTORE)
        finally:
            if voice:
                voice.unblock()
    if submitted:
        return "submitted_by_user"
    if failed:
        raise HandoffError(FAILED)  # outside the except block, so the cause is not attached
    return outcome


class WindowSwitch:
    """Windows: brings the browser or the app forward, and says whether it really happened."""

    def __init__(self, page, app_hwnd, user32=None):
        self._page, self._app, self._user32 = page, app_hwnd, user32
        self._proc = None

    def _api(self):
        if self._proc is None:  # lazy: WinDLL exists only on Windows
            u = self._user32 = self._user32 or ctypes.WinDLL("user32", use_last_error=True)
            factory = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
            self._proc = factory(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
            for name, args, result in (
                ("GetForegroundWindow", [], wintypes.HWND),
                ("SetForegroundWindow", [wintypes.HWND], wintypes.BOOL),
                ("EnumWindows", [self._proc, wintypes.LPARAM], wintypes.BOOL),
                ("GetWindowTextW", [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
                ("IsWindowVisible", [wintypes.HWND], wintypes.BOOL),
            ):
                fn = getattr(u, name)
                fn.argtypes, fn.restype = args, result
        return self._user32

    def _bring(self, hwnd) -> bool:
        u = self._api()
        u.SetForegroundWindow(hwnd)
        for _ in range(10):
            if u.GetForegroundWindow() == hwnd:
                return True
            time.sleep(0.05)
        return False

    def to_browser(self) -> bool:
        u = self._api()
        try:
            self._page.bring_to_front()
            title = self._page.title()
        except PlaywrightError:
            return False
        found = []

        def look(hwnd, _):
            text = ctypes.create_unicode_buffer(512)
            u.GetWindowTextW(hwnd, text, 512)
            if (hwnd != self._app and u.IsWindowVisible(hwnd)
                    and (text.value == title or text.value.startswith(title + " - "))):
                found.append(hwnd)
            return True

        if title:
            u.EnumWindows(self._proc(look), 0)
        # two windows with this title: guessing could put the user in the wrong one
        return len(found) == 1 and self._bring(found[0])

    def to_app(self) -> bool:
        return self._bring(self._app)


class FakeSwitch:
    def __init__(self, ok=True):
        self.ok, self.calls = ok, []

    def to_browser(self) -> bool:
        self.calls.append("browser")
        return self.ok

    def to_app(self) -> bool:
        self.calls.append("app")
        return self.ok
