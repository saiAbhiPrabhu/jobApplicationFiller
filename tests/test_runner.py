import itertools
import json
import os
import threading
import urllib.request
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from app import user_profile
from app.announcer import Announcer, FakeOutput
from app.config import Config
from app.prompts import Answer, ScriptedPrompt
from app.runner import _MOVES, START_NOTICE, Commands, Runner
from app.schemas import State
from app.storage import SubmissionLog
from practice_forms.server import start_servers

FORMS = Path(__file__).resolve().parent.parent / "practice_forms"


def expected(letter):
    return json.loads((FORMS / letter / "expected.json").read_text())


@pytest.fixture(scope="module")
def srv():
    port = 18855 + 1000 * int(os.environ.get("TEST_GROUP", 0))  # lets groups run at once
    patch = pytest.MonkeyPatch()
    patch.setattr(user_profile, "_TEST_HOSTS", {f"127.0.0.1:{port}", f"localhost:{port + 1}"})
    s = start_servers(port, port + 1)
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
    pg = browser.new_page()
    yield pg
    pg.close()


def sent(srv):
    return json.loads(urllib.request.urlopen(srv.url + "/submissions").read())


def profile(tmp_path, **contact):
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF-1.4 fake")
    who = {"first_name": "Maya", "last_name": "Testerson", "email": "maya.testerson@example.com",
           "phone": "301-555-0142", "address": {"country": "Canada"}} | contact
    return user_profile.Profile(
        contact=who, files={"resume": str(resume)},
        work=[{"employer": "Sample Widgets Inc", "title": "Support Specialist"}],
        education=[{"school": "Example State University", "degree": "BA Communication"}])


def replies(extra=()):
    """First fragment found in the question wins. A callable reply is called for its value."""
    table = [*extra, ("Is that right?", True), ("Do you want to continue?", True),
             ("hear every answer", False), ("Save this answer", False), ("Submit to", True),
             ("Continue", True), ("What next?", "Stop"), ("authorized to work in this country", "Yes, authorized"),
             ("authorized to work here", "Yes"), ("privacy policy", True),
             ("Why do you want", "I enjoy making products easier to use.")]

    def answer(question, error):
        assert len(prompt.asked) < 60, f"asking in circles: {question.text!r}"
        for fragment, reply in table:
            if fragment in question.text:
                reply = reply() if callable(reply) else reply
                return reply if isinstance(reply, Answer) else Answer(value=reply)
        raise AssertionError(f"Unexpected question: {question.text!r}")

    prompt = ScriptedPrompt(answer)
    return prompt


def make(page, url, tmp_path, prompt, *, commands=None, who=None, on_message=None):
    out = FakeOutput()
    said = Announcer(out, on_message=on_message)
    log = SubmissionLog(tmp_path / "log.json")
    runner = Runner(page, url=url, profile=who or profile(tmp_path), config=Config(), prompt=prompt,
                    announcer=said, log=log, commands=commands or Commands(), test_mode=True)
    return runner, said, log


def asked(prompt, fragment):
    return sum(fragment in q.text for q in prompt.asked)


# A one-field page, so the cases about Submit stay quick. It posts to the real test server.
SMALL = """<!DOCTYPE html><title>Tester at Example Corp</title><h1>Tester at Example Corp</h1>
<form id=f><label for=n>First name</label><input id=n name=first_name %s>
<button>Submit</button></form><p role=alert></p>
<script>f.onsubmit = async e => { e.preventDefault();
  await fetch('/a/submit', {method: 'POST', body: JSON.stringify({first_name: n.value})});
  %s };</script>"""
THANKS = "document.body.innerHTML = '<p>Your application has been received.</p>';"


def small(page, srv, after=THANKS, value=""):
    url = srv.url + "/small/"
    page.route(url, lambda route: route.fulfill(
        content_type="text/html", body=SMALL % (f'value="{value}"' if value else "", after)))
    return url


# ---- the practice forms ----

