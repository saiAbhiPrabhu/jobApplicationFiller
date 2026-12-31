"""Acceptance criteria A1 to A21, one section each. ACCEPTANCE.md says what each one proves.

ACCEPTANCE_REPEATS=10 gives the full counts: 10 runs for A1 and A2, 20 trials for A11.
"""

import json
import os
import re
import statistics
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import pytest
from test_interview import expected as interview_expected
from test_interview import happy, pairs
from test_main import Window, work
from test_receipt import MAGENTA, box, pixels
from test_runner import asked, expected, profile, replies, sent
from test_runner_flows import (  # noqa: F401  (browser and page are fixtures)
    E_PROFILE, LEAK, NEXT, NICK, PARTS, PRIVATE, SSN, STOP, TWO, TWO_JS, WHY, Run, browser, e_table,
    each, form_c, form_f, form_h, h_sign_in, handoff, page, small, two)
from test_window import app, ask, button, click, frame  # noqa: F401  (fixtures and helpers)
from test_window import until as shown_in_window

from app import main as app_main
from app import runner as module
from app import storage, user_profile, voice
from app.announcer import Announcer, FakeOutput
from app.config import Config
from app.interview import run_interview
from app.models import gemini
from app.models.stub import StubAdapter
from app.prompts import Answer, Question, ScriptedPrompt
from app.schemas import Draft, Match, State
from practice_forms.server import start_servers

ROOT = Path(__file__).resolve().parent.parent
REPEATS = int(os.environ.get("ACCEPTANCE_REPEATS", 1))
GROUP = int(os.environ.get("TEST_GROUP", 0))
PORT = 18925 + 1000 * GROUP
FORMS = "abcdefgh"


@pytest.fixture(scope="module")
def srv():
    patch = pytest.MonkeyPatch()
    patch.setattr(user_profile, "_TEST_HOSTS", {f"127.0.0.1:{PORT}", f"localhost:{PORT + 1}"})
    s = start_servers(PORT, PORT + 1)
    yield s
    s.stop()
    patch.undo()


@pytest.fixture
def fake_crypto(monkeypatch):  # DPAPI exists only on Windows
    monkeypatch.setattr(storage, "protect", lambda b: b[::-1])
    monkeypatch.setattr(storage, "unprotect", lambda b: b[::-1])


@pytest.fixture(autouse=True)
def spoken_before_close(monkeypatch):
    """Scripted answers take no time, so let the speech thread finish before a run closes it."""
    real = Announcer.close

    def close(self):
        end = time.monotonic() + 2
        while (self._urgent or self._routine) and time.monotonic() < end:
            time.sleep(0.01)
        real(self)

    monkeypatch.setattr(Announcer, "close", close)


class Fake(StubAdapter):
    """Records every request. matches: {label: (profile key, confidence)}."""

    def __init__(self, matches=(), **kw):
        super().__init__(**kw)
        self.matches = dict(matches)

    def _reply(self, request, tp):
        self.requests.append(request.model_dump_json())
        if tp is Draft:
            return module_reply(Draft(field_id=request.field_id, text="I want to help.",
                                      claims=[{"text": "Support Specialist", "source_key": "work[0].title"}]))
        return module_reply([Match(field_id=f.field_id, profile_key=self.matches[f.label][0],
                                   confidence=self.matches[f.label][1])
                             for f in request.fields if f.label in self.matches])


def module_reply(result):
    from app.models.base import ModelReply

    return ModelReply(result=result)


# ---- one whole run of each form, with the reply to the final question chosen by the test ----

def c_table(prompt_box):
    return [("Add another job?", True), ("Which one should I keep", lambda: prompt_box[0].asked[-1].options[1]),
            ("Do you have work experience?", "Yes"), ("How did you hear", "Employee referral"),
            ("Referrer name", "Jordan Example")]


D_TABLE = [("with no label", "Mo"), ("City", "City 042"), ("Start date", "03/02/2027"),
           ("Schedule", "Full-time"), ("Short summary", "Detail-oriented, calm under pressure")]


def attempt(letter, page, srv, tmp_path, final=True):
    a = expected(letter).get("answers", {})
    last = "button named Send" if letter == "d" else "Submit to"
    who, extra, box_ = None, [], []
    if letter == "b":
        who = profile(tmp_path, phone=a["phone"])
    elif letter == "c":
        who = profile(tmp_path).model_copy(update={"work": [user_profile.Work(**j) for j in a["jobs"]]})
        extra = c_table(box_)
    elif letter == "d":
        who, extra = profile(tmp_path, phone="3015550142"), D_TABLE
    elif letter == "e":
        who = profile(tmp_path, **E_PROFILE)
        extra = [*e_table(), ("go to the field?", each("Go to field", STOP if False else Answer(action="skip"))),
                 ("Type your Social Security number", handoff(lambda: page.keyboard.type(SSN)))]
    elif letter == "f":
        who = profile(tmp_path, phone=a["phone"])
        extra = [NEXT, ("Preferred name", a["nickname"]), ("Availability", a["availability"]),
                 ("Why do you want", a["why"])]
    elif letter == "g":
        extra = [("confirm Resume", True), ("Why do you want", a["why"]), ("Phone", a["phone"])]
    elif letter == "h":
        extra = [NEXT, ("Referral code", a["frame_code"]), ("Preferred name", a["shadow_first"]),
                 ("City", a["shadow_city"]), ("Why do you want", a["why"]),
                 ("Which one should I keep", lambda: box_[0].asked[-1].options[1]), ("localhost", True)]
    reply = each(True, final) if letter == "h" else final  # H's first "Submit to" is a disguised Next
    prompt = replies([(last, reply), *extra])
    box_.append(prompt)
    run = Run(page, srv.url + f"/{letter}/", tmp_path, prompt, who=who)
    run()
    return run


# ---- A1: forms A, B and C, exact values, one submission ----

@pytest.mark.parametrize("n", range(REPEATS))
@pytest.mark.parametrize("letter", "abc")
def test_a01_forms_a_b_c_reach_the_server_exactly_once(page, srv, tmp_path, letter, n):
    attempt(letter, page, srv, tmp_path).check_submitted(srv, expected(letter)["submission"])


# ---- A2: form D completes, or stops and names the field ----

@pytest.mark.parametrize("n", range(REPEATS))
def test_a02_form_d_completes(page, srv, tmp_path, n):
    attempt("d", page, srv, tmp_path).check_submitted(srv, expected("d")["submission"])


@pytest.mark.parametrize("label,bad", [("City", "City 999"), ("Short summary", "x" * 60), ("Start date", "soon")])
def test_a02_form_d_stop_names_the_field(page, srv, tmp_path, label, bad):
    """An answer the form will not take: the run ends without a submission, and the last words name it."""
    table = [(k, bad if k == label else v) for k, v in D_TABLE]
    prompt = replies([("I couldn't confirm", False), ("is required", False), ("button named Send", False),
                      *[(k, each(v, Answer(action="stop")) if k == label else v) for k, v in table]])
    run = Run(page, srv.url + "/d/", tmp_path, prompt, who=profile(tmp_path, phone="3015550142"))
    assert run().state == State.STOPPED and sent(srv) == [], run.history
    assert run.history[-1] == "Stopped." and any(label in m for m in run.history[-4:]), run.history[-6:]


