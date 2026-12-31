"""Cases from the spec that no other test held. Expected values come from the spec."""

import ast
import itertools
import os
import re
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.sync_api import sync_playwright
from test_main import Window, link, program, saved_profile, work
from test_runner import asked, expected, profile, replies, sent
from test_runner_flows import NICK, SKIP, Run, small, two
from test_window import app, ask, frame, speak  # noqa: F401  (fixtures and helpers)

from app import main as app_main
from app import receipt, storage, user_profile, verifier
from app.announcer import FakeOutput
from app.config import Config
from app.policy import classify_control
from app.prompts import Answer, Question
from app.runner import _MOVES, Runner
from app.schemas import State
from practice_forms.server import start_servers

ROOT = Path(__file__).resolve().parent.parent
PORT = 18945 + 1000 * int(os.environ.get("TEST_GROUP", 0))


@pytest.fixture(scope="module")
def srv():
    patch = pytest.MonkeyPatch()
    patch.setattr(user_profile, "_TEST_HOSTS", {f"127.0.0.1:{PORT}", f"localhost:{PORT + 1}"})
    s = start_servers(PORT, PORT + 1)
    yield s
    s.stop()
    patch.undo()


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


@pytest.fixture
def page(browser, srv):
    srv.reset()
    ctx = browser.new_context()
    yield ctx.new_page()
    ctx.close()


@pytest.fixture
def system(tmp_path, monkeypatch):
    monkeypatch.setenv("ACCESSIBLEAPPLY_DATA", str(tmp_path / "data"))
    monkeypatch.setattr(storage, "protect", lambda b: b[::-1])
    monkeypatch.setattr(storage, "unprotect", lambda b: b[::-1])
    monkeypatch.setattr(app_main, "read_key", lambda: None)


# ---- tables taken from the spec ----

DEFAULTS = {  # "Global hotkey" table and "Timing"
    "hotkeys.pause": "Ctrl+Alt+Shift+P", "hotkeys.repeat": "Ctrl+Alt+Shift+R",
    "hotkeys.done": "Ctrl+Alt+Shift+D", "hotkeys.switch": "Ctrl+Alt+Shift+W",
    "hotkeys.stop": "Ctrl+Alt+Shift+S", "hotkeys.talk": "Ctrl+Alt+Shift+T",
    "time_limits.field_fill_s": 5, "time_limits.advance_s": 30, "time_limits.upload_s": 30,
    "time_limits.submit_confirm_s": 30, "time_limits.model_call_s": 20, "time_limits.model_retries": 1,
    "time_limits.max_pages": 30, "confidence": 0.85, "drafting": False,
}


@pytest.mark.parametrize("path,want", DEFAULTS.items())
def test_default_settings(path, want):
    value = Config()
    for part in path.split("."):
        value = getattr(value, part)
    assert value == want


@pytest.mark.parametrize("word,role", [
    ("Send application", "submit"), ("Complete application", "submit"), ("Certify", "submit"),
    ("Proceed", "next"),
])
@pytest.mark.parametrize("where", ["visible", "accessible name"])
def test_each_listed_button_word(word, role, where):
    visible, name = (word, "") if where == "visible" else ("Go", word)
    assert classify_control(visible, name, page_type="step") == role


@pytest.mark.parametrize("question,allowed", [
    ("Why do you want this job?", True), ("How did you hear about us?", True),
    ("Desired salary", False), ("Expected compensation", False),
    ("Create a password", False), ("Bank account number", False), ("Passport number", False),
    ("Gender", False), ("Race or ethnicity", False), ("Disability status", False), ("Veteran status", False),
    ("Date of birth", False), ("I certify that this is true", False), ("Electronic signature", False),
])
def test_which_answers_may_be_saved(question, allowed):
    assert user_profile.can_save_answer(question) is allowed


@pytest.mark.parametrize("question", ["Desired salary", "Gender", "Bank account number", "I certify this is true"])
def test_profile_refuses_a_forbidden_saved_answer(tmp_path, system, question):
    bad = user_profile.Profile(saved_answers=[{"question": question, "answer": "x"}])
    try:
        user_profile.save_profile(bad, tmp_path / "profile.bin")
    except user_profile.InputError:
        pass
    assert not (tmp_path / "profile.bin").exists()