def test_form_a_reaches_server_exactly_once(page, srv, tmp_path):
    prompt = replies()
    runner, said, log = make(page, srv.url + "/a/", tmp_path, prompt)
    state = runner.run()
    assert state.state == State.SUBMITTED and state.submit_pressed, said.history
    assert sent(srv) == [expected("a")["submission"]]
    assert log.find(srv.url + "/a/")["status"] == "submitted"
    assert (state.company, state.job_title) == ("Example Corp", "Accessibility Analyst")
    assert asked(prompt, "Submit to Example Corp?") == 1
    assert any("confirmation number 100001" in m for m in said.history)


def test_form_b_reaches_server_exactly_once(page, srv, tmp_path):
    prompt = replies([("Save this answer", True)])
    runner, said, _ = make(page, srv.url + "/b/", tmp_path, prompt, who=profile(tmp_path, phone="(301) 555-0142"))
    state = runner.run()
    assert state.state == State.SUBMITTED, said.history
    assert sent(srv) == [expected("b")["submission"]]
    assert state.verified_pages == [1, 2, 3, 4]
    assert asked(prompt, "Continue to step") == 4  # a yes before every Next
    assert [a.question for a in runner.profile.saved_answers] == [
        "Why do you want this job?", "Are you authorized to work here?"]
    assert any("Step 4 of 5" in m for m in said.history)


def test_form_c_keeps_the_users_values_over_a_late_overwrite(page, srv, tmp_path):
    # without work experience: adding the second job belongs to the repeated-sections task
    prompt = replies([
        ("Which one should I keep", lambda: prompt.asked[-1].options[1]),
        ("Do you have work experience?", "No"), ("How did you hear", "Employee referral"),
        ("Referrer name", "Jordan Example"),
    ])
    runner, said, _ = make(page, srv.url + "/c/", tmp_path, prompt)
    state = runner.run()
    assert state.state == State.SUBMITTED, said.history
    want = expected("c")["submission"]
    want["fields"] = {k: v for k, v in want["fields"].items() if not k.startswith("job_")} | {"has_experience": "no"}
    assert sent(srv) == [want]
    assert asked(prompt, "Which one should I keep") >= 1


# ---- saying no, Stop, Pause ----

@pytest.mark.parametrize("no_at", ["Is that right?", "Do you want to continue?", "Submit to"])
def test_no_sends_nothing(page, srv, tmp_path, no_at):
    prompt = replies([(no_at, False)])
    runner, _, log = make(page, small(page, srv), tmp_path, prompt)
    assert runner.run().state == State.STOPPED
    assert sent(srv) == [] and log.find(runner.state.url) is None
    # a No at Submit asks what to do next; the start questions end the run
    assert ("What next?" in prompt.asked[-1].text) == (no_at == "Submit to")
    assert no_at in prompt.asked[-2 if no_at == "Submit to" else -1].text


def test_no_at_next_does_not_advance(page, srv, tmp_path):
    runner, _, _ = make(page, srv.url + "/b/", tmp_path, replies([("Continue to step", False)]))
    assert runner.run().state == State.STOPPED
    assert page.locator("#progress").inner_text() == "Step 1 of 5"


@pytest.mark.parametrize("url", ["http://example.com/job", "not a link"])
def test_bad_link_is_refused(page, srv, tmp_path, url):
    prompt = replies()
    runner, said, _ = make(page, url, tmp_path, prompt)
    assert runner.run().state == State.STOPPED
    assert "I can’t open that as a secure job link." in said.history and not prompt.asked


@pytest.mark.parametrize("how", ["dead", "http"])
def test_link_that_does_not_open_securely(page, srv, tmp_path, how):
    url = srv.url + "/away/"
    page.route(url, lambda r: r.abort() if how == "dead" else r.fulfill(
        status=302, headers={"location": "http://jobs.example.com/1"}))
    page.route("http://jobs.example.com/1", lambda r: r.fulfill(content_type="text/html", body="<h1>Job</h1>"))
    prompt = replies()
    runner, said, _ = make(page, url, tmp_path, prompt)
    assert runner.run().state == State.STOPPED
    assert "I can’t open that as a secure job link." in said.history and not prompt.asked