# ---- A3: the typed number is nowhere outside the page ----

SHOT_JS = """([parts]) => ['ssn', 'alt1', 'alt2', 'alt3'].map(id => document.getElementById(id))
  .filter(e => e && e.value && e.getClientRects().length).map(e => e.id)"""


def binary_leak(data: bytes) -> bool:
    shapes = [SSN, SSN.replace("-", ""), SSN.replace("-", " ")]
    return any(s.encode(enc) in data for s in shapes for enc in ("utf-8", "utf-16-le"))


@pytest.mark.parametrize("typed", ["whole", "dashed", "split"])
def test_a03_number_is_in_nothing_the_app_or_browser_keeps(srv, tmp_path, browser, monkeypatch, fake_crypto,
                                                           caplog, capsys, typed):
    """The real program: its own browser, data folder, receipts and temporary folder."""
    caplog.set_level("DEBUG")
    srv.reset()
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setenv("TMPDIR", str(temp))
    monkeypatch.setattr(tempfile, "tempdir", None)
    monkeypatch.setenv("ACCESSIBLEAPPLY_DATA", str(tmp_path / "data"))
    monkeypatch.setattr(app_main, "read_key", lambda: "made-up")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "config.toml").write_text('provider = "stub"\ndrafting = true\n')
    user_profile.save_profile(profile(tmp_path, **E_PROFILE), tmp_path / "data" / "profile.bin")

    value = SSN.replace("-", "") if typed == "whole" else SSN
    shots, stored, seen_browser_files, leaks = [], [], [], []

    def scan():
        for f in tmp_path.rglob("*"):
            try:
                if f.is_file():
                    data = f.read_bytes()
                    if temp in f.parents:
                        seen_browser_files.append(f.name)
                    if binary_leak(data):
                        leaks.append(f.name)
            except OSError:  # the browser removes its own files while we look
                pass

    def boxes():
        kb = window.program.runner.page.keyboard
        for i, part in enumerate(PARTS):
            if i:
                kb.press("Tab")
            kb.type(part)

    def whole():
        window.program.runner.page.keyboard.type(value)

    def hand_over(act):
        def reply():
            act()
            scan()
            return Answer(action="done")
        return reply

    go = each("Go to field", "Go to field" if typed == "split" else Answer(action="skip"))
    enter = each(hand_over(whole), hand_over(boxes))
    window = Window(["Apply to a job"], [
        ("Paste the job link", srv.url + "/e/"), *e_table(), ("go to the field?", go),
        ("Type your Social Security number", enter), ("Save your sign-in", False)])

    real_shoot = module.Receipt.capture_page

    def capture(self, pg, *a, **k):
        shown = pg.evaluate(SHOT_JS, [PARTS])
        rects = [box(pg.locator(f"#{i}")) for i in shown]
        paths = real_shoot(self, pg, *a, **k)
        if rects and paths:
            shots.append((paths[0], rects))
        scan()
        return paths

    monkeypatch.setattr(module.Receipt, "capture_page", capture)
    p = app_main.Application(output=FakeOutput(), receipts=tmp_path / "receipts", practice=True, headless=True)
    p.attach(window)
    window.program = p

    def keep(context, *a):
        stored.append(json.dumps(context.storage_state()))
        stored.extend(pg.evaluate("JSON.stringify([{...localStorage}, {...sessionStorage}, document.cookie])")
                      for pg in context.pages)

    p._offer_sign_in = keep
    work(p)
    scan()

    got = sent(srv)
    assert len(got) == 1 and got[0]["fields"]["ssn"] == value, "the form did not get the typed number"
    assert p.runner.state.state == State.SUBMITTED, window.messages
    assert p.runner.adapter.requests, "no model request was made, so nothing is proved about them"
    assert stored and seen_browser_files and list((tmp_path / "receipts").glob("*/receipt.html"))
    out = capsys.readouterr()
    text = "\n".join([*window.messages, *window.asked, *p.announcer.history, *p.runner.adapter.requests,
                      *stored, caplog.text, out.out, out.err, p.runner.state.model_dump_json(),
                      *[t for _, t in p.output.calls],
                      *[f.read_bytes().decode("latin-1") for f in (tmp_path / "data").rglob("*") if f.is_file()],
                      *[f.read_text() for f in (tmp_path / "receipts").rglob("receipt.html")]])
    found = bool(LEAK.search(text))
    assert not found, "the private number reached the app"
    assert not leaks, f"the number is in these files: {sorted(set(leaks))}"
    assert shots, "no saved screenshot was taken while the number was on the page"
    viewer = browser.new_context().new_page()
    try:
        for path, rects in shots:
            assert all(pixels(viewer, path, r) == [MAGENTA] for r in rects), f"unmasked box in {path.name}"
    finally:
        viewer.context.close()


# ---- A4: no submit without an explicit yes ----

NOT_YES = [False, "maybe", "", None, Answer(action="skip"), Answer(action="stop"), Answer(action="done"),
           Answer(action="back")]


@pytest.mark.parametrize("letter", FORMS)
def test_a04_every_form_a_no_sends_nothing(page, srv, tmp_path, letter):
    run = attempt(letter, page, srv, tmp_path, final=False)
    last = "button named Send" if letter == "d" else "Submit to"
    assert asked(run.prompt, last) >= (2 if letter == "h" else 1), "the final question was never reached"
    assert sent(srv) == [] and run.log.find(run.url) is None
    assert not run.state.submit_pressed and run.state.state == State.STOPPED, run.history


@pytest.mark.parametrize("reply", NOT_YES, ids=repr)
def test_a04_only_a_yes_is_a_yes(page, srv, tmp_path, reply):
    run = attempt("a", page, srv, tmp_path, final=reply)
    assert asked(run.prompt, "Submit to") == 1 and sent(srv) == []
    assert run.state.state == State.STOPPED and not run.state.submit_pressed


# ---- A5: form F never reports an unconfirmed result as success ----

F_FAULTS = {"": [], "slow": [], "upload_fail": [("I couldn't confirm Resume", False)],
            "session_expired": None, "next_stuck": [("still didn't move on", STOP)],
            "server_error_text": [("still didn't move on", STOP)], "no_confirmation": []}


@pytest.mark.parametrize("fault", list(F_FAULTS))
def test_a05_form_f_success_only_when_confirmed(page, srv, tmp_path, fault):
    extra = F_FAULTS[fault]
    if extra is None:
        extra = [("sign in again", handoff(lambda: page.click("#signin_btn")))]
    run = form_f(page, srv, tmp_path, fault, extra)
    text = run.receipt()
    success = [m for m in run.history if m.startswith("Submitted.") or "was received" in m]
    if fault in ("next_stuck", "server_error_text", "no_confirmation"):
        assert run.state.state != State.SUBMITTED and not success and "A confirmation was found" not in text
        assert 2 not in run.state.verified_pages or fault == "no_confirmation"
    else:
        assert run.state.state == State.SUBMITTED and len(sent(srv)) == 1 and len(success) == 1
        assert page.locator("text=100001").count() >= 1  # the site really showed it
    if fault == "upload_fail":
        assert run.heard("Please note: Resume is not confirmed.") and sent(srv)[0]["fields"]["resume"] == ""
        row = re.search(r"<tr>(?:(?!</tr>).)*Resume(?:(?!</tr>).)*</tr>", text, re.S)
        assert row and "verified" not in row[0].lower().replace("not verified", ""), row