def test_run_state_moves_match_the_spec_table(tmp_path):
    """Spec "Run state". Two differences are on purpose: see the comments."""
    S = State
    table = {
        S.CONFIRMING_JOB: {S.READING},
        S.READING: {S.FILLING, S.REVIEWING, S.USER_CONTROL, S.SUBMITTED},
        S.FILLING: {S.VERIFYING, S.WAITING_FOR_USER},
        S.VERIFYING: {S.FILLING, S.ADVANCING, S.REVIEWING, S.WAITING_FOR_USER},
        S.WAITING_FOR_USER: {S.READING, S.ADVANCING},
        S.USER_CONTROL: {S.READING},
        S.ADVANCING: {S.READING, S.WAITING_FOR_USER},
        S.REVIEWING: {S.SUBMITTING, S.READING},
        S.SUBMITTING: {S.SUBMITTED, S.SUBMIT_UNCLEAR, S.READING},
        S.SUBMIT_UNCLEAR: {S.SUBMITTED, S.SUBMITTING},
        S.PAUSED: {S.READING},
        S.SUBMITTED: set(),
        S.STOPPED: {S.CONFIRMING_JOB},
    }
    table[S.VERIFYING] -= {S.ADVANCING}  # stricter: R30 needs a yes, so it goes through WAITING_FOR_USER
    table[S.ADVANCING] |= {S.SUBMIT_UNCLEAR}  # a Next that turned out to send
    active = set(S) - {S.PAUSED, S.STOPPED, S.SUBMITTED}
    for state in active:  # "Any active state can move to paused or stopped"
        table[state] |= {S.PAUSED, S.STOPPED}
    runner = Runner.__new__(Runner)
    runner.state = type("St", (), {})()
    wrong = []
    for start, end in itertools.product(active | {S.SUBMITTED}, S):
        runner.state.state = start
        try:
            runner._move(end)
            moved = True
        except ValueError:
            moved = False
        if moved != (end in table[start]):
            wrong.append((start.value, end.value, moved))
    assert not wrong
    assert set(_MOVES) >= active


def test_only_the_model_adapters_can_reach_the_network():
    """No telemetry: nothing outside app/models imports a network library."""
    banned = ("requests", "httpx", "urllib.request", "urllib3", "socket", "http.client", "smtplib",
              "ftplib", "aiohttp", "websockets")
    found = []
    for path in (ROOT / "app").rglob("*.py"):
        if path.parent.name == "models":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [f"{node.module}.{a.name}" for a in node.names] if isinstance(node, ast.ImportFrom) else []
            found += [(path.name, n) for n in names if any(n == b or n.startswith(b + ".") for b in banned)]
    assert not found


# ---- the program: menu, lock, NVDA, browser ----

def test_first_start_with_a_no_keeps_nothing(tmp_path, system):
    window = Window(["Apply to a job"], [("18 years old", False)])
    work(program(tmp_path, window))
    assert not (tmp_path / "data" / "profile.bin").exists()
    assert not any("Paste the job link" in q for q in window.asked)


@pytest.mark.parametrize("blocker", ["lock cannot be watched", "NVDA stopped"])
def test_apply_is_refused(tmp_path, system, blocker):
    saved_profile(tmp_path)
    output = FakeOutput()

    def apply():
        if blocker == "NVDA stopped":
            output.running = False
        return "Apply to a job"

    window = Window([apply])
    p = program(tmp_path, window, output)
    p.lock_watched = blocker != "lock cannot be watched"
    work(p)
    assert not any("Paste the job link" in q for q in window.asked)
    want = app_main.NO_LOCK_WATCH if blocker == "lock cannot be watched" else "NVDA is not running"
    assert window.said(want) == 1


@pytest.mark.parametrize("yes", [False, True])
def test_forget_sign_ins_needs_a_yes(tmp_path, system, yes):
    saved_profile(tmp_path)
    cookie = tmp_path / "data" / "signins" / "a.bin"
    cookie.parent.mkdir()
    cookie.write_bytes(b"1")
    work(program(tmp_path, Window(["Forget sign-ins"], [("Forget every saved sign-in", yes)])))
    assert cookie.exists() is not yes and (tmp_path / "data" / "profile.bin").exists()


@pytest.mark.parametrize("yes", [False, True])
def test_delete_one_receipt_needs_a_yes(tmp_path, system, yes):
    saved_profile(tmp_path)
    one, other = (tmp_path / "receipts" / n for n in ("run one", "run two"))
    for folder in (one, other):
        folder.mkdir(parents=True)
        (folder / receipt._MARKER).touch()
    window = Window([app_main.RECEIPT], [("Which receipt", "run one"), ("Delete the receipt run one", yes)])
    work(program(tmp_path, window))
    assert one.exists() is not yes and other.exists()


