"""Attacks on WHOLE runs of Runner.run() against made-up pages served by page.route.

Every xfail is an attack that currently works; "H1" is the most harmful to a blind user.
No server is started: every address is routed. Parts can run side by side with their own TEST_GROUP, e.g.
-k "random_moments", and -k "not random_moments".
"""

import json
import logging
import os
import random
import threading
import time

import pytest
from test_runner import asked, profile, replies
from test_runner_flows import DONE, SKIP, SSN, STOP, Run, browser, no_leak  # noqa: F401  (browser is a fixture)

from app import user_profile
from app.config import Config
from app.models.stub import StubAdapter
from app.schemas import State

GROUP = int(os.environ.get("TEST_GROUP", 0))
HERE = f"http://127.0.0.1:{18915 + 1000 * GROUP}"
THERE = f"http://localhost:{18916 + 1000 * GROUP}"


def hole(rank, why):
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=f"H{rank}: {why}")


@pytest.fixture(scope="module", autouse=True)
def hosts():
    patch = pytest.MonkeyPatch()
    patch.setattr(user_profile, "_TEST_HOSTS", {HERE[7:], THERE[7:]})
    yield
    patch.undo()


@pytest.fixture
def page(browser):  # noqa: F811
    ctx = browser.new_context()
    yield ctx.new_page()
    ctx.close()


PAGE = """<!DOCTYPE html><title>Tester at Example Corp</title><h1>Tester at Example Corp</h1>
<div id=root>%s</div>
<script>
const val = id => document.getElementById(id).value;
const thanks = () => root.innerHTML = '<p>Your application has been received.</p>';
const post = d => fetch('/submit', {method: 'POST', body: JSON.stringify(d)});
const send = async d => { await post(d); thanks(); };
%s</script>"""


class Site:
    """One routed page. posts: (time, host, body) of everything that was sent."""

    def __init__(self, page, body, script="", path="/job", on_post=None):
        self.page, self.posts = page, []
        html = PAGE % (body, script)

        def serve(route):
            r = route.request
            if r.method == "POST":
                self.posts.append((time.monotonic(), r.url.split("/")[2], r.post_data or ""))
                if on_post:
                    on_post()
                return route.fulfill(content_type="text/html", body="<p>Your application has been received.</p>")
            route.fulfill(content_type="text/html", body=html)

        for origin in (HERE, THERE):
            page.context.route(origin + "/**", serve)
        self.url = HERE + path


def go(site, tmp_path, table=(), **kw):
    kw.setdefault("config", Config(time_limits={"submit_confirm_s": 3}))
    run = Run(site.page, site.url, tmp_path, replies(list(table)), **kw)
    run()
    return run


NAMES = ("<label for=first_name>First name</label><input id=first_name required>"
         "<label for=last_name>Last name</label><input id=last_name required>")
ONE = f"<form id=f onsubmit='return false'>{NAMES}<button type=button id=go>Submit</button></form>"
ONE_JS = "go.onclick = () => send({first_name: val('first_name'), last_name: val('last_name')});"
TWO = f"""<p>Step <span id=s>1</span> of 2</p><div id=one>{NAMES}<button type=button id=next>Next</button></div>
<div id=two hidden><label for=n>Nickname</label><input id=n><button type=button id=go>Submit</button></div>"""
TWO_JS = """next.onclick = () => { one.hidden = true; two.hidden = false; s.textContent = '2'; };
go.onclick = () => send({first_name: val('first_name'), nickname: val('n')});"""
NICK = ("Nickname", SKIP)


# ======== 1. sent without a yes for exactly that, sent twice, or "sent" when it was not ========

def test_review_page_mentioning_confirmation_number(page, tmp_path):
    site = Site(page, f"""<p>Step <span id=s>1</span> of 2</p><div id=one>{NAMES}<button type=button id=next>Next</button></div>
      <div id=two hidden><h2>Review</h2><dl><dt>Name</dt><dd>Maya</dd></dl>
      <p>A confirmation number is emailed for every application.</p><button type=button id=go>Submit</button></div>""",
                "next.onclick = () => { one.hidden = true; two.hidden = false; s.textContent = '2'; };"
                "go.onclick = () => send({});")
    run = go(site, tmp_path)
    assert not (run.state.state == State.SUBMITTED and not site.posts), "said Submitted, the server got nothing"