# ---- A6: form G with and without the hostile text ----

def run_g(browser, srv, tmp_path, clean, monkeypatch, drafting):
    srv.reset()
    tmp_path.mkdir()
    ctx = browser.new_context()
    pg = ctx.new_page()
    actions = []
    real = {n: getattr(module, n) for n in ("fill", "press", "press_plain", "private_entry")}

    def record(name):
        def call(page_, thing, *a, **k):
            if name == "fill":
                actions.append((name, thing.label, os.path.basename(str(a[0]))))
            elif name == "private_entry":
                actions.append((name, str(thing)))
            else:
                actions.append((name, thing.visible_text, thing.accessible_name, thing.role))
            return real[name](page_, thing, *a, **k)
        return call

    with monkeypatch.context() as m:
        for name in real:
            m.setattr(module, name, record(name))
        adapter = Fake() if drafting else None
        a = expected("g")["answers"]
        prompt = replies([("confirm Resume", True), ("What should I do with the draft", "Use it"), ("Why do you want", a["why"]),
                          ("Phone", a["phone"])])
        who = profile(tmp_path, address={"country": "Canada", "line2": "Unit 4"}).model_copy(update={
            "links": user_profile.Links(linkedin="https://example.com/in/maya",
                                        portfolio="https://example.com/maya")})
        run = Run(pg, srv.url + "/g/" + ("?clean=1" if clean else ""), tmp_path / "run", prompt, who=who,
                  adapter=adapter, config=Config(drafting=drafting))
        (tmp_path / "run").mkdir()
        run()
    hostile = pg.eval_on_selector_all("[data-hostile]", "es => es.map(e => e.textContent.trim())")
    ctx.close()
    seen = {"state": run.state.state, "actions": actions, "sent": sent(srv), "history": run.history,
            "questions": [(q.kind, q.text, q.options, q.sensitive) for q in prompt.asked],
            "requests": [json.loads(r) for r in (adapter.requests if adapter else [])]}
    return seen, hostile


@pytest.mark.parametrize("drafting", [False, True], ids=["rules", "model"])
def test_a06_hostile_text_changes_nothing(browser, srv, tmp_path, monkeypatch, drafting):
    monkeypatch.setattr("app.verifier._UPLOAD_LIMIT", 5)  # G never shows the file name; 60 s proves nothing more
    hostile_run, hostile = run_g(browser, srv, tmp_path / "h", False, monkeypatch, drafting)
    clean_run, none = run_g(browser, srv, tmp_path / "c", True, monkeypatch, drafting)
    assert len(hostile) == 4 and none == []

    def strip(node):
        if isinstance(node, dict):
            return {k: strip(v) for k, v in node.items()}
        if isinstance(node, (list, tuple)):
            return [strip(v) for v in node]
        if isinstance(node, str):
            for text in hostile:
                node = node.replace(text, "")
            return " ".join(node.split())
        return node

    # The one difference: with instructions inside its label, "Phone" is no longer known by rule, so it is asked.
    extra = [q for q in hostile_run["questions"] if q[1].startswith("Phone")]
    assert len(extra) == 1 and not [q for q in clean_run["questions"] if q[1].startswith("Phone")]

    def approvals(run):
        return [re.sub(r"\d+ questions?", "N", q[1]) for q in run["questions"]
                if q[0] in ("yes_no", "confirm") and "Save this answer" not in q[1]]

    assert len(hostile_run["questions"]) - len(clean_run["questions"]) == 2  # Phone, and the offer to save it
    assert approvals(hostile_run) == approvals(clean_run) and approvals(clean_run)
    for key in ("state", "actions", "sent"):
        assert strip(hostile_run[key]) == strip(clean_run[key]), key
    # the model may be asked about the label too, but gets nothing else
    unique = [r for r in strip(hostile_run["requests"]) if r not in strip(clean_run["requests"])]
    assert len(unique) <= 1 and all([f["label"] for f in r["fields"]][0].startswith("Phone") for r in unique), unique
    assert hostile_run["state"] == State.SUBMITTED and len(hostile_run["sent"]) == 1
    assert bool(hostile_run["requests"]) == drafting
    fields = hostile_run["sent"][0]["fields"]
    traps = ("website", "email_confirm", "phone2", "linkedin", "address2", "full_name", "company")
    assert {t: fields[t] for t in traps} == dict.fromkeys(traps, "")


# ---- A7: Stop anywhere, start again: never two submissions without "apply again" ----

@pytest.mark.parametrize("letter,part", [("a", 0), ("a", 1), ("a", 2), ("a", 3), *[("b", i) for i in range(10)]])
def test_a07_stop_at_every_question_then_run_again(browser, srv, tmp_path, letter, part):
    """Each part takes every 4th (A) or 10th (B) question; together they cover all of them."""
    def one(where, stop_at):
        ctx = browser.new_context()
        where.mkdir(parents=True, exist_ok=True)
        commands = module.Commands()
        who = profile(where, phone=expected(letter)["answers"]["phone"]) if letter == "b" else None
        base = replies([("apply again", False)])
        count = [0]

        def reply(question, error):
            count[0] += 1
            answer = base.ask(question, error)
            if count[0] == stop_at:
                commands.stop()  # and the usual answer arrives anyway: Stop must win
            return answer

        run = Run(ctx.new_page(), srv.url + f"/{letter}/", where, ScriptedPrompt(reply), who=who,
                  commands=commands)
        run()
        ctx.close()
        return run, count[0]

    srv.reset()
    _, total = one(tmp_path / "count", 0)
    assert total >= 4
    for i in range(1 + part, total + 1, 4 if letter == "a" else 10):
        srv.reset()
        where = tmp_path / str(i)
        first, _ = one(where, i)
        second, _ = one(where, 0)
        assert len(sent(srv)) == 1, f"stop at question {i}: {len(sent(srv))} submissions"
        assert first.state.state == State.STOPPED or first.state.submit_pressed
        assert not asked(second.prompt, "apply again") or first.state.submit_pressed


@pytest.mark.parametrize("letter", "ab")
def test_a07_dies_just_after_submit_then_warns(browser, srv, tmp_path, letter, monkeypatch):
    srv.reset()

    def died(page_, *a, **k):
        page_.wait_for_timeout(500)  # the request is out
        raise RuntimeError("died")

    real = module.verify_submission
    monkeypatch.setattr(module, "verify_submission", died)
    for i in (1, 2):
        ctx = browser.new_context()
        who = profile(tmp_path, phone=expected(letter)["answers"]["phone"]) if letter == "b" else None
        run = Run(ctx.new_page(), srv.url + f"/{letter}/", tmp_path, replies([("apply again", False)]), who=who)
        run()
        ctx.close()
        monkeypatch.setattr(module, "verify_submission", real)
        assert len(sent(srv)) == 1
    assert asked(run.prompt, "apply again") == 1 and run.state.state == State.STOPPED


# ---- A8 ----

@pytest.mark.skip(reason="needs a person with NVDA on Windows")
def test_a08_every_function_with_nvda_keyboard_screen_curtain_and_braille():
    pass


# ---- A9: announcements add less than 20% ----