def test_speech_check_asks_the_user_to_confirm(tmp_path, system):
    saved_profile(tmp_path)
    output = FakeOutput()
    window = Window([], [("Speech check", Answer(action="done"))])
    p = app_main.Application(output=output, receipts=tmp_path / "receipts", practice=True, headless=True,
                             check_speech=True)
    p.attach(window)
    work(p)
    assert sum("Speech check" in q for q in window.asked) == 1
    assert window.said("Press Enter if you heard this.") == 1


@pytest.mark.parametrize("event", ["lock", "nvda lost"])
def test_lock_and_nvda_loss_pause(tmp_path, system, event):
    cleared = []
    p = program(tmp_path, Window([]))
    p.announcer.clear_queue = lambda: cleared.append(True)
    p.commands.lock() if event == "lock" else p._nvda_lost()
    assert p.commands.paused and p.window.paused
    assert cleared == ([True] if event == "lock" else [])
    p.announcer.close()


@pytest.mark.skipif(sys.platform == "win32", reason="reads the process list with ps")
def test_the_launched_browser_writes_no_crash_dumps(tmp_path, system):
    p = program(tmp_path, Window([]))
    with sync_playwright() as pw:
        b = p._launch(pw)
        procs = [line.split(None, 2) for line in subprocess.run(
            ["ps", "-axww", "-o", "pid=,ppid=,command="], capture_output=True, text=True).stdout.splitlines()]
        mine = {str(os.getpid())}
        for _ in range(4):
            mine |= {pid for pid, parent, _ in procs if parent in mine}
        lines = [cmd for pid, _, cmd in procs if pid in mine and "--headless" in cmd and "--type=" not in cmd]
        b.close()
    p.announcer.close()
    assert lines and all("--disable-breakpad" in line for line in lines)


def test_a_closed_browser_starts_over_from_the_job_link(tmp_path, system, srv):
    srv.reset()
    saved_profile(tmp_path)

    def close_once():
        if sum("Do you want to continue?" in q for q in window.asked) == 1:
            window.program.runner.page.context.browser.close()
        return True

    window = Window(["Apply to a job"], [link(srv), ("Do you want to continue?", close_once)])
    work(program(tmp_path, window))
    assert window.said("browser closed")
    assert sum("Is that right?" in q for q in window.asked) == 2


# ---- the run itself ----

def test_start_notice_says_what_the_site_may_receive(page, srv, tmp_path):
    prompt = replies([("Do you want to continue?", False)])
    Run(page, srv.url + "/a/", tmp_path, prompt)()
    notice = next(q.text for q in prompt.asked if "Do you want to continue?" in q.text)
    assert "uploads" in notice and "partial answers" in notice and "before the final Submit" in notice
    assert sent(srv) == []


def test_submit_is_on_record_before_the_site_gets_it(page, srv, tmp_path):
    url = two(page, srv)
    run = Run(page, url, tmp_path, replies([NICK]))
    seen = []

    def post(route):
        record = run.log.find(url)
        seen.append(record and record["status"])
        route.continue_()

    page.context.route(srv.url + "/a/submit", post)
    run()
    assert seen == ["submit_pressed"], run.history


def test_a_skipped_required_field_stops_the_page(page, srv, tmp_path):
    url = small(page, srv, "<label for=n>Nickname</label><input id=n required><button id=go>Submit</button>",
                "go.onclick = () => send({nickname: val('n')});")
    prompt = replies([("is required", False), ("Nickname", SKIP)])
    run = Run(page, url, tmp_path, prompt)
    run()
    assert asked(prompt, "is required, so the page can't continue") == 1, run.history
    assert asked(prompt, "Submit to") == 0 and sent(srv) == []


def test_the_resume_is_uploaded_before_other_fields(page, srv, tmp_path):
    url = small(page, srv,
                "<label for=first_name>First name</label><input id=first_name>"
                "<div><label for=resume>Resume</label><input type=file id=resume onchange='shown.textContent = this.files[0].name'><p id=shown></p></div><button type=button id=go>Submit</button>",
                "window.order = []; addEventListener('input', e => order.push(e.target.id), true);"
                "go.onclick = () => send({first_name: val('first_name')});")
    run = Run(page, url, tmp_path, replies())
    run()
    assert run.state.state == State.SUBMITTED, run.history
    assert page.evaluate("order[0]") == "resume"