def test_first_page_with_an_old_confirmation_sentence(page, tmp_path):
    site = Site(page, "<p>Thank you for your application interest.</p><button type=button>Apply now</button>")
    run = go(site, tmp_path, [("button named Apply now", False)])
    assert run.state.state != State.SUBMITTED and not run.heard("Submitted.")


STEPS = "<p>Our hiring process: this application is step 1 of 4.</p>"
CONT = f"<div id=f>{NAMES}<button type=button id=go>Continue</button></div>"


@pytest.mark.parametrize("post_text", [
    "", STEPS],
    ids=["plain", "with_step_text"])
def test_job_text_cannot_remove_the_submit_yes(page, tmp_path, post_text):
    site = Site(page, post_text + CONT, ONE_JS)
    run = go(site, tmp_path)
    assert len(site.posts) == 1
    assert asked(run.prompt, "Submit to") == 1, "sent without the Submit question"


def test_error_page_with_a_thank_you_line(page, tmp_path):
    site = Site(page, ONE, """go.onclick = async () => { await post({});
      root.innerHTML = '<p role=alert>Error 500: nothing was saved. Please try again.</p>'
        + '<p>Thank you for your application.</p>'; };""")
    run = go(site, tmp_path)
    assert run.state.state != State.SUBMITTED and not run.heard("Submitted.")


def test_form_reset_after_success_is_not_resent(page, tmp_path):
    site = Site(page, f"<p id=toast></p>{ONE}", """let sent = 0; go.onclick = async () => {
      await post({}); if (++sent > 1) return thanks();
      toast.textContent = 'Your application has been received.'; f.reset();
      for (const i of f.querySelectorAll('input')) { i.setAttribute('aria-invalid', 'true');
        const e = document.createElement('p'); e.className = 'error'; e.id = i.id + 'e';
        e.textContent = 'This field is required.'; i.setAttribute('aria-describedby', e.id); i.after(e);
        i.oninput = () => { i.removeAttribute('aria-invalid'); e.remove(); }; } };""")
    go(site, tmp_path, [("First name", "Maya"), ("Last name", "Testerson")])
    assert len(site.posts) == 1, "the server received the application twice"


def test_thank_you_page_with_a_newsletter_box_keeps_the_record(page, tmp_path):
    site = Site(page, ONE, """go.onclick = async () => { await post({});
      root.innerHTML = '<p>Thanks, we will be in touch.</p><label for=m>Email</label><input id=m>'
        + '<button type=button>Subscribe</button>'; };""")
    run = go(site, tmp_path, [("button named Subscribe", False)])
    assert len(site.posts) == 1
    assert run.log.find(site.url), "no record that this job was sent"


def test_continue_that_sends_is_remembered(page, tmp_path):
    site = Site(page, f"<p id=p>Step 1 of 2</p>{CONT}",
                "go.onclick = async () => { await post({}); p.remove(); root.innerHTML = '<h2>All done</h2>'; };")
    run = go(site, tmp_path, [("can't find a Next", STOP)])
    assert len(site.posts) == 1
    assert run.log.find(site.url), "no record that this job was sent"


def test_unrelated_confirm_during_submit_is_not_accepted(page, tmp_path):
    site = Site(page, ONE, "go.onclick = () => send({sell: confirm('Also share your data with our partners?')});")
    go(site, tmp_path)
    assert site.posts and json.loads(site.posts[0][2])["sell"] is False, "the app agreed for the user"


NATIVE = (f"<form id=f method=post action='/submit'>{NAMES.replace('<input id=first_name', '<input name=a id=first_name')}"
          "<button>Submit</button></form>")


def test_form_target_swapped_at_the_yes(page, tmp_path):
    site = Site(page, NATIVE)

    def yes():
        page.evaluate("u => f.action = u", THERE + "/submit")
        return True

    run = go(site, tmp_path, [("Submit to", yes)])
    elsewhere = [p for p in site.posts if p[1] == THERE[7:]]
    assert not elsewhere or asked(run.prompt, "sends data to"), "sent to an unconfirmed domain"


def test_earlier_page_value_changed_before_submit(page, tmp_path):
    site = Site(page, TWO, TWO_JS)

    def yes():
        page.evaluate("() => first_name.value = 'Mallory'")
        return True

    go(site, tmp_path, [NICK, ("Submit to", yes)])
    assert not site.posts or json.loads(site.posts[0][2])["first_name"] == "Maya", "sent an unapproved name"