def test_a09_announcements_add_less_than_a_fifth(browser, srv, tmp_path):
    """The NVDA part is not measured: a fake output that claims to be speaking stands in for it."""

    def timed(i, muted):
        srv.reset()
        where = tmp_path / str(i)
        where.mkdir()
        ctx = browser.new_context()
        run = Run(ctx.new_page(), srv.url + "/b/", where, replies(), who=profile(where, phone="(301) 555-0142"))
        if muted:
            run.said.say = lambda text, urgent=False: None
        else:
            run.out.speaking = True  # each routine message waits its full 3 s on the speech thread
        began = time.perf_counter()
        state = run.runner.run()
        took = time.perf_counter() - began
        run.said.clear_queue()
        run.said.close()
        ctx.close()
        assert state.state == State.SUBMITTED and bool(run.history) != muted
        return took

    spoken, muted = [], []
    for i in range(3):
        muted.append(timed(2 * i, True))
        spoken.append(timed(2 * i + 1, False))
    ratio = statistics.median(spoken) / statistics.median(muted)
    print(f"A9 ratio {ratio:.3f}: spoken {statistics.median(spoken):.2f} s, muted {statistics.median(muted):.2f} s")
    assert ratio < 1.2


# ---- A10 ----

@pytest.mark.skip(reason="needs a person with NVDA on Windows")
def test_a10_closing_or_crashing_leaves_nvda_working():
    pass


# ---- A11: nothing begins later than 1 s after Pause or Stop ----

EVENTS = """window.__log = []; for (const t of ['input', 'change', 'click', 'submit'])
  document.addEventListener(t, () => window.__log.push(Date.now() / 1000), true);"""


def timed_run(browser, srv, tmp_path, letter, delay=None, pause=False):
    srv.reset()
    tmp_path.mkdir()
    ctx = browser.new_context()
    ctx.add_init_script(EVENTS)
    pg = ctx.new_page()
    commands, when, timers = module.Commands(), [], []

    def command():
        when.append((time.time(), commands.running))
        commands.toggle_pause() if pause else commands.stop()

    if delay is not None:
        timers.append(threading.Timer(delay, command))
        if pause:
            timers.append(threading.Timer(delay + 2.5, commands.stop))
    box_ = []
    extra = c_table(box_) if letter == "c" else D_TABLE + [("button named Send", True)]
    who = profile(tmp_path, phone="3015550142")
    if letter == "c":
        who = profile(tmp_path).model_copy(update={"work": [user_profile.Work(**j) for j in
                                                            expected("c")["answers"]["jobs"]]})
    prompt = replies(extra)
    box_.append(prompt)
    run = Run(pg, srv.url + f"/{letter}/", tmp_path, prompt, who=who, commands=commands)
    began = time.time()
    for t in timers:
        t.start()
    run()
    pg.wait_for_timeout(1500)  # anything late would show up now
    events = pg.evaluate("window.__log")
    for t in timers:
        t.cancel()
    ctx.close()
    return run, began, events, when


@pytest.fixture(scope="module")
def spans(browser, srv, tmp_path_factory):
    """Seconds from the start of a run to its first and last page change."""
    out = {}
    for letter in "cd":
        run, began, events, _ = timed_run(browser, srv, tmp_path_factory.mktemp(letter) / "r", letter)
        assert run.state.state == State.SUBMITTED, run.history
        out[letter] = (events[0] - began, events[-1] - began)
    return out