@pytest.mark.parametrize("when", ["Is that right?", "Do you want to continue?", "Submit to"])
def test_stop_during_a_question_beats_the_yes(page, srv, tmp_path, when):
    commands = Commands()
    prompt = replies([(when, lambda: commands.stop() or True)])
    runner, _, _ = make(page, small(page, srv), tmp_path, prompt, commands=commands)
    assert runner.run().state == State.STOPPED
    assert sent(srv) == []


def test_stop_at_the_plan_fills_nothing(page, srv, tmp_path):
    commands = Commands()
    runner, _, _ = make(page, srv.url + "/a/", tmp_path, replies(), commands=commands,
                        on_message=lambda m: "I can fill" in m and commands.stop())
    assert runner.run().state == State.STOPPED
    assert page.locator("#first_name").input_value() == ""
    assert page.locator("#resume").input_value() == ""


@pytest.mark.parametrize("when", ["Do you want to continue?", "Submit to"])
def test_pause_cancels_the_yes_and_asks_again(page, srv, tmp_path, when):
    commands, times = Commands(), itertools.count()

    def pause_once():
        if next(times) == 0:
            commands.toggle_pause()
            threading.Timer(0.3, commands.toggle_pause).start()
        return True

    prompt = replies([(when, pause_once)])
    runner, _, _ = make(page, small(page, srv), tmp_path, prompt, commands=commands)
    assert runner.run().state == State.SUBMITTED
    assert asked(prompt, when) == 2 and len(sent(srv)) == 1


def test_lock_needs_resume_after_unlock():
    c = Commands()
    c.lock()
    c.toggle_pause()  # ignored while locked
    assert c.should_stop()
    c.unlock()
    assert c.should_stop()
    c.toggle_pause()
    assert not c.should_stop()
    c.stop()
    assert c.should_stop()


# ---- Submit ----

def test_answer_changed_after_the_yes_blocks_submit(page, srv, tmp_path):
    def change():
        page.fill("#n", "Other")
        return True

    yes = iter([change, lambda: False])
    prompt = replies([("Submit to", lambda: next(yes)()), ("Which one should I keep", "Maya")])
    runner, said, log = make(page, small(page, srv), tmp_path, prompt)
    assert runner.run().state == State.STOPPED
    assert sent(srv) == [] and log.find(runner.state.url) is None
    assert any("did not press Submit" in m for m in said.history)
    assert asked(prompt, "Submit to") == 2  # the old yes did not count


def test_no_confirmation_is_unclear_and_not_pressed_again(page, srv, tmp_path):
    alert = "document.querySelector('[role=alert]').textContent = 'Submitted, but no confirmation was returned.';"
    prompt = replies()
    runner, said, log = make(page, small(page, srv, after=alert), tmp_path, prompt)
    state = runner.run()
    assert state.state == State.SUBMIT_UNCLEAR and state.submit_pressed
    assert len(sent(srv)) == 1 and asked(prompt, "Submit to") == 1
    assert log.find(state.url)["status"] == "submit_pressed"
    assert said.history[-1].endswith("I won't press it again.")


@pytest.mark.parametrize("status, words", [("submit_pressed", "is unclear"), ("submitted", "already submitted")])
def test_earlier_submission_is_warned_about(page, srv, tmp_path, status, words):
    url = small(page, srv)
    prompt = replies([("apply again?", False)])
    runner, _, log = make(page, url, tmp_path, prompt)
    log.mark_pressed(url, "Example Corp", "Tester")
    if status == "submitted":
        log.mark_submitted(url)
    assert runner.run().state == State.STOPPED
    assert words in prompt.asked[-1].text and sent(srv) == []


def test_prefilled_value_that_differs_is_the_users_choice(page, srv, tmp_path):
    prompt = replies([("Which one should I keep", "Mya")])
    runner, _, _ = make(page, small(page, srv, value="Mya"), tmp_path, prompt)
    assert runner.run().state == State.SUBMITTED
    assert page.evaluate("1") == 1 and len(sent(srv)) == 1
    assert sent(srv)[0]["fields"] == {"first_name": "Mya"}


