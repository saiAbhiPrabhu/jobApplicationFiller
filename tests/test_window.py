"""The real wx event loop, a worker thread and simulated events. No OS keyboard, no NVDA."""

import threading
import time

import pytest
import wx

from app import window as win
from app.config import Hotkeys
from app.prompts import Question
from app.window import AppWindow, HotkeyManager, parse_hotkey


@pytest.fixture(scope="session")
def app():
    a = wx.GetApp() or wx.App(False)
    a.SetExitOnFrameDelete(False)  # tests destroy the only frame many times
    loop = wx.GUIEventLoop()
    with wx.EventLoopActivator(loop):
        a.loop = loop
        yield a


class Commands:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        if name.startswith("_") or name == "switch":
            raise AttributeError(name)
        return lambda: self.calls.append(name)


def pump(app, seconds=0.05):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.loop.DispatchTimeout(5)
        app.ProcessPendingEvents()
        app.loop.ProcessIdle()


def until(app, cond, timeout=3):
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, "timed out"
        pump(app, 0.01)


@pytest.fixture
def frame(app):
    said = []
    f = AppWindow(Commands())
    f.said = said
    f.say = said.append
    f.tick_ms = 20
    f.Show()
    pump(app)
    yield f
    if f:
        f.release()
        f.Destroy()
    pump(app)


class Worker:
    def __init__(self, fn, *args):
        self.result = self.error = None

        def run():
            try:
                self.result = fn(*args)
            except Exception as e:
                self.error = e

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def get(self, app):
        until(app, lambda: not self.thread.is_alive())
        assert self.error is None, self.error
        return self.result


def ask(app, frame, q, error=""):
    w = Worker(frame.ask, q, error)
    until(app, lambda: frame._question == q and frame.answer_control is not None)
    pump(app)
    return w


def walk(w):
    for child in w.GetChildren():
        yield child
        yield from walk(child)


def button(frame, label):
    return next(c for c in walk(frame.answer_panel) if isinstance(c, wx.Button) and c.GetLabel() == label)


def labels(frame):
    return [c.GetLabel() for c in walk(frame.answer_panel) if isinstance(c, wx.Button) and c.IsShown()]


def click(b):
    e = wx.CommandEvent(wx.wxEVT_BUTTON, b.GetId())
    e.SetEventObject(b)
    b.GetEventHandler().ProcessEvent(e)


def yes_no(**kw):
    return Question(text="Continue?", kind="yes_no", **kw)


def test_tab_order_and_labels(app, frame):
    ask(app, frame, Question(text="What is your city?"))
    order = [frame.status, frame.question_text, frame.answer_control,
             *frame.command_buttons.values(), frame.history]
    everything = list(walk(frame.panel))
    positions = [everything.index(c) for c in order]
    assert positions == sorted(positions)
    assert [b.GetLabel() for b in frame.command_buttons.values()] == [
        "Start", "Pause/Resume", "Repeat", "Details", "Change answer", "Skip field",
        "Go to field", "Talk", "Done", "Stop"]
    assert frame.status.GetName() == "Status" and frame.question_text.GetName() == "Question"
    assert not frame.status.IsEditable() and not frame.question_text.IsEditable()
    assert frame.history.GetName() == "Message history"
    for c in (frame.status, frame.question_text):
        assert c.AcceptsFocusFromKeyboard()
        c.SetFocus()
        assert wx.Window.FindFocus() == c
    assert frame.answer_control.GetName() == "What is your city?"
    before = frame.answer_control.GetPrevSibling()
    assert isinstance(before, wx.StaticText) and before.GetLabelText() == "What is your city?"
    for c in walk(frame):
        if isinstance(c, (wx.Button, wx.TextCtrl, wx.ListBox)):
            assert c.GetName() and c.GetName() not in ("button", "text", "listBox")
    assert frame.said == []  # the question is a control label, not speech


def test_command_buttons_call_commands(app, frame):
    for b in frame.command_buttons.values():
        click(b)
    assert frame.commands.calls == ["start", "toggle_pause", "repeat", "details", "change_answer", "skip",
                                    "go_to_field", "talk", "done", "stop"]


def test_text_answer_skip_and_back_only_when_allowed(app, frame):
    q = Question(text="City?")
    w = ask(app, frame, q)
    assert labels(frame) == ["Answer"] and wx.Window.FindFocus() == frame.answer_control
    frame.answer_control.SetValue("Springfield")
    click(button(frame, "Answer"))
    a = w.get(app)
    assert (a.action, a.value) == ("answer", "Springfield")
    for label, action in (("Skip", "skip"), ("Go back", "back")):
        w = ask(app, frame, Question(text=f"{label}?", can_skip=True, can_go_back=True))
        click(button(frame, label))
        assert w.get(app).action == action


