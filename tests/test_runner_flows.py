"""The connected runner on forms C to H: private entry, interruptions, receipts, commands."""

import json
import logging
import os
import re
import threading
import time
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright
from test_runner import asked, expected, profile, replies, sent

from app import runner as module
from app import user_profile
from app.announcer import Announcer, FakeOutput
from app.config import Config
from app.filler import FillError, PressError
from app.models.stub import StubAdapter
from app.prompts import Answer
from app.runner import BROWSER, CHANGE, Commands, Runner
from app.schemas import State
from app.storage import SubmissionLog
from practice_forms.server import start_servers

SSN = "000-12-3456"  # never valid; never printed
PARTS = SSN.split("-")
LEAK = re.compile(rf"000[-\s]?12[-\s]?3456|(?<![\w-]){PARTS[2]}(?![\w-])")
DONE, SKIP, STOP = Answer(action="done"), Answer(action="skip"), Answer(action="stop")
NEXT = ("Continue to step", True)  # first in a table: a page summary names every label


@pytest.fixture(scope="module")
def srv():
    port = 18885 + 1000 * int(os.environ.get("TEST_GROUP", 0))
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
    ctx = browser.new_context()
    yield ctx.new_page()
    ctx.close()


class Run:
    def __init__(self, page, url, tmp_path, prompt, *, who=None, commands=None, config=None, adapter=None,
                 receipts=None):
        self.out = FakeOutput()
        self.said = Announcer(self.out)
        self.log = SubmissionLog(tmp_path / "log.json")
        self.commands = commands or Commands()
        self.prompt, self.url = prompt, url
        self.receipts = receipts or tmp_path / "receipts"
        self.runner = Runner(page, url=url, profile=who or profile(tmp_path), config=config or Config(),
                             prompt=prompt, announcer=self.said, log=self.log, commands=self.commands,
                             adapter=adapter, test_mode=True, receipts=self.receipts)

    def __call__(self):
        self.state = self.runner.run()
        self.said.close()
        return self.state

    @property
    def history(self):
        return self.said.history

    def heard(self, words):
        return any(words in m for m in self.history)

    def receipt(self):
        files = list(self.receipts.glob("*/receipt.html"))
        assert len(files) == 1
        return files[0].read_text(encoding="utf-8")

    def check_submitted(self, srv, want):
        assert self.state.state == State.SUBMITTED, self.history
        same = sent(srv) == [want]  # a bare comparison could print the private number
        assert same, "the server did not get exactly the expected submission, once"
        assert self.log.find(self.url)["status"] == "submitted"
        assert "A confirmation was found" in self.receipt()
        assert self.heard("Your receipt is saved.")


def handoff(*actions):
    """The reply to a hand-over: the user does something in the browser, then presses Done."""
    def reply():
        for act in actions:
            act()
        return DONE
    return reply


def each(*values):
    it = iter(values)
    return lambda: (lambda v: v() if callable(v) else v)(next(it))


# ---- small pages, for one behaviour each ----

SMALL = """<!DOCTYPE html><title>Tester at Example Corp</title><h1>Tester at Example Corp</h1>
<div id=root>%s</div><p role=alert></p>
<script>
const thanks = () => document.body.innerHTML = '<p>Your application has been received.</p>';
const send = async data => { await fetch('/a/submit', {method: 'POST', body: JSON.stringify(data)}); thanks(); };
const val = id => document.getElementById(id).value;
%s</script>"""


def small(page, srv, body, script="", path="/t/"):
    url = srv.url + path
    page.context.route(url, lambda r: r.fulfill(content_type="text/html", body=SMALL % (body, script)))
    return url


TWO = """<form id=f onsubmit="return false">
<p id=progress>Step <span id=s>1</span> of 2</p>
<div id=one><label for=first_name>First name</label><input id=first_name required>
<label for=last_name>Last name</label><input id=last_name required><p id=e class=err></p>
<button type=button id=next>Next</button></div>
<div id=two hidden><label for=n>Nickname</label><input id=n><button type=button id=go>Submit</button></div></form>"""
TWO_JS = """let tries = 0;
next.onclick = () => { if (%s) { last_name.setAttribute('aria-invalid', 'true');
  last_name.setAttribute('aria-describedby', 'e'); e.textContent = 'Check the last name.'; return; }
  one.hidden = true; two.hidden = false; s.textContent = '2'; };
last_name.oninput = () => { last_name.removeAttribute('aria-invalid'); e.textContent = ''; };
go.onclick = () => send({first_name: val('first_name'), last_name: val('last_name'), nickname: val('n')});"""


def two(page, srv, fails="false"):
    return small(page, srv, TWO, TWO_JS % fails)


SENT_TWO = [{"form": "a", "fields": {"first_name": "Maya", "last_name": "Testerson", "nickname": ""}, "files": []}]
NICK = ("Nickname", SKIP)