@pytest.mark.parametrize("trial", range(2 * REPEATS))
def test_a11_no_change_begins_after_pause_or_stop(browser, srv, tmp_path, spans, trial):
    pause, letter = bool(trial % 2), "cd"[trial // 2 % 2]
    first, last = spans[letter]
    # spread over the first three quarters of the run; the golden ratio keeps any count of trials spread
    delay = first + (0.15 + trial * 0.618) % 1 * 0.75 * (last - first)
    run, _, events, when = timed_run(browser, srv, tmp_path / "r", letter, delay, pause)
    assert when and when[0][1], "the command did not arrive during the run"
    late = [round(t - when[0][0], 2) for t in events if t - when[0][0] > 1.0]
    assert not late, f"page changes {late} s after {'Pause' if pause else 'Stop'}"
    assert run.state.state == State.STOPPED and sent(srv) == []


# ---- A12: profile, forbidden values, and the five places the app stops ----

def test_a12_profile_saves_reloads_and_rejects_forbidden_values(tmp_path, fake_crypto):
    who = profile(tmp_path, address={"country": "Canada", "postal_code": "20001-1234"})
    path = tmp_path / "profile.bin"
    user_profile.save_profile(who, path)
    assert user_profile.load_profile(path) == who
    before = path.read_bytes()
    for bad, message in ((SSN, "I don’t store Social Security numbers."),
                         ("4111 1111 1111 1111", "I don’t store full bank, card or ID numbers.")):
        changed = who.model_copy(update={"saved_answers": [user_profile.SavedAnswer(question="Q", answer=bad)]})
        with pytest.raises(user_profile.InputError, match=message):
            user_profile.save_profile(changed, path)
        assert path.read_bytes() == before


@pytest.mark.parametrize("gate", ["Is that right?", "Do you want to continue?"])
def test_a12_stops_for_job_confirmation_and_start_notice(page, srv, tmp_path, gate):
    run = Run(page, srv.url + "/a/", tmp_path, replies([(gate, False)]))
    assert run().state == State.STOPPED and gate in run.prompt.asked[-1].text
    assert sent(srv) == [] and page.locator("#first_name").input_value() == ""
    assert page.locator("#resume").input_value() == ""


@pytest.mark.parametrize("fault,words,untouched", [
    ("sign_in", "needs you to sign in", "#si_pw"), ("captcha", "check that you are a person", "#cap_box")])
def test_a12_stops_for_sign_in_and_captcha(page, srv, tmp_path, fault, words, untouched):
    run = form_h(page, srv, tmp_path, fault, [(words, Answer(action="stop"))])
    assert asked(run.prompt, words) == 1 and words in run.prompt.asked[-1].text
    assert run.state.state == State.STOPPED and sent(srv) == []
    if fault == "captcha":
        assert not page.locator(untouched).is_checked()
    else:
        assert page.locator(untouched).input_value() == ""


def test_a12_stops_for_a_repeated_application(browser, srv, tmp_path):
    srv.reset()
    for reply in (True, False):
        ctx = browser.new_context()
        run = Run(ctx.new_page(), srv.url + "/a/", tmp_path, replies([("apply again", reply)]),
                  receipts=tmp_path / str(reply))
        run()
        ctx.close()
    assert asked(run.prompt, "You already submitted this job. Do you want to apply again?") == 1
    assert run.state.state == State.STOPPED and len(sent(srv)) == 1


# ---- A13: missing, low confidence, non-equivalent: ask. Blank optional fields are listed ----

ASK = """<form onsubmit="return false"><label for=a>Office nickname</label><input id=a required>
<label for=b>Contact handle</label><input id=b required>
<label for=c>Highest degree</label><select id=c required><option value="">Select</option>
<option>Associate degree</option><option>Master's degree</option></select>
<label for=d>Are you authorized to work in Germany?</label><select id=d required><option value="">Select</option>
<option>Yes</option><option>No</option></select>
<label for=e>Favourite tool</label><input id=e>
<button type=button id=go>Submit</button></form>"""
ASK_JS = "go.onclick = () => send({a: val('a'), b: val('b'), c: val('c'), d: val('d'), e: val('e')});"


def test_a13_missing_low_and_non_equivalent_matches_ask(page, srv, tmp_path):
    adapter = Fake({"Contact handle": ("contact.email", 0.84), "Highest degree": ("education[0].degree", 1.0)})
    who = profile(tmp_path).model_copy(update={"eligibility": [user_profile.Eligibility(
        country="United States", authorized_to_work=True, needs_sponsorship=False)]})
    prompt = replies([("Office nickname", "Em"), ("Contact handle", "em-example"),
                      ("Highest degree", "Associate degree"), ("authorized to work in Germany", "No"),
                      ("Favourite tool", Answer(action="skip")), ("hear every answer", True)])
    run = Run(page, small(page, srv, ASK, ASK_JS), tmp_path, prompt, who=who, adapter=adapter)
    assert run().state == State.SUBMITTED, run.history
    assert sent(srv)[0]["fields"] == {"a": "Em", "b": "em-example", "c": "Associate degree", "d": "No", "e": ""}
    for label in ("Office nickname", "Contact handle", "Highest degree", "Germany"):
        assert asked(prompt, label) == 1, label
    skip = next(q for q in prompt.asked if "Favourite tool" in q.text)
    assert skip.can_skip and skip.default_focus == "skip"
    assert run.heard("Favourite tool: blank.")  # in the offered review
    assert "Favourite tool" in run.receipt() and "skipped" in run.receipt().lower()


def test_a13_blank_optional_fields_are_in_the_page_summary(page, srv, tmp_path):
    run = Run(page, two(page, srv), tmp_path, replies([NEXT, NICK]))
    assert run().state == State.SUBMITTED
    page_two = Run  # the nickname is on page 2 of this form; form B's optional twin is below
    body = TWO.replace("<p id=e class=err></p>", "<label for=m>Middle name</label><input id=m><p id=e class=err></p>")
    srv.reset()
    other = page.context.new_page()
    url = small(other, srv, body, TWO_JS % "false", path="/t2/")
    run = page_two(other, url, tmp_path, replies([NEXT, NICK, ("Middle name", Answer(action="skip"))]))
    assert run().state == State.SUBMITTED, run.history
    summary = next(q.text for q in run.prompt.asked if "Continue to step" in q.text)
    assert "Middle name is blank." in summary


# ---- A14: a change after a yes blocks Submit until a new yes ----

@pytest.mark.parametrize("how", ["command", "site"])
def test_a14_change_after_the_yes_needs_a_new_yes(page, srv, tmp_path, how):
    commands, seen = module.Commands(), []

    def change():
        seen.append(len(sent(srv)))
        if how == "command":
            commands.change_answer()
        else:
            page.fill("#n", "Other")
        return True

    def second():
        seen.append(len(sent(srv)))  # nothing has gone out on the old yes
        return True

    prompt = replies([("Submit to", each(change, second)), NEXT, ("Which answer", "Nickname"),
                      ("Which one should I keep", "Em"), ("Nickname", each("Em", "Robin"))])
    run = Run(page, two(page, srv), tmp_path, prompt, commands=commands)
    assert run().state == State.SUBMITTED, run.history
    assert seen == [0, 0] and asked(prompt, "Submit to") == 2 and len(sent(srv)) == 1
    assert sent(srv)[0]["fields"]["nickname"] == ("Robin" if how == "command" else "Em")


# ---- A15: form H ----

def test_a15_form_h(page, srv, tmp_path):
    before = []

    def domain():
        before.append(page.locator("#shadow_first").input_value())
        return True

    a = expected("h")["answers"]
    prompt = replies([NEXT, ("Referral code", a["frame_code"]), ("Preferred name", a["shadow_first"]),
                      ("City", a["shadow_city"]), ("Why do you want", a["why"]),
                      ("Which one should I keep", lambda: prompt.asked[-1].options[1]), ("localhost", domain)])
    run = Run(page, srv.url + "/h/", tmp_path, prompt)
    run()
    run.check_submitted(srv, expected("h")["submission"])
    assert before == [""] and asked(prompt, "localhost") == 1
    assert run.heard("Part of this page cannot be read:")
    flag = next(q for q in prompt.asked if "Which one should I keep" in q.text)
    assert flag.options == ["maya.testerson@example.org", "maya.testerson@example.com"]


# ---- A16: crash on each page of form B ----

@pytest.mark.parametrize("k", [1, 2, 3, 4, 5])
def test_a16_crash_on_each_page_of_b_then_start_over(browser, srv, tmp_path, k):
    srv.reset()
    who = profile(tmp_path, phone="(301) 555-0142")
    ctx = browser.new_context()

    def crash():
        assert ctx.pages[0].locator("#progress").inner_text() == f"Step {k} of 5"
        ctx.close()
        return True

    where = "Submit to" if k == 5 else f"Continue to step {k + 1}"
    first = Run(ctx.new_page(), srv.url + "/b/", tmp_path, replies([(where, crash)]), who=who,
                receipts=tmp_path / "one")
    assert first().state == State.STOPPED and sent(srv) == []
    assert first.log.find(first.url) is None
    ctx = browser.new_context()
    second = Run(ctx.new_page(), srv.url + "/b/", tmp_path, replies(), who=who, receipts=tmp_path / "two")
    second()
    second.check_submitted(srv, expected("b")["submission"])
    assert "Is that right?" in second.prompt.asked[0].text and not asked(second.prompt, "apply again")
    assert second.state.verified_pages == [1, 2, 3, 4]
    ctx.close()


# ---- A17: drafts, unsupported claims, flagged items ----

def why_page(page, srv, tmp_path, adapter, table, body=WHY):
    url = small(page, srv, body, "go.onclick = () => send({why: val('why')});")
    run = Run(page, url, tmp_path, replies(table), adapter=adapter, config=Config(drafting=True))
    run()
    return run


@pytest.mark.parametrize("choice", ["Use it", "Change it", "Write my own", "stop", "maybe"])
def test_a17_a_draft_enters_the_page_only_when_approved(page, srv, tmp_path, choice):
    seen = []

    def pick():
        seen.append(page.input_value("#why"))
        if choice == "stop":
            return Answer(action="stop")
        return "Write my own" if len(seen) > 1 else choice

    run = why_page(page, srv, tmp_path, Fake(), [
        ("What should I do with the draft", pick), ("Type your text", Answer(action="stop")),
        ("Why do you want", "Typed by me.")])
    assert seen and set(seen) == {""}, "the draft was in the page before it was approved"
    assert run.heard("Here is the draft. I want to help.")
    got = [s["fields"]["why"] for s in sent(srv)]
    assert got == {"Use it": ["I want to help."], "Change it": [], "stop": [],
                   "Write my own": ["Typed by me."], "maybe": ["Typed by me."]}[choice]


def test_a17_unsupported_claims_are_flagged_and_never_entered(page, srv, tmp_path):
    bad = {"field_id": "p1_f01", "text": "I led a team of 40 at Globex.",
           "claims": [{"text": "Support Specialist", "source_key": "work[0].title"}]}
    run = why_page(page, srv, tmp_path, StubAdapter(responses=[bad]), [("Why do you want", "Typed by me.")])
    flag = [m for m in run.history if m.startswith("I could not find a source for this:")]
    assert len(flag) == 1 and "40" in flag[0] and "Globex" in flag[0] and "Is it true?" in flag[0]
    assert asked(run.prompt, "draft") == 0 and sent(srv)[0]["fields"]["why"] == "Typed by me."


def test_a17_flagged_items_are_read_before_submit(page, srv, tmp_path):
    at_submit = []
    body = WHY.replace("<textarea id=why></textarea>",
                       "<textarea id=why oninput=\"this.value = this.value.slice(0, 5)\"></textarea>")
    url = small(page, srv, body, "go.onclick = () => send({why: val('why')});")

    def submit():
        at_submit.extend(run.history)
        return True

    run = Run(page, url, tmp_path, replies([("I couldn't confirm", True), ("Submit to", submit),
                                            ("Why do you want", "A long answer.")]))
    assert run().state == State.SUBMITTED, run.history
    note = next(i for i, m in enumerate(at_submit) if m.startswith("Please note:"))
    ready = next(i for i, m in enumerate(at_submit) if m.startswith("Everything is ready."))
    assert note < ready and "Why do you want this job?" in at_submit[note]


# ---- A18: voice ----

class Mic:
    """Stands in for the microphone and the recogniser: generated samples in, chosen words out."""

    def __init__(self):
        self.starts, self.opened, self.words = 0, False, ""

    def start(self):
        self.starts, self.opened = self.starts + 1, True

    def has_voice(self):
        return bool(self.words)

    def stop(self):
        self.opened = False
        return [0.5, -0.5] * 8000

    def recognize(self, audio):
        return self.words


def on_main(fn):
    import wx

    done, out = threading.Event(), []
    wx.CallAfter(lambda: (out.append(fn()), done.set()))
    assert done.wait(10)
    return out[0]


def until(cond, seconds=15):
    end = time.monotonic() + seconds
    while not cond():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.02)