def test_a_difference_on_the_review_page_is_read_aloud(page, srv, tmp_path):
    url = small(page, srv,
                "<p>Step <span id=s>1</span> of 2</p><div id=one><label for=first_name>First name</label><input id=first_name>"
                "<button type=button id=next>Next</button></div>"
                "<div id=two hidden><p>First name: Mara</p><button type=button id=go>Submit</button></div>",
                "next.onclick = () => { one.remove(); two.hidden = false; s.textContent = 2;"
                " document.querySelector('h1').textContent = 'Review your application'; };"
                "go.onclick = () => send({first_name: 'Mara'});")
    prompt = replies([("Submit to", False)])
    run = Run(page, url, tmp_path, prompt)
    run()
    assert asked(prompt, "Continue") >= 1 and page.locator("#two").is_visible() and sent(srv) == []
    assert run.heard("The review page shows Mara for First name.")


REVIEW = [  # label, the answer, what the page shows, is it the same
    ("First name", "Maya", "<dl><dt>First name</dt><dd>Maya</dd></dl>", True),
    ("First name", "Maya", "<dl><dt>First name</dt><dd>Mara</dd></dl>", False),
    ("First name", "Maya", "<p>First name: </p><p>Last name: Maya</p>", False),
    ("First name", "Maya", "<table><tr><th>First name</th><td>Maya</td></tr></table>", True),
    ("First name", "Maya", "<p>First name <button>Edit</button></p><p>Maya</p>", True),
    ("First name", "Maya", "<p>Nothing about it</p>", True),
    ("Phone", "(301) 555-0142", "<p>Phone: 301.555.0142</p>", True),
    ("Phone", "(301) 555-0142", "<p>Phone: 301.555.0143</p>", False),
    ("Start date", "2025-06", "<p>Start date: June 2025</p>", True),
    ("Start date", "2025-06", "<p>Start date: July 2025</p>", False),
    ("Country", "US", "<p>Country: United States</p>", True),
    ("Website", "https://www.example.com/a/", "<p>Website: example.com/a</p>", True),
    ("Website", "https://www.example.com/a/", "<p>Website: example.com/b</p>", False),
    ("Why", "I like careful work. " * 4, "<p>Why</p><p>I like careful work. I like<br>careful work. "
                                         "I like careful work. I like careful work.</p>", True),
]


@pytest.mark.parametrize("label,answer,html,same", REVIEW)
def test_review_page_comparison(page, label, answer, html, same):
    page.set_content(html)
    field = SimpleNamespace(label=label, kind="text", autocomplete="")
    other = {"label": "Last name", "value": "Maya", "field": SimpleNamespace(label="Last name", kind="text", autocomplete="")}
    got = verifier.review_differences(page, [{"label": label, "value": answer, "field": field}, other])
    assert (got == []) is same


def test_a_sensitive_difference_is_reported_without_the_answer(page, srv, tmp_path):
    url = small(page, srv,
                "<p>Step <span id=s>1</span> of 2</p><div id=one><label for=g>Gender</label><select id=g><option value=''>Choose</option>"
                "<option>Female</option><option>Male</option></select><button type=button id=next>Next</button></div>"
                "<div id=two hidden><p>Gender: Male</p><button type=button id=go>Submit</button></div>",
                "next.onclick = () => { one.remove(); two.hidden = false; s.textContent = 2;"
                " document.querySelector('h1').textContent = 'Review your application'; };"
                "go.onclick = () => send({});")
    run = Run(page, url, tmp_path, replies([("Continue to step", True), ("Submit to", False), ("Gender", "Female")]))
    run()
    said = [m for m in run.history if "different answer for Gender" in m]
    assert len(said) == 1, run.history
    assert "Male" not in said[0] and "Female" not in said[0]


@pytest.mark.parametrize("source,filled", [("<label for=x>First name</label><input id=x>", True),
                                           ("<input id=x placeholder='First name'>", False),
                                           ("<input id=x placeholder='First name' autocomplete=given-name>", True)])
def test_a_placeholder_alone_is_not_filled_from_the_profile(page, srv, tmp_path, source, filled):
    url = small(page, srv, source + "<button id=go>Submit</button>", "go.onclick = () => send({x: val('x')});")
    run = Run(page, url, tmp_path, replies([("First name", "May")]))
    run()
    assert run.state.state == State.SUBMITTED, run.history
    assert asked(run.prompt, "First name") == (not filled)
    assert sent(srv)[0]["fields"] == {"x": "Maya" if filled else "May"}