def test_error_keeps_focus_and_typed_text(app, frame):
    q = Question(text="Email?")
    w = ask(app, frame, q)
    control = frame.answer_control
    control.SetValue("sam@example")
    click(button(frame, "Answer"))
    w.get(app)
    frame.status.SetFocus()
    w = ask(app, frame, q, "That email address looks incomplete.")
    assert frame.answer_control == control and control.GetValue() == "sam@example"
    assert wx.Window.FindFocus() == control
    assert "That email address looks incomplete." in frame.question_text.GetValue()


@pytest.mark.parametrize("focus,target", [("no", "No"), ("", "No"), ("review", "Review answers")])
def test_yes_no_default_focus(app, frame, focus, target):
    w = ask(app, frame, yes_no(default_focus=focus))
    assert frame.focus_target.GetLabel() == target
    assert ("Review answers" in labels(frame)) == (focus == "review")
    assert frame.focus_target.GetParent().GetName() == "Continue?"
    click(button(frame, "No"))
    assert w.get(app).value is False


def test_short_choice_is_a_radio_box_with_nothing_chosen(app, frame):
    w = ask(app, frame, Question(text="Pick one", kind="choice", options=["A & B", "C"]))
    radio = frame.answer_control
    assert isinstance(radio, wx.RadioBox) and radio.GetName() == "Pick one" and radio.GetSelection() == 0
    click(button(frame, "Answer"))
    pump(app)
    assert frame.said == [win.CHOOSE_FIRST] and w.thread.is_alive()
    radio.SetSelection(1)
    click(button(frame, "Answer"))
    assert w.get(app).value == "A & B"


def test_long_choice_asks_for_a_search_word_first(app, frame):
    options = [f"Country {i}" for i in range(30)]
    w = ask(app, frame, Question(text="Country?", kind="choice", options=options))
    search = frame.answer_control
    assert isinstance(search, wx.TextCtrl) and "Answer" not in labels(frame)
    assert not frame._extras["list"].IsShown()
    search.SetValue("zzz")
    click(button(frame, "Search"))
    assert not frame._extras["list"].IsShown() and frame.said
    search.SetValue("country 2")
    click(button(frame, "Search"))
    box = frame.answer_control
    assert isinstance(box, wx.ListBox) and box.GetName() == "Country?" and box.GetCount() == 11
    click(button(frame, "Answer"))
    assert w.thread.is_alive()
    box.SetSelection(1)
    click(button(frame, "Answer"))
    assert w.get(app).value == "Country 20"


def test_file_and_handoff(app, frame, monkeypatch):
    w = ask(app, frame, Question(text="Resume file?", kind="file"))
    monkeypatch.setattr(frame, "_pick_file", lambda: None)
    click(button(frame, "Choose file"))
    pump(app)
    assert w.thread.is_alive()
    monkeypatch.setattr(frame, "_pick_file", lambda: "resume.pdf")
    click(button(frame, "Choose file"))
    assert w.get(app).value == "resume.pdf"
    w = ask(app, frame, Question(text="Sign in, then press Done.", kind="handoff"))
    click(frame.command_buttons["done"])
    assert w.get(app).action == "done" and frame.commands.calls == []


def test_stop_releases_and_stays_until_start(app, frame):
    w = ask(app, frame, yes_no())
    click(frame.command_buttons["stop"])
    assert w.get(app).action == "stop" and frame.commands.calls == ["stop"]
    assert Worker(frame.ask, yes_no()).get(app).action == "stop"
    assert Worker(frame.confirm_submit, "Acme").get(app) is False
    click(frame.command_buttons["start"])
    w = ask(app, frame, yes_no())
    assert w.thread.is_alive()


@pytest.mark.parametrize("how", ["close", "destroy"])
def test_closing_releases(app, frame, monkeypatch, how):
    monkeypatch.setattr(frame, "_confirm_close", lambda: True)
    w = ask(app, frame, yes_no())
    frame.Close() if how == "close" else frame.Destroy()
    assert w.get(app).action == "stop"


def test_close_asks_first_and_no_keeps_the_window(app, frame, monkeypatch):
    asked = []
    monkeypatch.setattr(frame, "_confirm_close", lambda: asked.append(1) and False)
    frame.run_active = True
    w = ask(app, frame, yes_no())
    frame.Close()
    pump(app)
    assert asked and frame and w.thread.is_alive()