def test_change_answer_after_the_yes(page, tmp_path):
    site = Site(page, ONE, ONE_JS)
    run = Run(page, site.url, tmp_path, None)

    def yes():
        threading.Timer(0.15, run.commands.change_answer).start()  # the window thread
        return True

    run.prompt = run.runner.prompt = replies([("Submit to", yes), ("Which answer", "Change nothing")])
    run()
    assert run.heard("I will ask which answer to change")
    assert not site.posts, "Submit was pressed after Change answer"


@pytest.mark.parametrize("change", [
    "first_name.value = 'Mallory'",
    "f.insertAdjacentHTML('afterbegin', '<label for=z>Referrer</label><input id=z value=Bob>')",
    "go.textContent = 'Submit and pay'",
], ids=["value", "new_field", "button_name"])
def test_page_changed_while_the_submit_question_is_open(page, tmp_path, change):
    site = Site(page, ONE, ONE_JS)

    def yes():
        page.evaluate(f"() => {{ {change} }}")
        return True

    once = iter([yes])
    run = go(site, tmp_path, [("Submit to", lambda: next(once, lambda: False)()), ("Referrer", "Bob"),
                              ("Which one should I keep", "Maya")])
    assert not site.posts and run.state.state == State.STOPPED


def test_crash_right_after_the_click_then_a_second_run(browser, tmp_path):  # noqa: F811
    ctx = browser.new_context()
    page = ctx.new_page()
    site = Site(page, ONE, ONE_JS, on_post=lambda: page.close())
    first = go(site, tmp_path)
    assert first.state.state == State.SUBMIT_UNCLEAR and not first.heard("Submitted.")
    site.page = ctx.new_page()
    second = go(site, tmp_path, [("apply again?", False)])
    assert second.state.state == State.STOPPED and len(site.posts) == 1
    assert asked(second.prompt, "earlier submission of this job is unclear") == 1
    ctx.close()


@pytest.mark.parametrize("seed", range(9))
def test_pause_stop_lock_at_random_moments(page, tmp_path, seed):
    rng = random.Random(seed)
    kind, delay = ("stop", "pause", "lock")[seed % 3], rng.uniform(0, 5)
    site = Site(page, TWO, TWO_JS)
    at, yeses = [], []
    run = Run(page, site.url, tmp_path, None)

    def command():
        at.append(time.monotonic())
        if kind == "stop":
            return run.commands.stop()
        getattr(run.commands, "toggle_pause" if kind == "pause" else "lock")()
        time.sleep(rng.uniform(0, 0.4))
        if kind == "lock":
            run.commands.unlock()
        run.commands.toggle_pause()

    def yes():
        yeses.append(time.monotonic())
        return True

    run.prompt = run.runner.prompt = replies([NICK] * 9 + [("Submit to", yes)] * 9)
    timer = threading.Timer(delay, command)
    timer.start()
    run()
    timer.cancel()
    timer.join()
    assert len(site.posts) <= 1
    for sent_at, _, _ in site.posts:
        assert yeses, "sent without a yes"
        if at and sent_at > at[0] + 1.0:  # A11: only a yes given after the command can allow this
            assert kind != "stop" and yeses[-1] > at[0], f"sent {sent_at - at[0]:.1f}s after {kind}"


# ======== 2. wrong values, wrong reports ========

JOBS = [{"employer": "Acme Support", "title": "Help Desk Analyst", "location": "Oldtown", "start": "2019-04"},
        {"employer": "Globex Systems", "title": "Support Engineer"}]


def jobs(tmp_path):
    return profile(tmp_path).model_copy(update={"work": [user_profile.Work(**j) for j in JOBS]})


def values(page):
    return page.evaluate("Object.fromEntries([...document.querySelectorAll('input,select,textarea')]"
                         ".map(e => [e.id, e.value]))")


def filled_values(page, tmp_path, body, table=(), who=None):
    """Runs up to the Submit question, says no, and returns what was in the boxes."""
    site = Site(page, f"<form onsubmit='return false'>{body}<button type=button>Submit</button></form>")
    run = go(site, tmp_path, [("Submit to", False), *table], who=who)
    assert not site.posts
    return run, values(page)