def test_text_is_entered_with_the_four_events(page, srv, tmp_path):
    url = small(page, srv, "<label for=x>First name</label><input id=x><button id=go>Submit</button>",
                "window.seen = []; for (const t of ['input', 'change', 'focusin', 'focusout'])"
                " x.addEventListener(t, () => seen.push(t)); go.onclick = () => send({x: val('x')});")
    Run(page, url, tmp_path, replies([("Submit to", False)]))()
    assert set(page.evaluate("seen")) == {"input", "change", "focusin", "focusout"}


def test_add_that_adds_nothing_is_reported_and_not_repeated(page, srv, tmp_path):
    who = profile(tmp_path).model_copy(update={"work": [user_profile.Work(employer=e, title="Clerk")
                                                        for e in ("Acme", "Globex")]})
    url = small(page, srv,
                "<fieldset><legend>Work experience</legend><label for=e>Employer</label><input id=e></fieldset>"
                "<button type=button id=add>Add another job</button><button type=button id=go>Submit</button>",
                "window.adds = 0; add.onclick = () => { adds++; }; go.onclick = () => send({e: val('e')});")
    run = Run(page, url, tmp_path, replies([("Add another job?", True)]), who=who)
    run()
    assert page.evaluate("typeof adds") == "undefined" or page.evaluate("adds") == 1
    assert run.history.count("No new section appeared.") == 1 and asked(run.prompt, "Add another job?") == 1
    assert sent(srv)[0]["fields"] == {"e": "Acme"}


def test_the_browser_says_it_is_automated_and_keeps_no_profile(browser, tmp_path, system):
    """No stealth. A new private context has no saved passwords or autofill entries to offer."""
    p = program(tmp_path, Window([]))
    b = p._launch(SimpleNamespace(chromium=browser.browser_type))
    assert p._context(b, "127.0.0.1").new_page().evaluate("navigator.webdriver") is True
    b.close()
    p.announcer.close()
    source = "\n".join(f.read_text(encoding="utf-8") for f in (ROOT / "app").rglob("*.py"))
    assert not re.search(r"launch_persistent_context|AutomationControlled|playwright_stealth|2captcha|anticaptcha", source)


@pytest.mark.parametrize("when,question", [("run", "Do you want to continue?"), ("stop", "Do you want to continue?")])
def test_stop_or_a_no_ends_the_starting_over(tmp_path, system, srv, when, question):
    srv.reset()
    saved_profile(tmp_path)

    def close():
        if when == "stop":
            window.program.commands.stop()
            threading.Timer(5, window.program.commands.start).start()  # Start goes back to the menu
        window.program.runner.page.context.browser.close()
        return True

    first = iter([True, False])
    window = Window(["Apply to a job"], [link(srv), ("Is that right?", lambda: next(first)), (question, close)])
    work(program(tmp_path, window))
    assert sum("Is that right?" in q for q in window.asked) == (1 if when == "stop" else 2)
    assert sent(srv) == []
    assert window.said("starting the application over") == (when == "run")


def test_the_configured_upload_limit_is_used(page, srv, tmp_path, monkeypatch):
    limits, real = [], verifier._verify_upload

    def spy(page, field, path, timeout, *rest):
        limits.append(timeout)
        return real(page, field, path, timeout, *rest)

    monkeypatch.setattr(verifier, "_verify_upload", spy)
    prompt = replies([("Submit to", False)])
    Run(page, srv.url + "/a/", tmp_path, prompt, config=Config(time_limits={"upload_s": 90}))()
    assert limits and set(limits) == {90}


# ---- voice words the window handles ----

@pytest.mark.parametrize("said,command", [
    ("repeat", "repeat"), ("details", "details"), ("change answer", "change_answer"),
])
def test_voice_command_words(app, frame, said, command):  # noqa: F811
    w = ask(app, frame, Question(text="Other?", can_skip=True))
    speak(app, frame, said)
    assert frame.commands.calls == [command]
    speak(app, frame, "skip")
    assert w.get(app).action == "skip"


@pytest.mark.parametrize("can_go_back", [True, False])
def test_voice_go_back(app, frame, can_go_back):  # noqa: F811
    w = ask(app, frame, Question(text="Other?", can_skip=True, can_go_back=can_go_back))
    speak(app, frame, "go back")
    if not can_go_back:
        assert frame.said == ["You can’t go back from here."]
        speak(app, frame, "skip")
    assert w.get(app).action == ("back" if can_go_back else "skip")