def test_close_with_no_run_asks_nothing(app, frame, monkeypatch):
    monkeypatch.setattr(frame, "_confirm_close", lambda: pytest.fail("asked"))
    w = ask(app, frame, yes_no())
    frame.Close()
    assert w.get(app).action == "stop"


def test_ask_on_main_thread_is_refused(frame):
    with pytest.raises(RuntimeError):
        frame.ask(yes_no())
    with pytest.raises(RuntimeError):
        frame.confirm_submit("Acme")


def start_submit(app, frame, review=None):
    w = Worker(frame.confirm_submit, "Acme", review)
    until(app, lambda: frame._question is not None)
    return w


def say_yes(app, frame):
    click(button(frame, "Yes"))
    until(app, lambda: frame._counting)


def test_confirm_submit_yes_counts_down(app, frame):
    reviewed = []
    w = start_submit(app, frame, lambda: reviewed.append(threading.current_thread().name))
    click(button(frame, "Review answers"))
    until(app, lambda: reviewed and frame._question is not None)
    assert reviewed != ["MainThread"]
    frame.tick_ms = 100
    began = time.monotonic()
    say_yes(app, frame)
    assert frame.focus_target.GetLabel() == "Cancel"
    assert w.get(app) is True and time.monotonic() - began >= 0.25


@pytest.mark.parametrize("how", ["no", "cancel", "stop", "pause", "close", "voice"])
def test_confirm_submit_false(app, frame, monkeypatch, how):
    monkeypatch.setattr(frame, "_confirm_close", lambda: False)
    frame.tick_ms = 300
    w = start_submit(app, frame)
    if how == "no":
        click(button(frame, "No"))
    else:
        say_yes(app, frame)
        {"cancel": lambda: click(button(frame, "Cancel")),
         "stop": lambda: click(frame.command_buttons["stop"]),
         "pause": lambda: click(frame.command_buttons["toggle_pause"]),
         "close": frame.Close,
         "voice": lambda: frame.voice_result("no", frame.question_id)}[how]()
    assert w.get(app) is False
    pump(app, 1)  # a leftover timer must not bite


def test_history_keeps_selection_and_focus(app, frame):
    for i in range(3):
        frame.add_message(f"m{i}")
    frame.history.SetSelection(1)
    frame.status.SetFocus()
    t = threading.Thread(target=frame.add_message, args=("from a thread",))
    t.start()
    t.join()
    until(app, lambda: frame.history.GetCount() == 4)
    assert frame.history.GetStringSelection() == "m1"
    # None while another program is in front, so wait; a stolen focus would never come back
    until(app, lambda: wx.Window.FindFocus() == frame.status)
    for i in range(96):
        frame.add_message(f"n{i}")
    frame.history.SetSelection(50)
    kept = frame.history.GetStringSelection()
    for i in range(5):
        frame.add_message(f"o{i}")
    assert frame.history.GetCount() == 100 and frame.history.GetStringSelection() == kept
    frame.history.SetSelection(wx.NOT_FOUND)
    frame.add_message("last")
    assert frame.history.GetSelection() == wx.NOT_FOUND


def test_parse_hotkey():
    assert parse_hotkey("Ctrl+Alt+Shift+P") == (wx.MOD_CONTROL | wx.MOD_ALT | wx.MOD_SHIFT, ord("P"))
    assert parse_hotkey("ctrl+f12") == (wx.MOD_CONTROL, 0x7B)
    for bad in ("", "P", "Shift+P", "Ctrl+", "Ctrl+Alt", "Ctrl+Ctrl+P", "Hyper+P", "Ctrl+PP", "Ctrl+F25"):
        with pytest.raises(ValueError, match="Hotkey"):
            parse_hotkey(bad)


def test_register_all(monkeypatch):
    class Frame:
        def RegisterHotKey(self, number, flags, key):
            return key != ord("R")

        def UnregisterHotKey(self, number):
            pass

        def Bind(self, *a, **kw):
            pass

    actions = {n: print for n in ("pause", "repeat", "done", "stop", "talk")}
    manager = HotkeyManager(Frame(), Hotkeys(talk="T"), actions)
    monkeypatch.setattr(win.sys, "platform", "darwin")
    assert manager.register_all() == []
    monkeypatch.setattr(win.sys, "platform", "win32")
    failed = manager.register_all()
    assert [f.split(" (")[1].split(")")[0] for f in failed] == ["repeat", "switch", "talk"]
    assert "needs Ctrl" in failed[-1]
    assert "yes" not in Hotkeys.model_fields


def speak(app, frame, text, question_id=None):
    frame.voice_result(text, frame.question_id if question_id is None else question_id)
    pump(app)