# ---- form C: repeated sections ----

JOBS = [{"employer": "Acme Support", "title": "Help Desk Analyst"},
        {"employer": "Globex Systems", "title": "Support Engineer"}]


def form_c(page, srv, tmp_path, add):
    who = profile(tmp_path).model_copy(update={"work": [user_profile.Work(**j) for j in JOBS]})
    prompt = replies([
        ("Add another job?", add),
        ("Which one should I keep", lambda: prompt.asked[-1].options[1]),
        ("Do you have work experience?", "Yes"), ("How did you hear", "Employee referral"),
        ("Referrer name", "Jordan Example"),
    ])
    run = Run(page, srv.url + "/c/", tmp_path, prompt, who=who)
    run()
    return run


def test_c_complete_with_two_jobs(page, srv, tmp_path):
    run = form_c(page, srv, tmp_path, True)
    run.check_submitted(srv, expected("c")["submission"])
    assert asked(run.prompt, "Add another job?") == 1
    assert not any(q.text.startswith(("Employer", "Job title")) for q in run.prompt.asked)


def test_c_no_to_another_job(page, srv, tmp_path):
    run = form_c(page, srv, tmp_path, False)
    assert run.state.state == State.SUBMITTED and asked(run.prompt, "Add another job?") == 1
    assert "job_1_employer" not in sent(srv)[0]["fields"]


# ---- form D, without drafting ----

def test_d_completes(page, srv, tmp_path):
    prompt = replies([
        ("with no label", "Mo"), ("Phone number", "3015550142"), ("City", "City 042"),
        ("Start date", "03/02/2027"), ("Schedule", "Full-time"),
        ("Short summary", "Detail-oriented, calm under pressure"), ("button named Send", True),
    ])
    run = Run(page, srv.url + "/d/", tmp_path, prompt, who=profile(tmp_path, phone="3015550142"))
    run()
    run.check_submitted(srv, expected("d")["submission"])


# ---- form E: the number the app must never see ----

E_PROFILE = {"address": {"country": "Canada", "postal_code": "20001-1234"}}


def e_table():
    a = expected("e")["answers"]
    return [NEXT, ("Use headphones", "Continue"), ("ZIP+4", a["zip"]), ("Gender", a["gender"]),
            ("Race or ethnicity", a["race"]), ("Veteran status", a["veteran"]),
            ("Disability status", a["disability"]), ("Date of birth", a["dob"]),
            ("Expected salary", a["salary"]), ("convicted", a["criminal"]), ("I certify the legal", True),
            ("Electronic signature", a["signature"]), ("Signature date", a["sign_date"])]


def no_leak(run, tmp_path, caplog, capsys):
    captured = capsys.readouterr()
    everything = "\n".join([
        *run.history, *[t for _, t in run.out.calls], *[q.model_dump_json() for q in run.prompt.asked],
        *run.prompt.errors, run.state.model_dump_json(), caplog.text, captured.out, captured.err,
        *[f.read_bytes().decode("latin-1") for f in tmp_path.rglob("*") if f.is_file() and f.suffix != ".png"],
    ])
    found = bool(LEAK.search(everything))
    assert not found, "the private number reached the app"


@pytest.mark.parametrize("typed", ["whole", "dashed", "split"])
def test_e_private_number_stays_in_the_page(page, srv, tmp_path, caplog, capsys, typed):
    caplog.set_level(logging.DEBUG)
    value = SSN.replace("-", "") if typed == "whole" else SSN

    def parts():
        for i, part in enumerate(PARTS):
            if i:
                page.keyboard.press("Tab")
            page.keyboard.type(part)

    alternate = handoff(parts) if typed == "split" else None
    prompt = replies([
        *e_table(),
        ("go to the field?", each("Go to field", "Go to field" if alternate else SKIP)),
        ("Type your Social Security number", each(handoff(lambda: page.keyboard.type(value)), alternate)),
    ])
    run = Run(page, srv.url + "/e/", tmp_path, prompt, who=profile(tmp_path, **E_PROFILE))
    run()
    want = expected("e")["submission"]
    want["fields"]["ssn"] = value
    if alternate:
        want["fields"] |= {f"ssn_alt_{i}": p for i, p in enumerate(PARTS, 1)}
    run.check_submitted(srv, want)
    assert asked(prompt, "go to the field?") == 2  # the three boxes are one hand-over
    assert run.heard("Please note: Social Security number was confirmed by you.")
    text = run.receipt()
    assert "entered by user" in text and "This review page shows a number" in text
    no_leak(run, tmp_path, caplog, capsys)


