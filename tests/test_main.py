"""The real program wiring with a window driven by code, real Chromium and the practice forms."""

import json
import threading
import time
import tomllib
import urllib.request
from pathlib import Path

import pytest
import wx

from app import main as app_main
from app import receipt, storage, user_profile
from app.announcer import FakeOutput
from app.prompts import Answer, Question
from app.runner import Runner
from practice_forms.server import start_servers

FORMS = Path(__file__).resolve().parent.parent / "practice_forms"
PORT = 18905
SECRET = "000-12-3456"
EXPECTED = json.loads((FORMS / "a" / "expected.json").read_text())


@pytest.fixture(scope="module")
def srv():
    patch = pytest.MonkeyPatch()
    patch.setattr(user_profile, "_TEST_HOSTS", {f"127.0.0.1:{PORT}", f"localhost:{PORT + 1}"})
    s = start_servers(PORT, PORT + 1)
    yield s
    s.stop()
    patch.undo()


@pytest.fixture(autouse=True)
def fake_system(tmp_path, monkeypatch, srv):
    srv.reset()
    monkeypatch.setenv("ACCESSIBLEAPPLY_DATA", str(tmp_path / "data"))
    monkeypatch.setattr(storage, "protect", lambda b: b[::-1])
    monkeypatch.setattr(storage, "unprotect", lambda b: b[::-1])
    monkeypatch.setattr(app_main, "read_key", lambda: None)  # never the real credential store


def sent(srv):
    return json.loads(urllib.request.urlopen(srv.url + "/submissions").read())


class Window:
    """What the program uses of AppWindow. Replies come from a table; the menu from a list."""

    def __init__(self, menu, replies=()):
        self.menu, self.replies = list(menu), list(replies)
        self.asked, self.messages = [], []
        self.question_id, self.paused, self.run_active, self.program = 0, False, False, None
        self.table = [("Is that right?", True), ("Do you want to continue?", True), ("Submit to", True),
                      ("hear every answer", False), ("Save this answer", False), ("Continue", True),
                      ("What next?", "Stop"), ("authorized to work in this country", "Yes, authorized"),
                      ("authorized to work here", "Yes"), ("privacy policy", True),
                      ("Why do you want", "I enjoy making products easier to use.")]

    def ask(self, q, error=""):
        self.asked.append(q.text)
        self.question_id += 1
        assert len(self.asked) < 80, f"asking in circles: {q.text!r}"
        if q.text == "What would you like to do?":
            if not self.menu:
                return Answer(value="Quit")
            item = self.menu.pop(0)
            return Answer(value=item() if callable(item) else item)
        for i, (fragment, reply) in enumerate(self.replies + self.table):
            if fragment in q.text:
                reply = reply() if callable(reply) else reply
                return reply if isinstance(reply, Answer) else Answer(value=reply)
        raise AssertionError(f"Unexpected question: {q.text!r}")

    def add_message(self, text):
        self.messages.append(text)

    def set_status(self, text):
        pass

    def close_soon(self):
        pass

    def said(self, fragment):
        return sum(fragment in m for m in self.messages)


def saved_profile(tmp_path):
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF-1.4 fake")
    profile = user_profile.Profile(
        contact={"first_name": "Maya", "last_name": "Testerson", "email": "maya.testerson@example.com",
                 "phone": "301-555-0142", "address": {"country": "Canada"}},
        files={"resume": str(resume)}, work=[{"employer": "Sample Widgets Inc", "title": "Support Specialist"}],
        education=[{"school": "Example State University", "degree": "BA Communication"}])
    (tmp_path / "data").mkdir(exist_ok=True)
    user_profile.save_profile(profile, tmp_path / "data" / "profile.bin")


def program(tmp_path, window, output=None):
    p = app_main.Application(output=output or FakeOutput(), receipts=tmp_path / "receipts",
                             practice=True, headless=True)
    p.attach(window)
    window.program = p
    return p


def work(p):
    """work() on its own thread, as in the app; a hang fails instead of blocking the run."""
    t = threading.Thread(target=p.work, daemon=True)
    t.start()
    t.join(40)
    hung = t.is_alive()
    p.quitting.set()
    p.announcer.close()
    assert not hung, p.window.messages


def link(srv):
    return ("Paste the job link", srv.url + "/a/")


def test_whole_run_reaches_the_server_once_and_a_second_job_follows(tmp_path, srv):
    saved_profile(tmp_path)
    window = Window(["Apply to a job", "Apply to a job"], [link(srv), ("apply again", False)])
    work(program(tmp_path, window))
    assert sent(srv) == [EXPECTED["submission"]], window.messages
    assert window.said("To read the receipt")
    assert window.said("Anyone who can open that folder") == 1
    assert any("apply again" in q for q in window.asked)  # the second job remembered the first
    assert window.said("fixed rules only")
    assert list((tmp_path / "receipts").glob("*/receipt.html"))
    assert not window.run_active and not (tmp_path / "data" / "signins").exists()


