"""The wxPython window. It implements UserPrompt: the worker thread asks, the main thread shows.

Every control is a native one, so NVDA reads it. The main thread only runs the window:
`commands` methods must return at once.
"""

import queue
import re
import sys
import threading

import wx

from app.prompts import Answer, Question
from app.voice import KEYBOARD, is_submit_phrase, parse_command, spell_out, spoken_to_text

LIST_LIMIT = 20
HISTORY = 100
COUNTDOWN = 3
NO_CHOICE = "None chosen yet"
CHOOSE_FIRST = "Choose an option first."
NOT_AN_OPTION = "That isn’t one of the options."
PRIVATE = "This answer is private, so I won’t repeat it. Please use the keyboard."
TOO_LATE = "The question changed before I heard that, so I did not use it."
SAY_SUBMIT = "To submit, say “submit application”, or use the Yes button."
# Question has no field type, so the words of the question decide what gets spelled out.
_KINDS = (("email", r"e-?mail"), ("phone", r"phone"), ("link", r"link|url|website|portfolio|github|linkedin"),
          ("date", r"date"), ("number", r"number|zip|postal|salary"), ("name", r"name"))

_MODS = {"ctrl": wx.MOD_CONTROL, "alt": wx.MOD_ALT, "shift": wx.MOD_SHIFT, "win": wx.MOD_WIN}


def parse_hotkey(text: str) -> tuple[int, int]:
    """'Ctrl+Alt+Shift+P' -> (modifier flags, Windows virtual key code)."""
    *mods, key = [p.strip() for p in str(text).split("+")]
    flags = 0
    for m in mods:
        bit = _MODS.get(m.lower())
        if bit is None or flags & bit:
            raise ValueError(f"Hotkey '{text}': '{m}' is not a modifier I can use here. Use Ctrl, Alt, Shift or Win once each.")
        flags |= bit
    if not flags & (wx.MOD_CONTROL | wx.MOD_ALT | wx.MOD_WIN):
        raise ValueError(f"Hotkey '{text}' needs Ctrl, Alt or Win, or it would take over normal typing.")
    key = key.upper()
    if re.fullmatch(r"[A-Z0-9]", key):
        return flags, ord(key)
    if f := re.fullmatch(r"F([1-9]|1[0-9]|2[0-4])", key):
        return flags, 0x70 + int(f[1]) - 1
    raise ValueError(f"Hotkey '{text}' must end in one letter, one digit or F1 to F24.")


class HotkeyManager:
    """Global hotkeys (Windows only). There is deliberately none for Yes."""

    def __init__(self, window, hotkeys, actions: dict):
        self._window, self._hotkeys, self._actions = window, hotkeys, actions
        self._ids = []

    def register_all(self) -> list[str]:
        """Returns a line for each hotkey that does not work, so the user can be told."""
        if sys.platform != "win32":
            return []
        self.unregister_all()
        failed = []
        for number, (name, text) in enumerate(self._hotkeys.model_dump().items(), start=1):
            label = f"{text} ({name})"
            action = self._actions.get(name)
            if action is None:
                failed.append(label)
                continue
            try:
                flags, key = parse_hotkey(text)
            except ValueError as e:
                failed.append(f"{label}: {e}")
                continue
            if not self._window.RegisterHotKey(number, flags, key):
                failed.append(label)
                continue
            self._ids.append(number)
            self._window.Bind(wx.EVT_HOTKEY, lambda event, run=action: run(), id=number)
        return failed

    def unregister_all(self):
        for number in self._ids:
            self._window.UnregisterHotKey(number)
        self._ids = []


class _ReadOnlyText(wx.TextCtrl):
    """Read-only, but still a Tab stop, so it can be reached and read."""

    def AcceptsFocus(self):
        return True

    def AcceptsFocusFromKeyboard(self):
        return True