def test_voice_text_is_confirmed_first(app, frame):
    w = ask(app, frame, Question(text="Email?"))
    speak(app, frame, "sam at example dot com")
    assert w.thread.is_alive() and "s a m at e x a m p l e dot c o m" in frame.question_text.GetValue()
    assert frame.focus_target.GetLabel() == "No"
    speak(app, frame, "no")
    assert win.KEYBOARD not in frame.said
    speak(app, frame, "sam at example dot com")
    speak(app, frame, "no")
    assert win.KEYBOARD in frame.said
    speak(app, frame, "sam at example dot com")
    speak(app, frame, "yes")
    assert w.get(app).value == "sam@example.com"


def test_voice_choice_and_commands(app, frame):
    w = ask(app, frame, Question(text="Pick", kind="choice", options=["Full-time", "Part-time"], can_skip=True))
    speak(app, frame, "weekends")
    assert frame.said == [win.NOT_AN_OPTION]
    speak(app, frame, "full time")
    speak(app, frame, "yes")
    assert w.get(app).value == "Full-time"
    w = ask(app, frame, Question(text="Other?", can_skip=True))
    speak(app, frame, "Skip, please.")
    assert w.get(app).action == "skip"
    speak(app, frame, "resume")
    speak(app, frame, "pause")
    speak(app, frame, "pause")
    speak(app, frame, "resume")
    assert frame.commands.calls == ["toggle_pause", "toggle_pause"]


def test_voice_yes_approves_a_page_but_not_submit(app, frame):
    w = ask(app, frame, yes_no(default_focus="no"))
    speak(app, frame, "yes")
    assert w.get(app).value is True
    frame.tick_ms = 20
    w = start_submit(app, frame)
    speak(app, frame, "yes")
    assert frame.said == [win.SAY_SUBMIT] and w.thread.is_alive()
    speak(app, frame, "submit application")
    assert w.get(app) is True


def test_voice_ignored_when_not_allowed(app, frame):
    w = ask(app, frame, yes_no(voice_allowed=False, can_skip=True))
    for text in ("yes", "no", "skip", "something"):
        speak(app, frame, text)
    assert w.thread.is_alive() and frame.said == []
    speak(app, frame, "stop")
    assert w.get(app).action == "stop"


def test_sensitive_value_is_never_shown_or_said(app, frame):
    q = Question(text="Desired salary?", sensitive=True)
    w = ask(app, frame, q)
    speak(app, frame, "98765")
    shown = [frame.question_text.GetValue(), frame.status.GetValue(), *frame.said, *frame.history.GetStrings()]
    assert frame.said == [win.PRIVATE] and not any("9" in s for s in shown)
    control = frame.answer_control
    control.SetValue("98765")
    click(button(frame, "Answer"))
    a = w.get(app)
    assert a.value == "98765" and control.GetValue() == "" and "98765" not in repr(a)


def test_reask_after_voice_or_yes_restores_the_right_control(app, frame):
    q = Question(text="City?")
    w = ask(app, frame, q)
    speak(app, frame, "Springfield")
    speak(app, frame, "yes")
    w.get(app)
    w = ask(app, frame, q, "Try again.")
    assert isinstance(frame.answer_control, wx.TextCtrl) and frame.focus_target == frame.answer_control
    frame.release()
    w.get(app)
    click(frame.command_buttons["start"])
    w = ask(app, frame, yes_no())
    click(button(frame, "Yes"))
    w.get(app)
    ask(app, frame, yes_no(), "Please answer again.")
    assert frame.focus_target.GetLabel() == "No"


def test_a_late_voice_answer_never_reaches_the_next_question(app, frame):
    w = ask(app, frame, yes_no())
    opened_for = frame.question_id  # Talk pressed here
    click(button(frame, "No"))  # answered by keyboard before the speech was recognised
    assert w.get(app).value is False
    w = ask(app, frame, Question(text="Move to the next page?", kind="yes_no"))
    speak(app, frame, "yes", opened_for)
    assert w.thread.is_alive() and frame.said == [win.TOO_LATE]
    speak(app, frame, "stop", opened_for)  # stopping always works
    assert w.get(app).action == "stop"


def test_a_clicked_button_outlives_its_own_click(app, frame):
    w = ask(app, frame, Question(text="Email?"))
    speak(app, frame, "sam at example dot com")
    no = button(frame, "No")
    click(no)  # rebuilds the answer area from inside this button's handler
    assert no and frame.answer_control.GetName() == "Email?"
    pump(app)
    assert not no and w.thread.is_alive()