def test_stop_ends_the_job_waits_for_start_then_takes_another(tmp_path, srv):
    saved_profile(tmp_path)

    def stop():
        window.program.commands.stop()
        threading.Timer(1.5, window.program.commands.start).start()
        return Answer(action="stop")

    starts = iter([True, False])
    window = Window(["Apply to a job", "Apply to a job"],
                    [link(srv), ("Is that right?", lambda: next(starts)), ("Do you want to continue?", stop)])
    work(program(tmp_path, window))
    assert window.said("Press Start to go back to the menu"), window.messages
    assert sum("Is that right?" in q for q in window.asked) == 2  # the second job did begin
    assert sent(srv) == []


def test_browser_closed_during_a_run(tmp_path, srv):
    saved_profile(tmp_path)

    def close():
        window.program.runner.page.context.browser.close()
        return True

    window = Window(["Apply to a job"], [link(srv), ("Do you want to continue?", close)])
    work(program(tmp_path, window))
    assert window.said("browser closed") and sent(srv) == []
    assert window.asked[-1] == "What would you like to do?"


@pytest.mark.parametrize("where", ["run", "launch"])
def test_exception_in_the_worker_says_only_its_type(tmp_path, srv, monkeypatch, capsys, where):
    saved_profile(tmp_path)

    def boom(*a, **k):
        raise RuntimeError(f"the value was {SECRET}")

    if where == "run":
        monkeypatch.setattr(Runner, "run", boom)
    else:
        monkeypatch.setattr(app_main.Application, "_launch", boom)
    window = Window(["Apply to a job"], [link(srv)])
    work(program(tmp_path, window))
    out = capsys.readouterr()
    assert window.said("RuntimeError") and not window.run_active
    assert SECRET not in " ".join(window.messages) + out.out + out.err
    assert window.asked[-1] == "What would you like to do?"


def test_insecure_links_are_refused_without_practice_mode(tmp_path, srv):
    saved_profile(tmp_path)
    links = iter([Answer(value=srv.url + "/a/"), Answer(action="back")])
    window = Window(["Apply to a job"], [("Paste the job link", lambda: next(links))])
    p = program(tmp_path, window)
    p.practice = False
    work(p)
    assert window.said("I can’t open that as a secure job link.") and sent(srv) == []


def test_first_start_runs_the_interview_and_saves(tmp_path):
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF-1.4 fake")
    window = Window([], [
        ("18 years old", True), ("first name", "Maya"), ("last name", "Testerson"),
        ("What name should I use", ""), ("email address", "maya@example.com"), ("phone number", "301-555-0142"),
        ("city", "Rockville"), ("state do you live", "Maryland"), ("postal", "20850"), ("country do you live", "USA"),
        ("resume file", str(resume)), ("employer", "none"), ("most recent school", "none"),
        ("applying for work", "USA"), ("authorized to work in USA", True), ("need sponsorship", False),
        ("LinkedIn", ""), ("GitHub", ""), ("portfolio", ""), ("Is all of this correct", True)])
    work(program(tmp_path, window))
    assert user_profile.load_profile(tmp_path / "data" / "profile.bin").contact.first_name == "Maya"


def test_delete_all_needs_a_yes(tmp_path):
    saved_profile(tmp_path)
    run = tmp_path / "receipts" / "a run"
    run.mkdir(parents=True)
    (run / receipt._MARKER).touch()
    mine = tmp_path / "receipts" / "my own folder"
    mine.mkdir()

    window = Window(["Delete all data"], [("cannot be undone", False)])
    work(program(tmp_path, window))
    assert (tmp_path / "data" / "profile.bin").exists() and run.exists()
    window = Window(["Delete all data"], [("cannot be undone", True)])
    work(program(tmp_path, window))
    assert not (tmp_path / "data").exists() and not run.exists() and mine.exists()


def test_settings_are_written_and_bad_config_asks(tmp_path):
    saved_profile(tmp_path)
    window = Window(["Settings", "Settings"], [
        ("Which setting", "Turn drafting on"), ("Turn it on?", True)])
    work(program(tmp_path, window))
    window = Window(["Settings"], [("Which setting", "Change a hotkey"), ("Which hotkey", "talk"),
                                   ("new keys for talk", "Ctrl+Alt+F5")])
    work(program(tmp_path, window))
    config = tomllib.loads((tmp_path / "data" / "config.toml").read_text())
    assert config == {"drafting": True, "hotkeys": {"talk": "Ctrl+Alt+F5"}}
    (tmp_path / "data" / "config.toml").write_text("confidence = 7")
    window = Window(["Apply to a job"], [("default settings", False)])
    work(program(tmp_path, window))
    assert window.said("confidence") and window.menu == ["Apply to a job"]