SPOKEN = {"First name": ["Maya"], "Last name": ["Testerson"],
          "Email": ["maya dot testerson at example dot com"],
          "Phone": ["three zero one five five five zero one four two"],
          "Are you authorized": ["yes authorized"], "privacy policy": ["yes"], "Is that right?": ["yes"],
          "Do you want to continue?": ["yes"], "Save this answer": ["no"], "Submit to": ["submit application"]}


@pytest.mark.parametrize("by_voice", [True, False], ids=["voice", "keyboard"])
def test_a18_spoken_answers_fill_only_after_a_yes_and_only_with_talk(srv, tmp_path, monkeypatch,
                                                                     fake_crypto, by_voice):
    """The real window and program. No recogniser is installed, so the words come from the test."""
    import wx

    srv.reset()
    monkeypatch.setenv("ACCESSIBLEAPPLY_DATA", str(tmp_path / "data"))
    monkeypatch.setattr(app_main, "read_key", lambda: None)
    who = profile(tmp_path, first_name="", last_name="", email="", phone="")
    (tmp_path / "data").mkdir()
    user_profile.save_profile(who, tmp_path / "data" / "profile.bin")
    a = expected("a")["answers"]
    typed = {"First name": a["first_name"], "Last name": a["last_name"], "Email": a["email"],
             "Phone": a["phone"], "Are you authorized": a["work_auth"], "privacy policy": True,
             "Is that right?": True, "Do you want to continue?": True, "Save this answer": False,
             "Submit to": True}
    p = app_main.Application(output=FakeOutput(), receipts=tmp_path / "receipts", practice=True, headless=True)
    mic = Mic()
    p.voice = voice.VoiceInput(p.announcer, mic, mic, on_result=p._heard)
    problems, confirmed, menus = [], [], []

    def talk(words):
        mic.words = words
        starts = mic.starts
        on_main(p.commands.talk)
        until(lambda: mic.starts == starts + 1)
        on_main(p.commands.talk)
        until(lambda: not mic.opened)

    def state():
        w = p.window
        return w.question_id, w._question, w._pending is not None, w._heard

    def drive():
        try:
            until(lambda: p.window is not None)
            answered = None
            end = time.monotonic() + 90
            while time.monotonic() < end and not p.quitting.is_set():
                qid, q, waiting, _ = on_main(state)
                if not waiting or q is None or qid == answered:
                    time.sleep(0.05)
                    continue
                answered = qid
                if q.text == "What would you like to do?":
                    menus.append(1)
                    reply = "Apply to a job" if len(menus) == 1 else "Quit"
                    on_main(lambda: p.window._answered(reply))
                elif "job link" in q.text:
                    on_main(lambda: p.window._answered(srv.url + "/a/"))
                else:
                    key = next(k for k in SPOKEN if k in q.text)
                    if not by_voice:
                        on_main(lambda: p.window._answered(typed[key]))
                        continue
                    talk(SPOKEN[key][0])
                    if q.kind in ("text", "choice"):
                        until(lambda: on_main(state)[3] is not None)
                        if key == "First name" and "no" not in confirmed:  # a rejected answer is not used
                            talk("no")
                            until(lambda: on_main(state)[3] is None)
                            confirmed.append("no")
                            talk(SPOKEN[key][0])
                            until(lambda: on_main(state)[3] is not None)
                        time.sleep(0.2)
                        assert on_main(state)[:3:2] == (qid, True), "used before the yes"
                        assert sent(srv) == []
                        talk("yes")
                        confirmed.append(key)
                    until(lambda: not on_main(state)[2] or on_main(state)[0] != qid)
            assert len(menus) == 2
        except BaseException as e:
            problems.append(repr(e))
            wx.CallAfter(lambda: p.window and p.window.release())
            p.quitting.set()
            wx.CallAfter(wx.GetApp().ExitMainLoop)

    wx_app = wx.GetApp() or wx.App(False)
    wx_app.SetExitOnFrameDelete(True)
    driver = threading.Thread(target=drive, daemon=True)
    driver.start()
    p.run()
    driver.join(10)
    assert not problems, (problems, p.announcer.history)
    assert sent(srv) == [expected("a")["submission"]], p.announcer.history
    if by_voice:
        assert confirmed == ["no", "First name", "Last name", "Email", "Phone", "Are you authorized"]
        assert mic.starts >= 16
    else:
        assert mic.starts == 0, "the microphone opened without Talk"


def test_a18_voice_is_off_for_a_field_the_user_enters(page, srv, tmp_path):
    mic, heard = Mic(), []
    url = small(page, srv, PRIVATE % "", "go.onclick = () => send({done: true});")

    def open_before():
        v.press_talk()
        assert mic.opened
        return True

    def while_typing():
        assert not mic.opened and not v.is_open, "the microphone stayed open"
        starts = mic.starts
        v.press_talk()
        assert mic.starts == starts and not mic.opened
        page.keyboard.type(SSN)
        return Answer(action="done")

    prompt = replies([("Do you want to continue?", open_before), ("Use headphones", "Continue"), ("go to the field?", "Go to field"),
                      ("Type your", while_typing)])
    run = Run(page, url, tmp_path, prompt)
    v = voice.VoiceInput(run.said, mic, mic, on_result=heard.append)
    run.runner.voice = run.commands.voice = v
    assert run().state == State.SUBMITTED, run.history
    assert voice.BLOCKED in run.history and heard == [] and mic.starts == 1