def test_field_the_user_must_enter_is_handed_over_and_stop_ends_it(page, srv, tmp_path):
    url = srv.url + "/pw/"
    page.route(url, lambda r: r.fulfill(content_type="text/html", body=(
        "<h1>Tester at Example Corp</h1><form><label for=s>Social Security number</label>"
        "<input id=s><button>Submit</button></form>")))
    runner, _, _ = make(page, url, tmp_path, replies([("go to the field?", "Stop")]))
    assert runner.run().state == State.STOPPED
    assert page.input_value("#s") == "" and sent(srv) == []


def test_a_sensitive_profile_answer_is_never_used_unasked(page, srv, tmp_path, monkeypatch):
    """Even if a match slips through for a sensitive field, the user is asked first."""
    from app import runner as module
    real = module.read_page

    def sensitive(*args):
        info = real(*args)
        info.fields = [f.model_copy(update={"sensitivity": module.Sensitivity.USER_APPROVES}) for f in info.fields]
        return info

    monkeypatch.setattr(module, "read_page", sensitive)
    prompt = replies([("your profile says Maya", False), ("First name", "Typed")])
    runner, said, _ = make(page, small(page, srv), tmp_path, prompt)
    monkeypatch.setattr(module, "match_page", lambda new, *a, **k: module_match(new))
    assert runner.run().state == State.SUBMITTED, said.history
    assert asked(prompt, "your profile says Maya") == 1
    assert sent(srv)[0]["fields"] == {"first_name": "Typed"}


def module_match(new):
    from app.matcher import MatchOutcome
    from app.schemas import Match
    from decimal import Decimal
    return MatchOutcome(matches={f.field_id: Match(field_id=f.field_id, profile_key="contact.first_name",
                                                   confidence=1.0) for f in new},
                        ask=[], raised={}, cost=Decimal(0), rules_only=True, error=None)


@pytest.mark.parametrize("earlier", [None, "submitted"])
def test_rejected_submit_is_taken_back_out_of_the_log(page, srv, tmp_path, earlier):
    reject = ("n.setAttribute('aria-invalid', 'true'); n.setAttribute('aria-describedby', 'e');"
              "document.querySelector('[role=alert]').id = 'e'; e = document.getElementById('e');"
              "e.textContent = 'Enter a longer name.';")
    prompt = replies([("apply again?", True), ("First name", Answer(action="stop"))])
    url = small(page, srv, after=reject)
    runner, said, log = make(page, url, tmp_path, prompt)
    if earlier:
        log.mark_pressed(url, "Example Corp", "Tester")
        log.mark_submitted(url)
    state = runner.run()
    assert state.state == State.STOPPED and not state.submit_pressed, said.history
    assert (log.find(url) or {}).get("status") == earlier


def test_unexpected_error_is_said_without_its_text(page, srv, tmp_path, monkeypatch):
    runner, said, _ = make(page, small(page, srv), tmp_path, replies())
    monkeypatch.setattr(runner, "_plan", lambda info: {}["secret value"])
    assert runner.run().state == State.STOPPED
    assert "KeyError" in said.history[-1] and "secret" not in " ".join(said.history)


def test_heading_changed_after_the_yes_blocks_next(page, srv, tmp_path):
    def change():
        page.evaluate("[...document.querySelectorAll('h2')].find(h => h.getClientRects().length).textContent = 'Else'")
        return True

    answers = iter([change, lambda: False])
    prompt = replies([("Continue to step", lambda: next(answers)())])
    runner, said, _ = make(page, srv.url + "/b/", tmp_path, prompt)
    assert runner.run().state == State.STOPPED
    assert any("did not press Next" in m for m in said.history)
    assert page.locator("#progress").inner_text() == "Step 1 of 5"


# ---- state table ----

def test_every_illegal_transition_is_refused(tmp_path):
    runner, said, _ = make(None, "https://jobs.example.com/1", tmp_path, replies())
    legal = 0
    for start, end in itertools.product(State, State):
        runner.state.state = start
        if end in _MOVES[start]:
            runner._move(end)
            legal += 1
        else:
            with pytest.raises(ValueError):
                runner._move(end)
            assert runner.state.state == start
    assert State.ADVANCING not in _MOVES[State.VERIFYING] and legal == sum(map(len, _MOVES.values()))
    assert _MOVES[State.SUBMITTED] == set() and _MOVES[State.STOPPED] == {State.CONFIRMING_JOB}
    said.close()