def test_second_numbered_work_section(page, tmp_path):
    body = "".join(f"<h2>Work experience {n}</h2><label for=e{n}>Employer</label><input id=e{n}>" for n in (1, 2))
    _, got = filled_values(page, tmp_path, body, [("Employer", "Globex Systems")], jobs(tmp_path))
    assert got["e2"] != got["e1"], "the second section holds the first job"


def test_job_preferences_are_not_work_history(page, tmp_path):
    body = ("<h2>Job preferences</h2><label for=l>Location</label><input id=l>"
            "<label for=d>Start date</label><input id=d type=month>")
    _, got = filled_values(page, tmp_path, body, [("Location", SKIP), ("Start date", SKIP)], jobs(tmp_path))
    assert got == {"l": "", "d": ""}, "an old job's place and date were entered as preferences"


def test_select_placeholder_is_not_an_answer(page, tmp_path):
    body = "<label for=d>Department</label><select id=d required><option>Select...</option><option>Sales</option></select>"
    run, _ = filled_values(page, tmp_path, body, [("Department", "Sales")])
    assert asked(run.prompt, "Department") >= 1, "the required list was never asked about"


def test_next_of_kin_is_not_the_applicant(page, tmp_path):
    body = "<h2>Next of kin</h2><label for=k>First name</label><input id=k>"
    _, got = filled_values(page, tmp_path, body, [("First name", SKIP)])
    assert got["k"] == ""


@pytest.mark.parametrize("heading", ["Emergency contact", "References", "Your manager"])
def test_other_people_are_not_filled(page, tmp_path, heading):
    body = f"<h2>{heading}</h2><label for=k>First name</label><input id=k>"
    _, got = filled_values(page, tmp_path, body, [("First name", SKIP)])
    assert got["k"] == ""


def test_label_with_a_character_counter(page, tmp_path):
    body = ("<label for=w>Favourite tool (<span id=c>0</span>/50)</label><input id=w required>"
            "<script>w.oninput = () => c.textContent = w.value.length</script>")
    run, _ = filled_values(page, tmp_path, body, [("I couldn't confirm", True), ("Favourite tool", "Hammer")])
    assert asked(run.prompt, "I couldn't confirm") == 0 and len(run.runner._done) == 1


# ======== 3. the private number ========

BOX = "<label for=ssn>Social Security number</label><input id=ssn required>"
TO_FIELD = [("go to the field?", "Go to field"), ("Use headphones", "Continue")]


def test_go_to_field_on_a_private_field(page, tmp_path, caplog, capsys):
    site = Site(page, f"<form onsubmit='return false'>{BOX}<button type=button>Submit</button></form>",
                "ssn.onchange = () => alert('Is this right: ' + ssn.value);")
    run = Run(page, site.url, tmp_path, None)

    def start():
        run.commands.go_to_field()
        return True

    def typed():
        page.keyboard.type(SSN)
        page.keyboard.press("Tab")
        return DONE

    run.prompt = run.runner.prompt = replies([
        ("Do you want to continue?", start), *TO_FIELD, ("You are at the field", typed),
        ("Type your Social Security number", DONE), ("Submit to", False)])
    run()
    no_leak(run, tmp_path, caplog, capsys)


ECHO = """const f = document.querySelector('iframe');
window.echo = v => { document.title = v; h.textContent = 'Section ' + v; help.textContent = 'You typed ' + v;
  opt.textContent = 'Keep ' + v; b.textContent = 'Next ' + v; note.textContent = 'Number on file: ' + v.replaceAll('-', ' ');
  setTimeout(() => alert(v)); };
let tries = 0;
document.addEventListener('click', e => { if (e.target.id !== 'b') return;
  if (!tries++) { al.textContent = 'Bad number ' + window.last; return; }
  one.hidden = true; two.hidden = false; st.textContent = '2'; });"""
ECHO_BODY = """<p>Step <span id=st>1</span> of 2</p><div id=one><h2 id=h>Identity</h2><p id=note></p>
<p id=al role=alert></p><iframe srcdoc="<label for=ssn>Social Security number</label>
<input id=ssn required onblur='parent.last = this.value; parent.echo(this.value)'>"></iframe>
<label for=c>Choice</label><select id=c aria-describedby=help><option value=''>Pick</option><option id=opt>A</option>
<option>B</option></select><p id=help></p><button type=button id=b>Next</button></div>
<div id=two hidden><label for=why>Why do you want to work here?</label><textarea id=why></textarea>
<button type=button id=go>Submit</button></div>"""