def test_no_nvda_shows_the_message_and_waits(tmp_path):
    saved_profile(tmp_path)
    output = FakeOutput()
    output.running = False

    def start_nvda():
        output.running = True
        return Answer(action="done")

    window = Window([], [("NVDA is not running", start_nvda)])
    work(program(tmp_path, window, output))
    assert window.said(app_main.NO_NVDA) == 1 and window.asked[-1] == "What would you like to do?"


def test_sign_in_is_saved_only_after_yes_and_never_after_a_private_entry(tmp_path):
    saved_profile(tmp_path)
    window = Window([], [("Save your sign-in", True)])
    p = program(tmp_path, window)

    class Context:
        def storage_state(self):
            return {"cookies": [{"name": "s", "value": "v", "domain": "jobs.example.com", "path": "/"}]}

    page = type("P", (), {"url": "https://jobs.example.com/login"})()
    watch = app_main._Watch(window)
    watch.runner = type("R", (), {"_private": False, "page": page})()
    window.replies = [("sign in", Answer(action="done"))]
    watch.ask(Question(text="This page needs you to sign in. Press Done.", kind="handoff"))
    assert watch.signed_in_on == "jobs.example.com"
    watch.signed_in_on, window.asked[:] = None, []
    path = app_main.signins._path("jobs.example.com")
    p._offer_sign_in(Context(), "jobs.example.com", watch)  # no sign-in happened
    watch.signed_in_on, watch.runner._private = "jobs.example.com", True
    p._offer_sign_in(Context(), "jobs.example.com", watch)
    assert not path.exists() and not window.asked
    watch.runner._private = False
    window.replies = [("Save your sign-in", False)]
    p._offer_sign_in(Context(), "jobs.example.com", watch)
    assert not path.exists()
    window.replies = [("Save your sign-in", True)]
    p._offer_sign_in(Context(), "jobs.example.com", watch)
    assert path.exists() and app_main.signins.load("jobs.example.com")
    p.announcer.close()


def test_talk_passes_the_question_open_when_the_microphone_opened(tmp_path):
    window = Window([])
    heard = []
    window.voice_result = lambda text, qid: heard.append((text, qid))
    p = program(tmp_path, window)

    class Voice:
        is_open = False

        def press_talk(self):
            if self.is_open:
                p._heard("yes")
            self.is_open = not self.is_open

        def tick(self):
            pass

        def block(self):
            self.is_open = False

        def unblock(self):
            pass

    p.voice = voice = Voice()
    t = threading.Thread(target=p.voice_loop, daemon=True)
    t.start()

    def until(cond):
        end = time.monotonic() + 3
        while not cond():
            assert time.monotonic() < end
            time.sleep(0.01)

    window.question_id = 4
    p.commands.talk()
    until(lambda: voice.is_open)
    window.question_id = 5
    p.commands.talk()
    until(lambda: heard)
    assert heard == [("yes", 4)]
    p.commands.talk()
    until(lambda: voice.is_open)
    p.commands.lock()
    until(lambda: not voice.is_open)
    assert window.paused and p.commands.locked
    p.commands.talk()  # ignored while locked
    assert p.commands.talks.empty()
    p.quitting.set()
    t.join(2)
    p.announcer.close()
    assert not t.is_alive()


def test_real_window_opens_quits_and_returns(tmp_path, monkeypatch):
    saved_profile(tmp_path)
    p = app_main.Application(output=FakeOutput(), receipts=tmp_path / "receipts", headless=True)
    app = wx.GetApp() or wx.App(False)
    app.SetExitOnFrameDelete(True)
    closer = threading.Timer(1.0, lambda: wx.CallAfter(p.window.Close))
    closer.start()
    start = time.monotonic()
    p.run()
    assert time.monotonic() - start < 15
    assert p.quitting.is_set() and not [t for t in threading.enumerate() if t.name in ("worker", "voice")]


@pytest.mark.parametrize("typed, stored", [(" made-up-key ", ["made-up-key"]), ("   ", [])])
def test_set_key_stores_without_printing(monkeypatch, capsys, typed, stored):
    import keyring

    saved = []
    monkeypatch.setattr(app_main.getpass, "getpass", lambda prompt: typed)
    monkeypatch.setattr(keyring, "set_password", lambda service, user, key: saved.append(key))
    assert app_main.main(["--set-key"]) == (0 if stored else 1)
    assert saved == stored and "made-up-key" not in "".join(capsys.readouterr())