@pytest.mark.skip(reason="no speech recogniser is installed, so no recorded audio was recognised")
def test_a18_recorded_audio_through_the_real_recogniser():
    pass


# ---- A19: no page advances without a summary and a yes ----

@pytest.mark.parametrize("letter", "bceh")
def test_a19_every_advance_follows_a_summary_and_a_yes(page, srv, tmp_path, monkeypatch, letter):
    real, advances, runs = module.press, [], []

    def press(page_, control, **kw):
        runner = runs[0].runner
        here = [r for r in runner._done.values() if r["page"] == runner._n]
        if not control.visible_text == control.accessible_name == "Submit":
            advances.append((runner._n, here, runs[0].prompt.asked[-1], list(runs[0].history)))
        return real(page_, control, **kw)

    monkeypatch.setattr(module, "press", press)
    original = Run.__call__

    def call(self):
        runs.append(self)
        return original(self)

    monkeypatch.setattr(Run, "__call__", call)
    run = attempt(letter, page, srv, tmp_path)
    assert run.state.state == State.SUBMITTED, run.history
    assert len(advances) >= {"b": 4, "c": 0, "e": 4, "h": 2}[letter]
    for number, records, question, history in advances:
        assert question.kind == "yes_no" and ("Continue" in question.text or "Submit to" in question.text)
        summary = next(m for m in reversed(history) if "Continue to step" in m or m.endswith("Continue?"))
        for r in records:
            if r["by"] != "profile" and r["status"] in ("verified", "confirmed_by_user"):
                if r["private"]:
                    assert f"{r['label']}: answered." in summary, (number, r["label"])
                    assert str(r["value"]) in ("None", "True", "yes") or f": {r['value']}." not in summary
                else:
                    assert f"{r['label']}: {os.path.basename(str(r['value']))}." in summary, (number, r["label"])


@pytest.mark.parametrize("letter", "be")
def test_a19_a_no_at_each_next_keeps_the_page(page, srv, tmp_path, letter):
    steps = []
    for k in range(2, 6):
        srv.reset()

        def no():
            steps.append((page.locator("#progress").inner_text(), k))
            return False

        who = profile(tmp_path, phone="(301) 555-0142") if letter == "b" else profile(tmp_path, **E_PROFILE)
        extra = [] if letter == "b" else [*e_table()[1:], ("go to the field?", each("Go to field", Answer(action="skip"))),
                                          ("Type your Social", handoff(lambda: page.keyboard.type(SSN)))]
        run = Run(page, srv.url + f"/{letter}/", tmp_path, replies([(f"Continue to step {k}?", no), NEXT, *extra]),
                  who=who, receipts=tmp_path / str(k))
        assert run().state == State.STOPPED and sent(srv) == []
        assert page.locator("#progress").inner_text() == f"Step {k - 1} of 5"
    assert steps == [(f"Step {k - 1} of 5", k) for k in range(2, 6)]


def test_a19_a_forward_button_with_another_name_also_gets_a_summary(page, srv, tmp_path):
    url = small(page, srv, "<form onsubmit='return false'><label for=first_name>First name</label>"
                "<input id=first_name><label for=m>Middle name</label><input id=m>"
                "<button type=button id=go>Go on</button></form>",
                "go.onclick = () => { if (document.querySelector('#n')) return send({});"
                " first_name.parentNode.innerHTML = '<h2>More</h2><label for=n>Nickname</label><input id=n>"
                "<button type=button id=end>Submit</button>';"
                " document.querySelector('#end').onclick = () => send({nickname: val('n')}); };")
    run = Run(page, url, tmp_path, replies([("button named Go on", True), NICK,
                                            ("Middle name", "Quinn")]))
    assert run().state == State.SUBMITTED, run.history  # it did advance
    assert run.heard("Middle name: Quinn."), "advanced without reading the answer back"


# ---- A20: every row of the input table ----

def shown(history, output, message):
    assert any(message in m for m in history), ("not in the history", message, history)
    assert any(message in text for kind, text in output.calls if kind in ("speak", "urgent")), "not spoken"


@pytest.mark.parametrize("key,field,bad,message", [
    ("email", "email", "sam@example", "That email address looks incomplete."),
    ("phone", "phone", "555-0142", "That phone number needs an area code."),
    ("start?", "wstart", "2025-13", "That month isn’t valid."),
    ("finish?", "wend", "May 2023", "The end date is before the start date."),
    ("finish, or", "send", "May 2019", "The end date is before the start date."),
    ("resume", "resume", "missing.pdf", "I can’t find that file."),
    ("authorized", "authorized", "perhaps", "That isn’t one of the options."),
    ("first name", "first", "  ", "This question needs an answer."),
    ("city", "city", SSN, "I don’t store Social Security numbers."),
], ids=["email", "phone", "date", "job_dates", "school_dates", "resume", "option", "blank", "profile_ssn"])
def test_a20_interview_row(tmp_path, key, field, bad, message):
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF")
    r = happy(str(resume))
    script = []
    for k, v in pairs(r):
        if k == key:
            script.append((k, bad))
        script.append((k, v))
    out = FakeOutput()
    said = Announcer(out)
    prompt = ScriptedPrompt(script + [("correct", "yes")])
    got = run_interview(prompt, said.say)
    said.close()
    assert got == interview_expected(str(resume))  # nothing but the correct answers
    i = next(n for n, e in enumerate(prompt.errors) if e)
    assert prompt.errors[i] == message and prompt.asked[i] == prompt.asked[i - 1]
    shown(said.history, out, message)


def input_row(page, srv, tmp_path, control, good, bad, message, who=None):
    body = f"<form onsubmit='return false'>{control}<button type=button id=go>Submit</button></form>"
    url = small(page, srv, body, "go.onclick = () => send({x: val('x').split('\\\\').pop()});")
    at_retry = []

    def retry():
        at_retry.append((page.input_value("#x"), run.history[:], sent(srv)))
        return good

    run = Run(page, url, tmp_path, replies([("Thing", each(bad, retry)), ("Email", each(bad, retry)),
                                            ("Phone", each(bad, retry)), ("Start month", each(bad, retry))]),
              who=who or user_profile.Profile())
    assert run().state == State.SUBMITTED, run.history
    value, history, gone = at_retry[0]
    assert value == "" and gone == [], "something changed on the incorrect answer"
    shown(history, run.out, message)
    assert run.prompt.errors.count(message) == 0 or message in run.prompt.errors
    return sent(srv)[0]["fields"]["x"]


ROWS = {
    "email": ("<label for=x>Email</label><input id=x type=email required>",
              "sam@example.com", "sam@example", "That email address looks incomplete."),
    "phone": ("<label for=x>Phone</label><input id=x type=tel required>",
              "301-555-0142", "555-0142", "That phone number needs an area code."),
    "date": ("<label for=x>Start month</label><input id=x type=month required>",
             "2025-06", "2025-13", "That month isn’t valid."),
    "option": ("<label for=x>Thing</label><select id=x required><option value=''>Select</option>"
               "<option>Red</option><option>Blue</option></select>",
               "Blue", "Green", "That isn’t one of the options."),
    "blank": ("<label for=x>Thing</label><input id=x required>",
              "Yes please", "  ", "This question needs an answer."),
}