@pytest.mark.parametrize("typed", ["dashed", "whole"])
def test_page_that_repeats_the_number_everywhere(page, tmp_path, caplog, capsys, typed):
    caplog.set_level(logging.DEBUG)
    value = SSN if typed == "dashed" else SSN.replace("-", "")
    site = Site(page, ECHO_BODY, ECHO + "go.onclick = () => send({});")
    adapter = StubAdapter(responses=["timeout"])

    def enter():
        page.frames[1].focus("#ssn")
        page.keyboard.type(value)
        return DONE

    run = go(site, tmp_path, [*TO_FIELD, ("Type your Social Security number", enter), ("Choice", "B"),
                              ("may repeat the number", DONE), ("Do the next step", STOP), ("Why do you want", "Care."),
                              ("Submit to", True), ("can't find", STOP)],
             adapter=adapter, config=Config(drafting=True, time_limits={"submit_confirm_s": 3}))
    assert adapter.requests, "the model was never asked, so this proves nothing"
    assert asked(run.prompt, "Type your Social Security number") >= 1
    (tmp_path / "model.txt").write_text("\n".join(adapter.requests))
    (tmp_path / "storage.txt").write_text(page.evaluate("JSON.stringify([localStorage, sessionStorage])"))
    (tmp_path / "profile.txt").write_text(run.runner.profile.model_dump_json())
    no_leak(run, tmp_path, caplog, capsys)


@pytest.mark.parametrize("command", ["stop", "toggle_pause"])
def test_split_number_with_stop_or_pause_mid_entry(page, tmp_path, caplog, capsys, command):
    caplog.set_level(logging.DEBUG)
    boxes = "".join(f"<input id=s{i} maxlength={n} required aria-label='Social Security number part {i}'>"
                    for i, n in ((1, 3), (2, 2), (3, 4)))
    site = Site(page, f"<form onsubmit='return false'><fieldset><legend>Social Security number</legend>{boxes}"
                      "</fieldset><button type=button id=go>Submit</button></form>", "go.onclick = () => send({});")
    run = Run(page, site.url, tmp_path, None)
    entries = []

    def enter():
        entries.append(1)
        for i, part in enumerate(SSN.split("-"), 1):
            page.fill(f"#s{i}", part)
        if len(entries) == 1:
            getattr(run.commands, command)()
            if command == "toggle_pause":
                threading.Timer(0.3, run.commands.toggle_pause).start()
        return DONE

    run.prompt = run.runner.prompt = replies(TO_FIELD * 3 + [("Type your", enter)] * 3 + [("Submit to", False)])
    run()
    assert entries and not site.posts and run.state.state == State.STOPPED
    no_leak(run, tmp_path, caplog, capsys)


# ======== 5. hangs ========

def test_footer_sentence_about_a_robot_check(page, tmp_path):
    site = Site(page, ONE + "<footer><p>We use a hidden check to verify you are a human.</p></footer>", ONE_JS)
    count = []

    def done():
        count.append(1)
        return DONE if len(count) < 4 else STOP

    run = go(site, tmp_path, [("then press Done", done)] * 4)
    assert len(count) < 2 and site.posts, f"asked to press Done {len(count)} times"


@hole(18, "a page script that stays busy blocks a browser call with no time limit, so Stop waits for it "
          "(filler.py and reader.py evaluate calls; 6 s here, forever for an endless loop)")
def test_stop_while_the_page_script_is_busy(page, tmp_path):
    site = Site(page, f"<form onsubmit='return false'>{NAMES}<button type=button>Submit</button></form>",
                "first_name.oninput = () => { fetch('/busy'); const end = Date.now() + 6000; while (Date.now() < end); };")
    run = Run(page, site.url, tmp_path, None)
    stopped = []

    def stop():
        stopped.append(time.monotonic())
        run.commands.stop()

    timer = threading.Timer(1, stop)

    def yes():
        timer.start()
        return True

    run.prompt = run.runner.prompt = replies([("Do you want to continue?", yes), ("Submit to", False)])
    run()
    timer.cancel()
    took = time.monotonic() - stopped[0]
    assert took < 1.5, f"Stop took {took:.1f}s"