@pytest.mark.parametrize("keep,want", [(True, "Female"), (False, "Male")])
def test_a_prefilled_sensitive_answer_must_be_confirmed(page, srv, tmp_path, keep, want):
    url = small(page, srv,
                "<label for=g>Gender</label><select id=g><option value=''>Choose</option>"
                "<option selected>Female</option><option>Male</option></select><button id=go>Submit</button>",
                "go.onclick = () => send({gender: val('g')});")
    prompt = replies([("the page already has Female", keep), ("Gender", "Male")])
    run = Run(page, url, tmp_path, prompt)
    run()
    assert run.state.state == State.SUBMITTED, run.history
    assert asked(prompt, "the page already has Female") == 1
    assert sent(srv) == [{"form": "a", "fields": {"gender": want}, "files": []}]


def test_the_job_question_names_the_title_and_the_domain(page, srv, tmp_path):
    prompt = replies([("Is that right?", False)])
    Run(page, srv.url + "/a/", tmp_path, prompt)()
    first = prompt.asked[0].text
    assert "Accessibility Analyst" in first and "Example Corp" in first and "127.0.0.1" in first
    assert len(prompt.asked) == 1 and sent(srv) == []


@pytest.mark.parametrize("rejects,asks", [(1, 0), (99, 1)])
def test_a_failed_field_is_retried_once_then_asked(page, srv, tmp_path, rejects, asks):
    url = small(page, srv,
                "<label for=first_name>First name</label><input id=first_name><button id=go>Submit</button>",
                "window.writes = 0; first_name.oninput = () => { if (++writes <= %d) first_name.value = ''; };"
                "go.onclick = () => send({first_name: val('first_name')});" % rejects)
    prompt = replies([("I couldn't confirm First name", False), ("Submit to", False)])
    run = Run(page, url, tmp_path, prompt)
    run()
    assert page.evaluate("writes") == 2, run.history
    assert asked(prompt, "I couldn't confirm First name") == asks and sent(srv) == []


@pytest.mark.parametrize("label,offers", [("Favourite tool", 1), ("Desired salary", 0), ("Gender", 0)])
def test_saving_is_offered_only_for_ordinary_answers(page, srv, tmp_path, label, offers):
    url = small(page, srv, f"<label for=q>{label}</label><input id=q><button id=go>Submit</button>",
                "go.onclick = () => send({q: val('q')});")
    prompt = replies([("Save this answer", False), (label, "Male")])
    run = Run(page, url, tmp_path, prompt)
    run()
    assert run.state.state == State.SUBMITTED, run.history
    assert asked(prompt, "Save this answer") == offers and not run.runner.profile.saved_answers


def test_the_confirmation_page_is_pictured(page, srv, tmp_path):
    run = Run(page, srv.url + "/a/", tmp_path, replies())
    run()
    assert run.state.state == State.SUBMITTED, run.history
    html = run.receipt()
    section = html[html.index("(confirmation)</h2>"):]
    name = re.search(r'<img src="([^"]+\.png)"', section)[1]
    assert next(run.receipts.glob("*/" + name)).stat().st_size > 0


@pytest.mark.parametrize("label,answer", [("Start day", "03/02/2027"), ("Best link", "https://example.com/work/maya"),
                                          ("Shift", "days/evenings")])
def test_an_answer_with_slashes_is_read_in_full(page, srv, tmp_path, label, answer):
    """Expected words come from R30: every answer from outside the profile is read in full."""
    url = small(page, srv, "<p>Step <span id=s>1</span> of 2</p><div id=one>"
                f"<label for=x>{label}</label><input id=x><button type=button id=next>Next</button></div>"
                "<div id=two hidden><label for=n>Nickname</label><input id=n>"
                "<button type=button id=go>Submit</button></div>",
                "next.onclick = () => { one.hidden = true; two.hidden = false; s.textContent = 2; };"
                "go.onclick = () => send({x: val('x')});")
    run = Run(page, url, tmp_path, replies([("Continue to step", True), ("hear every answer", True), NICK,
                                            (label, answer)]))
    run()
    assert run.state.state == State.SUBMITTED, run.history
    assert sum(f"{label}: {answer}." in m for m in run.history) == 2  # before Next, and in the full review