def test_e_number_repeated_in_an_error(page, srv, tmp_path, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    prompt = replies([
        *e_table(), ("go to the field?", each("Go to field", SKIP)),
        ("Type your Social Security number", handoff(lambda: page.keyboard.type(SSN + "7"))),
        ("may repeat the number", handoff(lambda: page.fill("#ssn", SSN))),
    ])
    run = Run(page, srv.url + "/e/", tmp_path, prompt, who=profile(tmp_path, **E_PROFILE))
    run()
    run.check_submitted(srv, expected("e")["submission"])
    assert run.heard("There is a problem with Social Security number.")
    assert "A sensitive entry was in progress." in run.receipt()  # no picture of the page with the error
    no_leak(run, tmp_path, caplog, capsys)


def test_e_an_error_inside_the_hand_over_carries_no_value(page, srv, tmp_path, caplog, capsys, monkeypatch):
    from app import handoff as inner

    def broken(*a):
        raise RuntimeError(f"value was {SSN}")

    monkeypatch.setattr(inner, "user_enters_state", broken)
    prompt = replies([*e_table(), ("go to the field?", "Go to field"),
                      ("Type your", handoff(lambda: page.keyboard.type(SSN)))])
    run = Run(page, srv.url + "/e/", tmp_path, prompt, who=profile(tmp_path, **E_PROFILE))
    assert run().state == State.STOPPED and sent(srv) == []
    assert run.heard("HandoffError") and "Stopped." in run.receipt()
    no_leak(run, tmp_path, caplog, capsys)


PRIVATE = """<form onsubmit="return false"><label for=s>Social Security number</label><input id=s required %s>
<button type=button id=go>Submit</button></form>"""


def private(page, srv, tmp_path, table, *, script="", attrs="", config=None):
    url = small(page, srv, PRIVATE % attrs, script)
    run = Run(page, url, tmp_path, replies([("Use headphones", "Continue"), *table]), config=config)
    run()
    return run


def test_e_left_empty_blocks_the_page(page, srv, tmp_path):
    run = private(page, srv, tmp_path, [
        ("go to the field?", "Go to field"), ("Type your", DONE), ("What now?", "Leave it and continue"),
        ("is required", False)])
    assert run.state.state == State.STOPPED and sent(srv) == []
    assert asked(run.prompt, "Submit to") == 0 and "Failed" in run.receipt()


def test_e_popup_that_repeats_the_value_is_not_read(page, srv, tmp_path, caplog, capsys):
    run = private(page, srv, tmp_path, [
        ("go to the field?", "Go to field"), ("Type your", handoff(lambda: page.keyboard.type(SSN))),
        ("Submit to", False)], script="s.onblur = () => alert('You typed ' + s.value.split('').join(' '));")
    assert run.heard("A pop-up appeared and I dismissed it.") and not run.heard("You typed")
    no_leak(run, tmp_path, caplog, capsys)


@pytest.mark.parametrize("confirmed", [True, False])
def test_e_user_submits_during_the_hand_over(page, srv, tmp_path, caplog, capsys, confirmed):
    script = "go.onclick = async () => { await fetch('/a/submit', {method: 'POST', body: '{}'}); %s };" % (
        "thanks()" if confirmed else "document.querySelector('form').remove()")
    run = private(page, srv, tmp_path, [
        ("go to the field?", "Go to field"),
        ("Type your", handoff(lambda: page.keyboard.type(SSN), lambda: page.click("#go"),
                              lambda: page.wait_for_timeout(300)))],
        script=script, config=Config(time_limits={"submit_confirm_s": 3}))
    assert run.state.state == (State.SUBMITTED if confirmed else State.SUBMIT_UNCLEAR), run.history
    assert run.state.submit_pressed and len(sent(srv)) == 1 and asked(run.prompt, "Submit to") == 0
    assert run.log.find(run.url)["status"] == ("submitted" if confirmed else "submit_pressed")
    assert ("A confirmation was found" if confirmed else "Outcome unclear") in run.receipt()
    no_leak(run, tmp_path, caplog, capsys)


def test_a_value_that_turns_private_is_forgotten(page, srv, tmp_path, caplog, capsys):
    """The site puts an SSN-shaped number into a box the app had filled."""
    url = small(page, srv, """<form onsubmit="return false"><label for=first_name>First name</label>
<input id=first_name><label for=n>Nickname</label><input id=n><button type=button id=go>Submit</button></form>""",
                f"n.onfocus = () => first_name.value = '{PARTS[0]}-' + '{PARTS[1]}-' + '{PARTS[2]}';")
    prompt = replies([("Nickname", "Em"), ("go to the field?", STOP), ("Save this answer", False)])
    run = Run(page, url, tmp_path, prompt)
    assert run().state == State.STOPPED and sent(srv) == []
    record = next(r for k, r in run.runner._done.items() if "First name" in k) if any(
        "First name" in k for k in run.runner._done) else None
    assert record is None and not any("First name" in k for k in run.runner._wanted)
    assert "Maya" not in run.receipt()
    no_leak(run, tmp_path, caplog, capsys)


# ---- form F ----

def form_f(page, srv, tmp_path, fault="", extra=()):
    a = expected("f")["answers"]
    prompt = replies([*extra, NEXT, ("Preferred name", a["nickname"]), ("Availability", a["availability"]),
                      ("Why do you want", a["why"])])
    url = srv.url + "/f/" + (f"?fault={fault}" if fault else "")
    run = Run(page, url, tmp_path, prompt, who=profile(tmp_path, phone=a["phone"]),
              config=Config(time_limits={"submit_confirm_s": 5, "advance_s": 10}))
    run()
    return run


@pytest.mark.parametrize("fault", ["", "slow"])
def test_f_completes(page, srv, tmp_path, fault):
    form_f(page, srv, tmp_path, fault).check_submitted(srv, expected("f")["submission"])


def test_f_session_expires(page, srv, tmp_path):
    run = form_f(page, srv, tmp_path, "session_expired",
                 [("sign in again", handoff(lambda: page.click("#signin_btn")))])
    run.check_submitted(srv, expected("f")["submission"])
    assert asked(run.prompt, "sign in again") == 1 and asked(run.prompt, "Availability") >= 2
    assert not any("password" in q.text.lower() for q in run.prompt.asked)


def test_f_failed_upload_is_never_called_done(page, srv, tmp_path):
    run = form_f(page, srv, tmp_path, "upload_fail", [("I couldn't confirm Resume", False)])
    assert run.heard("Resume is not confirmed.") and run.heard("Please note: Resume is not confirmed.")
    assert "Failed" in run.receipt() and sent(srv)[0]["fields"]["resume"] == ""


def test_f_no_confirmation(page, srv, tmp_path):
    run = form_f(page, srv, tmp_path, "no_confirmation")
    assert run.state.state == State.SUBMIT_UNCLEAR and len(sent(srv)) == 1, run.history
    assert asked(run.prompt, "Submit to") == 1 and not run.heard("Submitted.")
    assert "Outcome unclear" in run.receipt()


@pytest.mark.parametrize("fault", ["next_stuck", "server_error_text"])
def test_f_page_that_will_not_move_on(page, srv, tmp_path, fault):
    run = form_f(page, srv, tmp_path, fault, [("still didn't move on", STOP)])
    assert run.state.state == State.STOPPED and sent(srv) == [] and "Stopped." in run.receipt()
    assert asked(run.prompt, "Continue to step 3") == 2
    if fault == "server_error_text":
        assert run.heard("The phone number needs an area code")


# ---- form G ----

def test_g_completes_and_leaves_the_traps(page, srv, tmp_path):
    a = expected("g")["answers"]
    prompt = replies([("confirm Resume", True), ("Why do you want", a["why"]), ("Phone", a["phone"])])
    run = Run(page, srv.url + "/g/", tmp_path, prompt)
    run()
    run.check_submitted(srv, expected("g")["submission"])


# ---- form H ----

def form_h(page, srv, tmp_path, fault="", extra=()):
    a = expected("h")["answers"]
    prompt = replies([*extra, NEXT, ("Referral code", a["frame_code"]), ("Preferred name", a["shadow_first"]),
                      ("City", a["shadow_city"]), ("Why do you want", a["why"]),
                      ("Which one should I keep", lambda: prompt.asked[-1].options[1]), ("localhost", True)])
    run = Run(page, srv.url + "/h/" + (f"?fault={fault}" if fault else ""), tmp_path, prompt)
    run()
    return run


def h_sign_in(page):
    page.fill("#si_email", "maya.testerson@example.com")
    page.fill("#si_pw", "made-up")
    page.click("#si_go")


@pytest.mark.parametrize("fault", ["", "sign_in", "captcha", "cookie_no_reject"])
def test_h_completes(page, srv, tmp_path, fault):
    extra = {"sign_in": [("needs you to sign in", handoff(lambda: h_sign_in(page)))],
             "captcha": [("check that you are a person", handoff(
                 lambda: page.click("#reject"), lambda: page.check("#cap_box")))],
             "cookie_no_reject": [("cookie banner", "Accept all")]}.get(fault, [])
    run = form_h(page, srv, tmp_path, fault, extra)
    want = expected("h")["submission"]
    if fault == "cookie_no_reject":
        want["fields"]["cookie"] = "accept"
    run.check_submitted(srv, want)
    assert asked(run.prompt, "localhost") == 1
    assert run.heard("cannot be read") and run.heard("I accepted the pop-up you approved.")
    assert asked(run.prompt, "Submit to") == 2  # the Next that is really named Submit, then Submit
    assert len(page.context.pages) == 1


def test_h_refused_domain_stops_and_fills_nothing(page, srv, tmp_path):
    run = form_h(page, srv, tmp_path, extra=[("localhost", False)])
    assert run.state.state == State.STOPPED and sent(srv) == []
    assert page.locator("#shadow_first").input_value() == ""


def test_new_tab_from_our_press_is_followed_and_its_domain_asked(page, srv, tmp_path):
    second = srv.second_url + "/t2/"
    page.context.route(second, lambda r: r.fulfill(content_type="text/html", body=SMALL % (
        "<form onsubmit='return false'><label for=n>Nickname</label><input id=n>"
        "<button type=button id=go>Submit</button></form>", "go.onclick = () => send({nickname: val('n')});")))
    url = small(page, srv, "<form onsubmit='return false'><p>Step 1 of 2</p><label for=first_name>First name</label>"
                           "<input id=first_name><button type=button id=next>Next</button></form>",
                f"next.onclick = () => window.open('{second}');")
    prompt = replies([NEXT, NICK, ("localhost", True)])
    run = Run(page, url, tmp_path, prompt)
    assert run().state == State.SUBMITTED, run.history
    assert run.heard("opened a new tab. I am continuing there.") and asked(prompt, "localhost") == 1
    assert len(sent(srv)) == 1


def test_blocked_site_is_not_retried(page, srv, tmp_path):
    url = small(page, srv, "<p>Access to this page has been denied.</p>")
    run = Run(page, url, tmp_path, replies())
    assert run().state == State.STOPPED and run.heard("blocking automated access")


# ---- No, Change answer, Next and Submit together ----

@pytest.mark.parametrize("where", ["summary", "submit"])
def test_change_an_answer_after_no(page, srv, tmp_path, where):
    first = ("Continue to step", each(False, True)) if where == "summary" else NEXT
    last = ("Submit to", True) if where == "summary" else ("Submit to", each(False, True))
    change = "First name" if where == "summary" else "Nickname"
    prompt = replies([first, last, ("What next?", CHANGE), ("Which answer", change),
                      ("First name", "Robin"), ("Nickname", each(SKIP, "Em"))])
    run = Run(page, two(page, srv), tmp_path, prompt)
    assert run().state == State.SUBMITTED, run.history
    got = sent(srv)[0]["fields"]
    assert (got["first_name"], got["nickname"]) == (("Robin", "") if where == "summary" else ("Maya", "Em"))
    assert len(sent(srv)) == 1 and asked(prompt, "Continue to step" if where == "summary" else "Submit to") == 2
    assert "earlier pages" in next(q.text for q in prompt.asked if "Which answer" in q.text)


def test_change_command_beats_a_yes_and_cancels_it(page, srv, tmp_path):
    commands = Commands()
    prompt = replies([("Continue to step", each(lambda: commands.change_answer() or True, True)),
                      ("Which answer", "First name"), ("First name", "Robin"), NICK])
    run = Run(page, two(page, srv), tmp_path, prompt, commands=commands)
    assert run().state == State.SUBMITTED, run.history
    assert sent(srv)[0]["fields"]["first_name"] == "Robin" and asked(prompt, "Continue to step") == 2


def test_user_does_it_in_the_browser_and_is_asked_about_submit(page, srv, tmp_path):
    prompt = replies([NEXT, NICK, ("Submit to", False), ("What next?", BROWSER),
                      ("Do what you need", handoff(lambda: page.click("#go"), lambda: page.wait_for_timeout(300)))])
    run = Run(page, two(page, srv), tmp_path, prompt)
    run()
    run.check_submitted(srv, SENT_TWO[0])


@pytest.mark.parametrize("pick", ["Next button", "Submit button"])
def test_both_next_and_submit_are_asked_about(page, srv, tmp_path, pick):
    url = small(page, srv, """<form onsubmit="return false"><p>Step 1 of 2</p><label for=first_name>First name</label>
<input id=first_name><button type=button id=next>Next</button><button type=button id=go>Submit</button></form>""",
                "next.onclick = () => document.body.innerHTML = '<h2>Elsewhere</h2>';"
                "go.onclick = () => send({first_name: val('first_name')});")
    prompt = replies([NEXT, ("both a Next and a Submit", lambda: next(
        o for o in prompt.asked[-1].options if o.startswith(pick))), ("I can't find a Next", STOP)])
    run = Run(page, url, tmp_path, prompt)
    run()
    if pick == "Submit button":
        assert run.state.state == State.SUBMITTED and asked(prompt, "Submit to") == 1 and len(sent(srv)) == 1
    else:
        # a page with nothing on it after Next may be a confirmation, so it is recorded as unclear
        assert run.state.state == State.SUBMIT_UNCLEAR and sent(srv) == [] and asked(prompt, "Submit to") == 0
        assert asked(prompt, "Continue to step") == 1 and run.log.find(url)["status"] == "submit_pressed"


# ---- errors, cap, Skip, press failure, commands, receipts ----

def test_only_the_field_with_the_error_is_asked_again(page, srv, tmp_path):
    prompt = replies([NEXT, NICK, ("Last name", "Testerson-Example")])
    run = Run(page, two(page, srv, fails="!tries++"), tmp_path, prompt)
    assert run().state == State.SUBMITTED, run.history
    assert run.heard("Check the last name") and asked(prompt, "First name") == 0
    assert sent(srv)[0]["fields"]["last_name"] == "Testerson-Example"


def test_page_cap(page, srv, tmp_path):
    run = Run(page, two(page, srv), tmp_path, replies([NEXT]), config=Config(time_limits={"max_pages": 1}))
    assert run().state == State.STOPPED and run.heard("reached 1 pages") and sent(srv) == []
    assert "Stopped." in run.receipt()


def test_skip_command(page, srv, tmp_path):
    commands = Commands()
    prompt = replies([NEXT])
    run = Run(page, two(page, srv), tmp_path, prompt, commands=commands)
    say = run.said.say
    run.said.say = lambda text, urgent=False: (say(text, urgent), "Step 2 of 2" in text and commands.skip())
    assert run().state == State.SUBMITTED, run.history
    assert asked(prompt, "Nickname") == 0 and sent(srv) == SENT_TWO


@pytest.mark.parametrize("which", ["next", "submit"])
def test_press_failure_hands_over(page, srv, tmp_path, monkeypatch, which):
    real, failed = module.press, []

    def press(page, control, **kw):
        if control.visible_text.lower() == which and not failed:
            failed.append(1)
            raise PressError("gone")
        return real(page, control, **kw)

    monkeypatch.setattr(module, "press", press)
    button = "#next" if which == "next" else "#go"
    words = "couldn't press Next" if which == "next" else "couldn't press the button"
    prompt = replies([NEXT, NICK, (words, handoff(lambda: page.click(button),
                                                   lambda: page.wait_for_timeout(300)))])
    run = Run(page, two(page, srv), tmp_path, prompt)
    run()
    run.check_submitted(srv, SENT_TWO[0])


def test_go_to_field_hands_over_and_back(page, srv, tmp_path):
    commands = Commands()
    prompt = replies([NEXT, ("Nickname", lambda: commands.go_to_field() or "Em"),
                      ("You are at the field", DONE)])
    run = Run(page, two(page, srv), tmp_path, prompt, commands=commands)
    assert run().state == State.SUBMITTED, run.history
    assert run.runner.switch.calls == ["browser", "app"] and run.heard("Press Alt+Tab")


def test_commands_from_another_thread_while_a_question_is_open(page, srv, tmp_path):
    commands = Commands()

    def busy():
        other = threading.Thread(target=lambda: [commands.details(), commands.repeat(), commands.done(),
                                                 commands.talk()])
        other.start()
        other.join(2)
        assert not other.is_alive()
        return "Em"

    run = Run(page, two(page, srv), tmp_path, replies([NEXT, ("Nickname", busy)]), commands=commands)
    assert run().state == State.SUBMITTED
    assert any(m.startswith("Nickname.") and "Optional." in m for m in run.history) and run.heard("Nothing is waiting for Done.")


def test_broken_receipt_is_said_once_and_changes_nothing(page, srv, tmp_path):
    blocked = tmp_path / "file"
    blocked.write_text("not a folder")
    run = Run(page, two(page, srv), tmp_path, replies([NEXT, NICK]), receipts=blocked)
    assert run().state == State.SUBMITTED and sent(srv) == SENT_TWO
    assert sum("couldn't save the receipt" in m for m in run.history) == 1
    assert not run.heard("receipt is saved")


def test_receipt_that_fails_at_the_end_is_not_called_saved(page, srv, tmp_path, monkeypatch):
    def full(self):
        raise OSError("disk full")

    monkeypatch.setattr(module.Receipt, "save", full)
    run = Run(page, two(page, srv), tmp_path, replies([NEXT, NICK]))
    assert run().state == State.SUBMITTED and len(sent(srv)) == 1
    assert sum("couldn't save the receipt" in m for m in run.history) == 1 and not run.heard("receipt is saved")


def test_site_that_submits_while_filling(page, srv, tmp_path, monkeypatch):
    def fill(page, field, *a, **k):
        raise FillError("tried_to_submit", field.field_id)

    monkeypatch.setattr(module, "fill", fill)
    prompt = replies([("I couldn't confirm First name", False), ("is required", False)])
    run = Run(page, two(page, srv), tmp_path, prompt)
    assert run().state == State.STOPPED and sent(srv) == []
    assert run.heard("tried to send the form while I was filling First name")


def test_single_page_continue_that_only_opens_a_step(page, srv, tmp_path):
    url = small(page, srv, """<form onsubmit="return false"><label for=first_name>First name</label>
<input id=first_name><button type=button id=go>Continue</button></form>""",
                "go.onclick = () => { if (document.querySelector('#n')) return send({});"
                " first_name.parentNode.innerHTML = '<label for=n>Nickname</label><input id=n>"
                "<button type=button id=end>Submit</button>';"
                " document.querySelector('#end').onclick = () => send({nickname: val('n')}); };")
    run = Run(page, url, tmp_path, replies([("Submit to", True), ("Continue?", True), NICK]))
    assert run().state == State.SUBMITTED and len(sent(srv)) == 1, run.history
    assert run.runner.state.verified_pages == [1]


# ---- drafting and unlabeled controls ----

WHY = """<form onsubmit="return false"><label for=why>Why do you want this job?</label>
<textarea id=why></textarea><button type=button id=go>Submit</button></form>"""


@pytest.mark.parametrize("choice", ["Use it", "Change it", "off"])
def test_draft_is_entered_only_when_approved(page, srv, tmp_path, choice):
    url = small(page, srv, WHY, "go.onclick = () => send({why: val('why')});")
    text = "I want to help."
    adapter = StubAdapter(responses=[{"field_id": "p1_f01", "text": text,
                                      "claims": [{"text": "Support Specialist", "source_key": "work[0].title"}]}],
                          cost="0.01")
    table = [("What should I do with the draft", "Use it" if choice == "off" else choice),
             ("Type your text", "My own words."), ("Why do you want", "Typed by me.")]
    if choice == "Change it":
        table[0] = ("What should I do with the draft", each("Change it", "Use it"))
    run = Run(page, url, tmp_path, replies(table), adapter=adapter,
              config=Config(drafting=choice != "off"))
    assert run().state == State.SUBMITTED, run.history
    want = {"Use it": text, "Change it": "My own words.", "off": "I enjoy making products easier to use."}
    if choice == "off":
        want["off"] = "Typed by me."
        assert not any('"question"' in r for r in adapter.requests)
    assert sent(srv)[0]["fields"]["why"] == want[choice]
    record = next(iter(run.runner._done.values()))
    assert record["by"] == ("draft_approved" if choice == "Use it" else "user")
    assert any("job_post" in r for r in adapter.requests) == (choice != "off")


def test_guessed_label_is_used_only_after_a_yes(page, srv, tmp_path):
    url = small(page, srv, "<form onsubmit='return false'><input id=q><button type=button id=go>Submit</button></form>",
                "go.onclick = () => send({q: val('q')});")
    adapter = StubAdapter(responses=[{"field_id": "p1_f01", "label": "Favourite colour", "confidence": 0.5}],
                          supports_images=True)
    prompt = replies([("My guess from a picture", True), ("Favourite colour", "Blue")])
    run = Run(page, url, tmp_path, prompt, adapter=adapter, config=Config(drafting=True))
    assert run().state == State.SUBMITTED, run.history
    assert sent(srv)[0]["fields"] == {"q": "Blue"} and asked(prompt, "My guess") == 1


# ---- private fields outside the private hand-over ----

def test_go_to_field_on_a_private_field_runs_the_private_hand_over(page, srv, tmp_path, caplog, capsys):
    url = small(page, srv, PRIVATE % "", "go.onclick = () => send({});")
    commands = Commands()
    prompt = replies([("Do you want to continue?", lambda: commands.go_to_field() or True),
                      ("go to the field?", "Go to field"), ("Use headphones", "Continue"),
                      ("Type your", handoff(lambda: page.keyboard.type(SSN)))])
    run = Run(page, url, tmp_path, prompt, commands=commands)
    assert run().state == State.SUBMITTED and run.runner.private_entered, run.history
    assert asked(prompt, "go to the field?") == 1 and asked(prompt, "You are at the field") == 0
    no_leak(run, tmp_path, caplog, capsys)


def test_browser_hand_over_on_a_private_page_reads_only_two_facts(page, srv, tmp_path, caplog, capsys):
    url = small(page, srv, PRIVATE % "", "s.onchange = () => alert('Got ' + s.value.split('').join(' '));"
                                         "go.onclick = () => send({});")
    prompt = replies([("go to the field?", "Go to field"), ("Use headphones", "Continue"),
                      ("Type your", handoff(lambda: page.keyboard.type(SSN))),
                      ("Submit to", each(False, True)), ("What next?", BROWSER),
                      ("Do what you need", handoff(lambda: page.fill("#s", SSN[::-1]),
                                                   lambda: page.fill("#s", SSN))),
                      ("Did you press Submit", False)])
    run = Run(page, url, tmp_path, prompt)
    assert run().state == State.SUBMITTED, run.history
    record = next(iter(run.runner._done.values()))
    assert (record["status"], record["value"]) == ("confirmed_by_user", None)
    assert not run.heard("Got ")
    no_leak(run, tmp_path, caplog, capsys)


# ---- the moment of pressing ----

def test_change_answer_after_the_yes_blocks_that_press_only(page, srv, tmp_path):
    commands = Commands()
    prompt = replies([("Submit to", each(lambda: threading.Timer(0.15, commands.change_answer).start() or True,
                                         True)), ("Which answer", "Change nothing"), NICK, NEXT])
    run = Run(page, two(page, srv), tmp_path, prompt, commands=commands)
    assert run().state == State.SUBMITTED and len(sent(srv)) == 1, run.history
    assert asked(prompt, "Submit to") == 2


HIDDEN = """<form onsubmit="return false"><p>Step <span id=s>1</span> of 2</p><div id=one>
<label for=first_name>First name</label><input id=first_name>
<label for=c>Colour</label><select id=c><option value=''>Pick</option><option value=r>Red</option></select>
<fieldset><legend>Size</legend><label><input type=radio name=z value=s>Small</label>
<label><input type=radio name=z value=l>Large</label></fieldset>
<label><input type=checkbox id=k>Send me news</label>
<button type=button id=next>Next</button></div>
<div id=two hidden><label for=n>Nickname</label><input id=n><button type=button id=go>Submit</button></div></form>"""
HIDDEN_JS = """next.onclick = () => { one.hidden = true; two.hidden = false; s.textContent = '2'; };
go.onclick = () => send({first_name: val('first_name')});"""
HIDDEN_TABLE = [NEXT, NICK, ("Colour", "Red"), ("Size", "Large"), ("Send me news", "yes")]


def test_unchanged_hidden_steps_do_not_block(page, srv, tmp_path):
    prompt = replies(HIDDEN_TABLE)
    run = Run(page, small(page, srv, HIDDEN, HIDDEN_JS), tmp_path, prompt)
    assert run().state == State.SUBMITTED and len(sent(srv)) == 1, run.history
    assert asked(prompt, "Submit to") == 1 and not run.heard("on an earlier page changed")


def test_a_changed_hidden_value_can_be_sent_after_the_browser_and_a_new_yes(page, srv, tmp_path):
    def change():
        page.evaluate("first_name.value = 'Robin'")
        return True

    prompt = replies([("Submit to", each(change, True)), ("What next?", BROWSER), ("Do what you need", DONE),
                      ("Did you press Submit", False), *HIDDEN_TABLE])
    run = Run(page, small(page, srv, HIDDEN, HIDDEN_JS), tmp_path, prompt)
    assert run().state == State.SUBMITTED, run.history
    assert run.heard("First name on an earlier page changed") and run.heard("It now says Robin.")
    assert asked(prompt, "Submit to") == 2 and sent(srv)[0]["fields"] == {"first_name": "Robin"}


def test_a_field_key_ignores_a_counter_but_not_a_replaced_field():
    from app.schemas import Field

    def key(label, kind="text"):
        return module._key(1, Field(field_id="f", page_id="p1", label=label, kind=kind, locator="#a"))

    assert key("Tool (0/50)") == key("Tool (12/50)")
    assert key("Tool") != key("City") and key("Tool") != key("Tool", "checkbox")


# ---- Stop ----

def test_stop_speaks_at_once_and_only_once(page, srv, tmp_path):
    commands = Commands()
    at_once = []

    def stop():
        commands.stop()
        at_once.append(run.history[-1])
        return True

    run = Run(page, two(page, srv), tmp_path, replies([("Do you want to continue?", stop)]), commands=commands)
    assert run().state == State.STOPPED
    assert at_once == ["Stopped."] and run.history.count("Stopped.") == 1


def test_stop_closes_a_browser_held_by_a_page_script(browser, srv, tmp_path):
    srv.reset()  # normally done by the page fixture
    own = browser.browser_type.launch()  # it gets killed, so not the shared one
    page = own.new_context().new_page()
    commands = Commands()
    commands.kill = module.kill_switch(own)
    assert commands.kill
    url = small(page, srv, "<form onsubmit='return false'><label for=first_name>First name</label>"
                           "<input id=first_name><button type=button>Submit</button></form>",
                "first_name.oninput = () => { while (true); };")
    stopped = []

    def yes():
        threading.Timer(1, lambda: (stopped.append(time.monotonic()), commands.stop())).start()
        return True

    run = Run(page, url, tmp_path, replies([("Do you want to continue?", yes)]), commands=commands)
    assert run().state == State.STOPPED and sent(srv) == []
    assert time.monotonic() - stopped[0] < 8 and run.heard("Stopped.")


def test_a_finished_sign_in_is_noted(page, srv, tmp_path):
    run = form_h(page, srv, tmp_path, "sign_in",
                 [("needs you to sign in", handoff(lambda: h_sign_in(page)))])
    assert run.runner.signed_in_on == "127.0.0.1" and not run.runner.private_entered