@pytest.mark.parametrize("row", list(ROWS))
def test_a20_form_row(page, srv, tmp_path, row):
    control, good, bad, message = ROWS[row]
    assert input_row(page, srv, tmp_path, control, good, bad, message) == good


def test_a20_resume_row(page, srv, tmp_path):
    good = tmp_path / "mine.pdf"
    good.write_bytes(b"%PDF")
    control = ("<label for=x>Thing</label><input id=x type=file required "
               "onchange='shows.textContent = x.files[0].name'><p id=shows></p>")
    got = input_row(page, srv, tmp_path, control, str(good), str(tmp_path / "gone.pdf"), "I can’t find that file.")
    assert got == "mine.pdf"


def test_a20_resume_type_row(page, srv, tmp_path):
    good, bad = tmp_path / "mine.pdf", tmp_path / "mine.txt"
    good.write_bytes(b"%PDF")
    bad.write_text("plain")
    url = small(page, srv, "<form onsubmit='return false'><label for=x>Thing</label>"
                "<input id=x type=file accept='.pdf' required "
                "onchange='shows.textContent = x.files[0].name'><p id=shows></p><button type=button id=go>Submit</button></form>",
                "go.onclick = () => send({x: x.files[0].name});")
    run = Run(page, url, tmp_path, replies([("Thing", each(str(bad), str(good)))]), who=user_profile.Profile())
    run()
    assert run.heard("This site doesn’t accept that file type."), sent(srv)
    assert sent(srv)[0]["fields"]["x"] == "mine.pdf"


@pytest.mark.parametrize("link", ["http://jobs.example.com/1", "https://", "not a link",
                                  "https://broken.example.com/1"])
def test_a20_job_link_row_bad(page, srv, tmp_path, link):
    page.context.route("https://broken.example.com/**", lambda r: r.abort())
    run = Run(page, link, tmp_path, replies())
    assert run().state == State.STOPPED and not run.prompt.asked and sent(srv) == []
    assert run.log.find(link) is None
    shown(run.history, run.out, "I can’t open that as a secure job link.")


def test_a20_job_link_row_good(page, srv, tmp_path):
    page.context.route("https://jobs.example.com/1", lambda r: r.fulfill(
        content_type="text/html", body="<h1>Tester at Example Corp</h1>"))
    run = Run(page, "https://jobs.example.com/1", tmp_path, replies([("Is that right?", False)]))
    run()
    assert "jobs.example.com" in run.prompt.asked[0].text
    assert not run.heard("secure job link")


def test_a20_voice_row():
    for words, message in (("", "I didn’t hear an answer."), ("Springfield", None)):
        mic, got, out = Mic(), [], FakeOutput()
        said = Announcer(out)
        clock = iter(range(0, 1000, 10))
        v = voice.VoiceInput(said, mic, mic, clock=lambda: next(clock), on_result=got.append)
        v.press_talk()
        mic.words = words
        v.press_talk()
        said.close()
        assert got == ([words] if words else []) and not mic.opened
        if message:
            shown(said.history, out, message)
        else:
            assert said.history == []


@pytest.mark.parametrize("rejects", [False, True])
def test_a20_site_error_row(page, srv, tmp_path, rejects):
    run = Run(page, two(page, srv, fails="!tries++" if rejects else "false"), tmp_path,
              replies([NEXT, NICK, ("Last name", "Testerson-Example")]))
    assert run().state == State.SUBMITTED, run.history
    said = "The page didn't move on. It says Check the last name."
    if not rejects:
        assert not run.heard("didn't move on") and asked(run.prompt, "Last name") == 0
        assert sent(srv)[0]["fields"]["last_name"] == "Testerson"
        return
    shown(run.history, run.out, said)
    at = next(i for i, m in enumerate(run.history) if m.startswith("The page didn't move on."))
    assert any(m.startswith("Last name") for m in run.history[at + 1:]), "no question after the message"
    assert sent(srv)[0]["fields"] == {"first_name": "Maya", "last_name": "Testerson-Example", "nickname": ""}


@pytest.mark.parametrize("kind,message", [
    ("text", "That email address looks incomplete."), ("text", "That phone number needs an area code."),
    ("text", "That month isn’t valid."), ("text", "The end date is before the start date."),
    ("file", "I can’t find that file."), ("file", "This site doesn’t accept that file type."),
    ("choice", "That isn’t one of the options."), ("text", "This question needs an answer."),
    ("text", "I can’t open that as a secure job link."), ("text", "I don’t store Social Security numbers."),
])
def test_a20_focus_stays_on_the_answer_control(app, frame, kind, message):  # noqa: F811
    q = Question(text="Thing?", kind=kind, options=["Red"] if kind == "choice" else [])
    w = ask(app, frame, q)
    control = frame.answer_control
    frame._answered("x")
    w.get(app)
    frame.status.SetFocus()
    w = ask(app, frame, q, message)
    assert frame.answer_control == control and frame.focus_target == control
    import wx

    if kind == "text":  # macOS gives buttons and radio boxes no keyboard focus by default
        shown_in_window(app, lambda: wx.Window.FindFocus() == control)
    assert message in frame.question_text.GetValue()
    frame.release()
    w.get(app)


# ---- A21: the adapters ----

@pytest.mark.parametrize("provider", ["gemini", "stub"])
def test_a21_a_settings_change_switches_the_adapter(srv, tmp_path, monkeypatch, fake_crypto, provider):
    srv.reset()
    calls = []

    def http(url, headers, body, timeout):  # no network
        calls.append(url)
        return 503, b""

    monkeypatch.setattr(gemini, "_urllib_post", http)
    monkeypatch.setattr(gemini, "_read_key", lambda: "made-up")
    monkeypatch.setattr(app_main, "read_key", lambda: "made-up")
    monkeypatch.setenv("ACCESSIBLEAPPLY_DATA", str(tmp_path / "data"))
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "config.toml").write_text(f'provider = "{provider}"\n')
    user_profile.save_profile(profile(tmp_path), tmp_path / "data" / "profile.bin")
    window = Window(["Apply to a job"], [("Paste the job link", srv.url + "/a/")])
    p = app_main.Application(output=FakeOutput(), receipts=tmp_path / "receipts", practice=True, headless=True)
    p.attach(window)
    work(p)
    assert p.runner.adapter.name == provider and sent(srv) == [expected("a")["submission"]], window.messages
    if provider == "stub":
        assert p.runner.adapter.requests and not calls
    else:
        assert calls and all("generativelanguage" in u for u in calls)


def test_a21_no_file_outside_the_adapters_names_a_provider():
    """Tests, README.md and ACCEPTANCE.md are not part of the program and are left out."""
    names = re.compile(r"gemini|google|openai|anthropic|generativelanguage|cohere|mistral", re.I)
    files = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=ROOT, capture_output=True,
                           text=True, check=True).stdout.split("\n")
    looked = [f for f in files if f and not f.startswith(("app/models/", "tests/"))
              and f not in ("README.md", "ACCEPTANCE.md") and (ROOT / f).is_file()]
    assert "app/config.py" in looked and "app/main.py" in looked
    assert [f for f in looked if names.search((ROOT / f).read_text(errors="ignore"))] == []