class AppWindow(wx.Frame):
    """say: how the window's own messages reach the user (Announcer.say); default is the history only."""

    def __init__(self, commands, hotkeys=None, say=None, parent=None):
        super().__init__(parent, title="Job application helper", size=(800, 700))
        self.commands = commands
        self.say = say or self.add_message
        self.tick_ms = 1000
        self.paused = False
        self.run_active = False
        self._lock = threading.Lock()
        self._pending = None  # the queue the worker thread is blocked on
        self._stopped = self._closed = False
        self._question = None  # what the answer area is for
        self.question_id = 0  # goes up with every question shown
        self._counting = False
        self._heard = None  # a voice answer waiting for yes
        self._tries = 0
        self._timer = wx.Timer(self)

        panel = self.panel = wx.Panel(self)
        sizer = wx.BoxSizer(wx.VERTICAL)
        self.status = self._read_only(panel, sizer, "Status")
        self.question_text = self._read_only(panel, sizer, "Question")
        self.question_text.SetMinSize((-1, 100))
        self.answer_panel = wx.Panel(panel)
        self.answer_panel.SetSizer(wx.BoxSizer(wx.VERTICAL))
        sizer.Add(self.answer_panel, 0, wx.EXPAND | wx.ALL, 4)

        buttons = wx.Panel(panel)
        row = wx.WrapSizer()
        self.command_buttons = {}
        for name, label, handler in (
            ("start", "Start", self._start), ("toggle_pause", "Pause/Resume", self._toggle_pause),
            ("repeat", "Repeat", lambda: self.commands.repeat()), ("details", "Details", lambda: self.commands.details()),
            ("change_answer", "Change answer", lambda: self.commands.change_answer()), ("skip", "Skip field", self._skip),
            ("go_to_field", "Go to field", lambda: self.commands.go_to_field()),
            ("talk", "Talk", lambda: self.commands.talk()), ("done", "Done", self._done), ("stop", "Stop", self._stop),
        ):
            self.command_buttons[name] = self._button(buttons, row, label, handler)
        buttons.SetSizer(row)
        sizer.Add(buttons, 0, wx.EXPAND | wx.ALL, 4)

        sizer.Add(wx.StaticText(panel, label="Message history"), 0, wx.LEFT, 4)
        self.history = wx.ListBox(panel, style=wx.LB_SINGLE | wx.LB_HSCROLL)
        self.history.SetName("Message history")
        sizer.Add(self.history, 1, wx.EXPAND | wx.ALL, 4)
        panel.SetSizer(sizer)

        self.hotkeys = None
        if hotkeys is not None:
            actions = {"pause": self._toggle_pause, "repeat": lambda: self.commands.repeat(), "done": self._done,
                       "switch": getattr(commands, "switch", None), "stop": self._stop,
                       "talk": lambda: self.commands.talk()}
            self.hotkeys = HotkeyManager(self, hotkeys, actions)
        self.answer_control = self.focus_target = None
        self.Bind(wx.EVT_TIMER, self._on_tick, self._timer)
        self.Bind(wx.EVT_CLOSE, self._on_close)

    # ----- building blocks

    def _read_only(self, parent, sizer, name):
        sizer.Add(wx.StaticText(parent, label=name), 0, wx.LEFT, 4)
        # multiline even for the one-line status: macOS will not focus a single-line read-only field
        ctrl = _ReadOnlyText(parent, style=wx.TE_READONLY | wx.TE_MULTILINE)
        ctrl.SetName(name)
        sizer.Add(ctrl, 0, wx.EXPAND | wx.ALL, 4)
        return ctrl

    def _button(self, parent, sizer, label, handler):
        b = wx.Button(parent, label=label)
        b.SetName(label)
        b.Bind(wx.EVT_BUTTON, lambda event: handler())
        sizer.Add(b, 0, wx.ALL, 2)
        return b

    def _label(self, text):
        label = wx.StaticText(self.answer_panel)
        label.SetLabelText(text)
        label.Wrap(700)
        self.answer_panel.GetSizer().Add(label, 0, wx.BOTTOM, 2)

    def _add(self, ctrl, name):
        ctrl.SetName(name)
        self.answer_panel.GetSizer().Add(ctrl, 0, wx.EXPAND | wx.ALL, 2)
        return ctrl

    def _group(self, title):
        """A named group, so NVDA reads the question when focus lands on one of its buttons."""
        box = wx.StaticBox(self.answer_panel, label=wx.Control.EscapeMnemonics(title))
        box.SetName(title)
        sizer = wx.StaticBoxSizer(box, wx.HORIZONTAL)
        self.answer_panel.GetSizer().Add(sizer, 0, wx.EXPAND)
        return box, sizer

    def _clear_answer(self):
        # a fresh panel each time: a button must not be destroyed while its own click is handled
        old, self.answer_panel = self.answer_panel, wx.Panel(self.panel)
        self.answer_panel.SetSizer(wx.BoxSizer(wx.VERTICAL))
        self.answer_panel.MoveAfterInTabOrder(old)
        self.panel.GetSizer().Replace(old, self.answer_panel)
        old.Hide()
        wx.CallAfter(lambda: old and old.Destroy())
        self.answer_control = self.focus_target = self._error = None
        self._extras = {}

    def _focus(self, ctrl):
        self.focus_target = ctrl
        ctrl.SetFocus()

    def _relayout(self):
        self.answer_panel.Layout()
        self.panel.Layout()

    # ----- the question (main thread)

    def _build(self, q: Question):
        self._clear_answer()
        self._error = wx.StaticText(self.answer_panel)
        self.answer_panel.GetSizer().Add(self._error)
        extras = self.answer_panel  # parent of Skip and Go back
        row = None
        focus = None
        if q.kind == "yes_no":
            box, row = self._group(q.text)
            extras = box
            if q.default_focus == "review":
                review = self._button(box, row, "Review answers", lambda: self._finish(Answer(action="details")))
            yes = self._button(box, row, "Yes", lambda: self._answered(True))
            no = self._button(box, row, "No", lambda: self._answered(False))
            self.answer_control, focus = yes, review if q.default_focus == "review" else no
        elif q.kind in ("file", "handoff"):
            box, row = self._group(q.text)
            extras = box
            if q.kind == "file":
                self.answer_control = self._button(box, row, "Choose file", self._choose_file)
            else:
                self.answer_control = self._button(box, row, "Done", lambda: self._finish(Answer(action="done")))
        elif q.kind == "choice" and len(q.options) > LIST_LIMIT:
            self._build_search(q)
        elif q.kind == "choice" and q.options:
            self._label(q.text)
            # a radio box always has one selected, so the first entry means "nothing yet"
            radio = wx.RadioBox(self.answer_panel, label=wx.Control.EscapeMnemonics(q.text),
                                choices=[wx.Control.EscapeMnemonics(c) for c in [NO_CHOICE, *q.options]],
                                majorDimension=1, style=wx.RA_SPECIFY_COLS)
            self.answer_control = self._add(radio, q.text)
            self._ok(lambda: self._pick(radio.GetSelection() - 1, q.options))
        else:
            self._label(q.text)
            text = wx.TextCtrl(self.answer_panel, style=wx.TE_PROCESS_ENTER)
            text.Bind(wx.EVT_TEXT_ENTER, lambda event: self._answered(text.GetValue()))
            self.answer_control = self._add(text, q.text)
            self._ok(lambda: self._answered(text.GetValue()))
        if row is None:
            row = wx.BoxSizer(wx.HORIZONTAL)
            self.answer_panel.GetSizer().Add(row)
        if q.can_skip:
            self._extras["skip"] = self._button(extras, row, "Skip", lambda: self._finish(Answer(action="skip")))
        if q.can_go_back:
            self._extras["back"] = self._button(extras, row, "Go back", lambda: self._finish(Answer(action="back")))
        self._relayout()
        self._focus(focus or self.answer_control)

    def _ok(self, handler):
        self._extras["ok"] = self._button(self.answer_panel, self.answer_panel.GetSizer(), "Answer", handler)

    def _build_search(self, q):
        self._label(f"{q.text} Type a search word, then press Enter.")
        search = wx.TextCtrl(self.answer_panel, style=wx.TE_PROCESS_ENTER)
        self.answer_control = self._add(search, q.text)
        found = []
        sizer = self.answer_panel.GetSizer()

        def run():
            word = search.GetValue().strip().casefold()
            matches = [o for o in q.options if word and word in o.casefold()]
            if not matches:
                self.say("No options match. Try another search word.")
                self._focus(search)
                return
            found[:] = matches
            self._extras["list"].Set(matches)
            for c in (self._extras["list"], self._extras["ok"]):
                c.Show()
            self.answer_control = self._extras["list"]
            self._relayout()
            self._focus(self.answer_control)

        search.Bind(wx.EVT_TEXT_ENTER, lambda event: run())
        self._extras["search"] = self._button(self.answer_panel, sizer, "Search", run)
        self._label(q.text)
        box = self._extras["list"] = wx.ListBox(self.answer_panel, style=wx.LB_SINGLE)
        box.SetMinSize((-1, 160))
        self._add(box, q.text)
        box.Bind(wx.EVT_LISTBOX_DCLICK, lambda event: self._pick(box.GetSelection(), found))
        self._ok(lambda: self._pick(box.GetSelection(), found))
        box.Hide()
        self._extras["ok"].Hide()

    def _pick(self, index, options):
        if 0 <= index < len(options):
            self._answered(options[index])
        else:
            self.say(CHOOSE_FIRST)
            self._focus(self.answer_control)

    def _choose_file(self):
        if path := self._pick_file():
            self._finish(Answer(value=path))

    def _pick_file(self):
        with wx.FileDialog(self, self._question.text, style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST) as dialog:
            return dialog.GetPath() if dialog.ShowModal() == wx.ID_OK else None

    def _answered(self, value):
        self._finish(Answer(value=value))

    def _finish(self, answer: Answer):
        """Hand the answer to the waiting thread. Anything late or repeated is dropped."""
        with self._lock:
            waiting, self._pending = self._pending, None
        if waiting is None:
            return
        self._timer.Stop()
        self._counting, self._heard = False, None
        if self._question and self._question.sensitive and isinstance(self.answer_control, wx.TextCtrl):
            self.answer_control.ChangeValue("")
        self._question = None
        waiting.put(answer)

    def _show(self, q, error, waiting):
        if waiting is not self._pending:
            return  # stopped before it could be shown
        same = bool(error) and q == self._shown and self.answer_control is not None
        self._question = self._shown = q
        self.question_id += 1
        self._heard, self._tries = None, 0
        self.question_text.ChangeValue(f"{error}\n{q.text}" if error else q.text)
        if not same:  # after an error keep what the user typed
            self._build(q)
        self._error.SetLabelText(error)
        self._relayout()
        if same:
            self._focus(self.focus_target)  # No stays the default for approvals

    _shown = None

    # ----- called by the worker thread

    def _wait(self, show, *args) -> Answer:
        if wx.IsMainThread():
            raise RuntimeError("The window cannot be asked from the main thread; it would freeze.")
        waiting = queue.Queue()
        with self._lock:
            if self._stopped or self._closed:
                return Answer(action="stop")
            if self._pending is not None:
                raise RuntimeError("A question is already open.")
            self._pending = waiting
            wx.CallAfter(show, *args, waiting)
        return waiting.get()

    def ask(self, question: Question, error: str = "") -> Answer:
        return self._wait(self._show, question, error)

    def confirm_submit(self, company: str, review=None) -> bool:
        """True only after a yes and an uncancelled countdown. review() runs on the calling thread."""
        q = Question(text=f"Submit to {company}?", kind="yes_no", default_focus="review")
        while (a := self.ask(q)).action in ("repeat", "details"):
            if a.action == "details":
                (review or self.commands.details)()
        if a.action != "answer" or a.value is not True:
            return False
        return self._wait(self._countdown, company).action == "done"

    def _countdown(self, company, waiting):
        if waiting is not self._pending:
            return
        text = f"Submitting to {company} in {COUNTDOWN} seconds."
        self._question = self._shown = None
        self._counting, self._left = True, COUNTDOWN
        self.question_text.ChangeValue(text)
        self._clear_answer()
        box, row = self._group(text)
        self.answer_control = self._button(box, row, "Cancel", self._cancel_countdown)
        self._relayout()
        self._focus(self.answer_control)
        self.say(text)
        self._timer.Start(self.tick_ms)

    def _on_tick(self, event):
        if not self._counting:
            return
        self._left -= 1
        if self._left <= 0:
            self._finish(Answer(action="done"))
            self._clear_answer()
        else:
            self.question_text.ChangeValue(f"Submitting in {self._left} seconds.")

    def _cancel_countdown(self):
        if self._counting:
            self._finish(Answer(action="stop"))
            self._clear_answer()
            self.question_text.ChangeValue("Submit cancelled.")
            self.status.SetFocus()
            self.say("Submit cancelled.")

    # ----- safe from any thread

    def add_message(self, text: str):
        if not wx.IsMainThread():
            wx.CallAfter(self.add_message, text)
            return
        if not self:  # already destroyed
            return
        box = self.history
        selected = box.GetSelection()
        box.Append(" ".join(str(text).split()))
        if box.GetCount() > HISTORY:
            box.Delete(0)
            if selected != wx.NOT_FOUND:
                wanted = max(selected - 1, 0)  # same message, one place up
                if box.GetSelection() != wanted:
                    box.SetSelection(wanted)

    def set_status(self, text: str):
        if not wx.IsMainThread():
            wx.CallAfter(self.set_status, text)
        elif self:
            self.status.ChangeValue(text)

    def release(self):
        """Stop: the blocked thread gets "stop", and so does every ask until Start."""
        with self._lock:
            self._stopped = True
            waiting, self._pending = self._pending, None
        if waiting is not None:
            waiting.put(Answer(action="stop"))
        wx.CallAfter(self._after_release)

    def _after_release(self):
        if not self or not self._stopped:
            return
        self._timer.Stop()
        self._counting, self._heard, self._question = False, None, None
        if self.answer_control is not None:
            self._clear_answer()
            self.question_text.ChangeValue("")
            self._relayout()
            self.status.SetFocus()

    def voice_result(self, text: str, question_id: int):
        """question_id: the window's question_id when the microphone opened. An answer that
        arrives after the question has changed is dropped, so a late yes approves nothing."""
        wx.CallAfter(self._voice, text, question_id)

    # ----- commands (main thread)

    def _start(self):
        with self._lock:
            self._stopped = False
        self.paused, self.run_active = False, True
        self.commands.start()

    def _stop(self):
        self.release()
        self.run_active = False
        self.commands.stop()

    def _toggle_pause(self):
        self._cancel_countdown()
        self.paused = not self.paused
        self.commands.toggle_pause()

    def _skip(self):
        if self._question is None:
            self.commands.skip()
        elif self._question.can_skip:
            self._finish(Answer(action="skip"))
        else:
            self.say("You can’t skip this one.")

    def _done(self):
        if self._question is not None and self._question.kind == "handoff":
            self._finish(Answer(action="done"))
        else:
            self.commands.done()

    # ----- voice

    def _voice(self, text, question_id):
        if not self:
            return
        said = parse_command(text)
        q = self._question
        # stopping and pausing are always safe, so they work even where voice answers do not
        if said == "stop":
            self._stop()
        elif said == "pause":
            if not self.paused:
                self._toggle_pause()
        elif self._counting:
            if said == "no":
                self._cancel_countdown()
        elif question_id != self.question_id:
            self.say(TOO_LATE)
        elif q is not None and not q.voice_allowed:
            return
        elif said == "resume":
            if self.paused:
                self._toggle_pause()
        elif said in ("repeat", "details"):
            getattr(self.commands, said)()
        elif said == "change answer":
            self.commands.change_answer()
        elif said == "skip":
            self._skip()
        elif q is None:
            return
        elif said == "go back":
            if q.can_go_back:
                self._finish(Answer(action="back"))
            else:
                self.say("You can’t go back from here.")
        elif self._heard is not None:
            self._voice_confirm(said)
        elif q.kind == "yes_no":
            self._voice_yes_no(q, text, said)
        elif q.kind in ("text", "choice"):
            self._voice_answer(q, text)
        else:
            self.say("Please use the keyboard for this one.")

    def _voice_yes_no(self, q, text, said):
        submit = q.default_focus == "review"
        if said == "no":
            self._answered(False)
        elif submit and is_submit_phrase(text):
            self._answered(True)
        elif submit:
            self.say(SAY_SUBMIT)
        elif said == "yes":
            self._answered(True)
        else:
            self.say("Please say yes or no.")

    def _voice_answer(self, q, text):
        if q.sensitive:
            self.say(PRIVATE)
            return
        kind = next((k for k, words in _KINDS if re.search(rf"\b(?:{words})\b", q.text, re.I)), "")
        value = shown = spoken_to_text(text, kind)
        if q.kind == "choice":
            plain = lambda s: re.sub(r"[\W_]+", "", s).casefold()
            value = shown = next((o for o in q.options if plain(o) == plain(text)), None)
            if value is None:
                self.say(NOT_AN_OPTION)
                return
        elif kind:
            shown = spell_out(value)
        if not value:
            return
        self._heard, self._shown = value, None  # the next ask must rebuild the answer area
        heard = f"I heard {shown}. Is that right?"
        self.question_text.ChangeValue(heard)
        self._clear_answer()
        box, row = self._group(heard)
        self.answer_control = self._button(box, row, "Yes", lambda: self._voice_confirm("yes"))
        no = self._button(box, row, "No", lambda: self._voice_confirm("no"))
        self._relayout()
        self._focus(no)

    def _voice_confirm(self, said):
        if said == "yes":
            self._answered(self._heard)
        elif said == "no":
            self._heard = None
            self._tries += 1
            self.question_text.ChangeValue(self._question.text)
            self._shown = self._question
            self._build(self._question)
            if self._tries >= 2:
                self.say(KEYBOARD)
        else:
            self.say("Please say yes or no.")

    # ----- closing

    def _confirm_close(self) -> bool:
        with wx.MessageDialog(self, "An application is in progress. Close and stop it?", "Close",
                              wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING) as dialog:
            return dialog.ShowModal() == wx.ID_YES

    def _on_close(self, event):
        self._cancel_countdown()  # before the dialog, or the timer would submit behind it
        # not `_pending`: a menu question is open with no application to lose
        if self.run_active and event.CanVeto() and not self._confirm_close():
            event.Veto()
            return
        running = self.run_active or self._pending is not None
        self._shut_down()
        if running:
            self.commands.stop()
        self.Destroy()

    def Destroy(self):
        self._shut_down()  # a blocked thread must not outlive the window
        return super().Destroy()

    def _shut_down(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            waiting, self._pending = self._pending, None
        if waiting is not None:
            waiting.put(Answer(action="stop"))
        self.run_active = False
        self._timer.Stop()
        if self.hotkeys:
            self.hotkeys.unregister_all()
