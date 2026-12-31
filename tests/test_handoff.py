import logging
import re

import pytest
from playwright.sync_api import Frame, JSHandle, Locator, Page, sync_playwright

from app.announcer import Announcer, FakeOutput, sensitive_stop
from app.handoff import (ALT_TAB, BACK, CONTINUE, FAILED, GO, GUARD_NOTICE, LEAVE, RESTORE, STOP, FakeSwitch,
                         UNGUARDED, HandoffError, WindowSwitch, kind_of, private_entry)
from app.prompts import Answer, ScriptedPrompt
from app.reader import install, read_fields
from app.schemas import Field
from practice_forms.server import start_servers

SSN = "000-12-3456"  # never valid; never printed
PARTS = SSN.split("-")
LEAK = re.compile(rf"{SSN}|{SSN.replace('-', '')}|(?<![\w-])(?:{'|'.join(PARTS)})(?![\w-])")
DONE, STOPPED, SKIP = Answer(action="done"), Answer(action="stop"), Answer(action="skip")


@pytest.fixture(scope="module")
def srv():
    s = start_servers(18865, 18866)
    yield s
    s.stop()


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
    install(ctx)
    pg = ctx.new_page()
    yield pg
    ctx.close()


@pytest.fixture
def seen(monkeypatch, caplog):
    """Everything the app got back from the page. Reading a value or the page is an error."""
    caplog.set_level(logging.DEBUG)
    got = []

    def spy(cls, name):
        real = getattr(cls, name)

        def wrapper(self, *args, **kwargs):
            try:
                out = real(self, *args, **kwargs)
            except Exception as e:
                got.append(str(e))
                raise
            got.append(repr(out))
            return out

        monkeypatch.setattr(cls, name, wrapper)

    for cls, names in ((Frame, ("evaluate", "evaluate_handle")), (Page, ("evaluate",)),
                       (JSHandle, ("evaluate",)),
                       (Locator, ("evaluate", "evaluate_all", "count", "is_visible", "element_handle", "focus"))):
        for name in names:
            spy(cls, name)

    def forbidden(*a, **k):
        got.append("FORBIDDEN")
        raise AssertionError("the hand-over read the page")

    for cls, name in ((Locator, "input_value"), (Locator, "aria_snapshot"), (Locator, "screenshot"),
                      (Page, "screenshot"), (Page, "content"), (Frame, "content"), (Frame, "input_value")):
        monkeypatch.setattr(cls, name, forbidden)
    return got


class Voice:
    blocked, calls = False, 0

    def block(self):
        self.blocked, self.calls = True, self.calls + 1

    def unblock(self):
        self.blocked = False


class Run:
    """One hand-over. replies are used in order; a callable one plays the user and returns the reply."""

    def __init__(self, page, fields, *replies, switch=None, should_stop=lambda: False, voice=None):
        self.voice = voice or Voice()
        self.switch = switch or FakeSwitch()
        self.output = FakeOutput()
        self.ann = Announcer(self.output)
        self.said = []
        queue = list(replies)

        def script(question, error):
            assert self.voice.blocked and not question.voice_allowed
            reply = queue.pop(0)
            reply = reply() if callable(reply) else reply
            return reply if isinstance(reply, Answer) else Answer(value=reply)

        def say(text, urgent=False):
            assert self.voice.blocked
            self.said.append((text, urgent))
            self.ann.say(text, urgent=urgent)

        self.prompt = ScriptedPrompt(script)
        self.args = dict(domain="example.com", prompt=self.prompt, say=say, voice=self.voice,
                         switch=self.switch, should_stop=should_stop)
        self.page, self.fields, self.queue = page, fields, queue

    def __call__(self):
        try:
            out = private_entry(self.page, self.fields, **self.args)
        finally:
            self.ann.close()
            assert not self.voice.blocked and self.voice.calls == 1
        assert not self.queue, "not every reply was asked for"
        return out

    def texts(self):
        return [t for t, _ in self.said]

    def no_leak(self, seen, caplog, extra=""):
        everything = "\n".join([
            *seen, *self.texts(), *self.ann.history, *[t for _, t in self.output.calls],
            *[q.model_dump_json() for q in self.prompt.asked], *[r.getMessage() for r in caplog.records],
            extra])
        assert "FORBIDDEN" not in everything
        assert not LEAK.search(everything), "the private value reached the app"
        assert SSN not in caplog.text and SSN.replace("-", "") not in caplog.text, "value in the log"


def form_e(page, srv):
    """Step 2 of form E: (the whole number field, the three split boxes)."""
    page.goto(srv.url + "/e/")
    for label, value in (("First name", "Maya"), ("Last name", "Testerson"),
                         ("Email", "maya.testerson@example.com"), ("ZIP+4 postal code", "20001-1234")):
        page.get_by_label(label).fill(value)
    page.get_by_role("button", name="Next").click()
    fields, _ = read_fields(page, "p2")
    assert len(fields) == 4
    return fields[0], fields[1:]


def typing(page, text):
    def user():
        page.keyboard.press("ControlOrMeta+a")
        page.keyboard.type(text)
        return DONE
    return user


def split_typing(page):
    def user():
        for i, part in enumerate(PARTS, 1):
            page.locator(f"#alt{i}").focus()
            page.keyboard.type(part)
        return DONE
    return user


def typed(page, ids, value):
    """Test-side check, inside the page, that the simulated user's text arrived."""
    return page.evaluate("([ids, v]) => ids.map(i => document.getElementById(i).value).join('-') === v", [ids, value])


def snapshot(page):
    return page.evaluate("""() => [
      [...document.querySelectorAll('*')].map(e => [e.localName, ...[...e.attributes].map(a => a.name + '=' + a.value)].join(' ')),
      Object.getOwnPropertyNames(window).sort(),
      String(HTMLFormElement.prototype.submit)]""")


def field(reason, **kw):
    return Field(field_id="p1_f01", page_id="p1", sensitivity="user_enters", sensitivity_reason=reason, **kw)


def test_kind_of():
    names = {"ssn": "Social Security number", "ssn_pattern": "Social Security number",
             "password": "password", "password_input": "password", "bank": "bank details",
             "one_time_code": "one-time code", "government_id": "government ID number"}
    for reason, name in names.items():
        assert kind_of(field(f"rule:{reason}")) == name
    assert kind_of(field("")) == "private information"


@pytest.mark.parametrize("value", [SSN, SSN.replace("-", "")], ids=["dashed", "whole"])
def test_entry(page, srv, seen, caplog, value):
    ssn, _ = form_e(page, srv)
    before = snapshot(page)
    run = Run(page, ssn, GO, CONTINUE, typing(page, value))
    assert run() == "entered"
    assert typed(page, ["ssn"], value)
    assert snapshot(page) == before
    assert run.said[0] == (sensitive_stop("Social Security number", "example.com", True), True)
    assert run.texts()[1:] == [GUARD_NOTICE, RESTORE]
    first, warning, done = run.prompt.asked
    assert first.options == [GO, STOP] and not first.can_skip  # required
    assert "NVDA+2" in warning.text and "headphones" in warning.text
    assert done.kind == "handoff"
    assert run.switch.calls == ["browser", "app"]
    run.no_leak(seen, caplog)


def test_split_entry(page, srv, seen, caplog):
    _, boxes = form_e(page, srv)
    before = snapshot(page)
    run = Run(page, boxes, GO, CONTINUE, split_typing(page))
    assert run() == "entered"
    assert typed(page, ["alt1", "alt2", "alt3"], SSN)
    assert snapshot(page) == before
    assert len(run.prompt.asked) == 3 and run.prompt.asked[0].can_skip
    assert any("3 boxes" in t for t in run.texts())
    run.no_leak(seen, caplog)


def test_password_has_no_warning(page, srv, seen, caplog):
    page.goto(srv.url + "/f/")
    page.evaluate("() => { document.getElementById('app').hidden = true; document.getElementById('signin').hidden = false; }")
    fields, _ = read_fields(page, "p1")
    pw = next(f for f in fields if f.label == "Password")
    seen.clear()
    run = Run(page, pw, GO, typing(page, SSN))
    assert run() == "entered"
    assert RESTORE not in run.texts() and len(run.prompt.asked) == 2
    run.no_leak(seen, caplog)


def test_skip_only_when_optional(page, srv):
    ssn, boxes = form_e(page, srv)
    assert Run(page, boxes, SKIP)() == "skipped"
    run = Run(page, ssn, SKIP, STOP)  # a stray skip on a required field is asked again
    assert run() == "stopped"
    assert [q.can_skip for q in run.prompt.asked] == [False, False]


@pytest.mark.parametrize("replies", [
    (STOPPED,), (STOP,), (GO, STOPPED), (GO, STOP), (GO, CONTINUE, STOPPED),
    (GO, CONTINUE, DONE, STOPPED), (GO, CONTINUE, DONE, STOP),
], ids=["first", "first_option", "warning", "warning_option", "typing", "problem", "problem_option"])
def test_stop_at_every_question(page, srv, replies):
    ssn, _ = form_e(page, srv)
    before = snapshot(page)
    run = Run(page, ssn, *replies)
    assert run() == "stopped"
    assert snapshot(page) == before
    assert (RESTORE in run.texts()) == (len(replies) > 1)


def test_stop_command_while_typing(page, srv):
    ssn, _ = form_e(page, srv)
    before, stop = snapshot(page), []

    def user():
        stop.append(1)
        return DONE

    assert Run(page, ssn, GO, CONTINUE, user, should_stop=lambda: bool(stop))() == "stopped"
    assert snapshot(page) == before


@pytest.mark.parametrize("last, outcome", [(None, "entered"), (LEAVE, "not_confirmed")])
def test_invalid_entry_offers_to_go_back(page, srv, seen, caplog, last, outcome):
    ssn, _ = form_e(page, srv)
    # form E re-checks only on Next; this stands in for a site that drops its error on typing
    page.evaluate("""() => document.getElementById('ssn').addEventListener('input', e => {
      e.target.removeAttribute('aria-invalid'); document.getElementById('ssn_error')?.remove(); })""")

    def bad():  # the page's own error then repeats the value
        page.keyboard.type("".join(PARTS[:2]))
        page.locator("#next").click()
        return DONE

    replies = (BACK, typing(page, SSN)) if last is None else (last,)
    run = Run(page, ssn, GO, CONTINUE, bad, *replies)
    assert run() == outcome
    assert any("has a problem" in t for t in run.texts())
    assert not any("valid" in t for t in run.texts())  # the page's error text is never read
    run.no_leak(seen, caplog)


def test_empty_split_box_is_named(page, srv):
    _, boxes = form_e(page, srv)

    def two_of_three():
        page.keyboard.type(PARTS[0])
        page.locator("#alt2").fill(PARTS[1])
        return DONE

    run = Run(page, boxes, GO, CONTINUE, two_of_three, LEAVE)
    assert run() == "not_confirmed"
    text = run.prompt.asked[-1].text
    assert "box 3 of 3, Part 3, 4 digits" in text and "box 1" not in text
    assert not run.prompt.asked[-1].can_skip  # something is already typed


def test_enter_is_blocked_only_during_the_hand_over(page, srv):
    ssn, _ = form_e(page, srv)
    page.evaluate("""() => ['keydown', 'keyup'].forEach(k => document.getElementById('ssn')
      .addEventListener(k, e => { if (e.key === 'Enter') document.getElementById('next').click(); }))""")

    def user():
        page.keyboard.type(SSN)
        page.keyboard.press("Enter")
        assert page.locator("#progress").inner_text() == "Step 2 of 5"
        return DONE

    assert Run(page, ssn, GO, CONTINUE, user)() == "entered"
    page.locator("#ssn").press("Enter")
    assert page.locator("#progress").inner_text() == "Step 3 of 5"


@pytest.mark.parametrize("where", ["page", "frame", "shadow"])
def test_form_submission_is_blocked(page, srv, where):
    form = ('<form id=f onsubmit="window.sent = 1"><label for=s>Social Security number</label><input id=s name=s>'
            '<button id=b>Go</button></form>')
    # served and navigated to: set_content would reopen the document and drop the early listeners
    attr = lambda h: h.replace("&", "&amp;").replace('"', "&quot;")
    body = {"page": form, "frame": f'<iframe srcdoc="{attr(form)}"></iframe>', "shadow": "<div id=host></div>"}[where]
    page.context.route("**/made-up*", lambda r: r.fulfill(content_type="text/html", body=body))
    page.goto(srv.url + "/made-up")
    if where == "frame":
        page.frame_locator("iframe").locator("#s").wait_for()
    elif where == "shadow":
        page.evaluate("""h => { const r = document.getElementById('host').attachShadow({mode: 'open'});
          r.innerHTML = h; r.querySelector('form').onsubmit = () => { window.sent = 1; }; }""", form)
    frame = page.frames[1] if where == "frame" else page.main_frame
    (ssn,), _ = read_fields(page, "p1")

    def user():
        page.keyboard.type(SSN)
        page.keyboard.press("Enter")
        frame.locator("#b").click()
        frame.locator("#f").evaluate("f => { f.requestSubmit(); f.submit(); }")
        return DONE

    assert Run(page, ssn, GO, CONTINUE, user)() == "entered"
    assert frame.evaluate("window.sent === undefined && !location.search")
    with frame.expect_navigation():  # and works again afterwards
        frame.locator("#f").evaluate("f => f.submit()")


@pytest.mark.parametrize("answer", [DONE, STOPPED], ids=["done", "stop"])
def test_navigation_is_submitted_by_user(page, srv, answer):
    ssn, _ = form_e(page, srv)

    def user():
        page.goto(srv.url + "/f/")
        return answer

    assert Run(page, ssn, GO, CONTINUE, user)() == "submitted_by_user"


def test_script_sent_submission_is_noticed(page, srv):
    ssn, _ = form_e(page, srv)

    def user():
        with page.expect_response("**/e/submit"):
            page.evaluate("() => { fetch('/e/submit', {method: 'POST', body: '{}'}); document.getElementById('f').hidden = true; }")
        return DONE

    assert Run(page, ssn, GO, CONTINUE, user)() == "submitted_by_user"


def test_autosave_is_not_a_submission(page, srv):
    ssn, _ = form_e(page, srv)

    def user():
        page.keyboard.type(SSN)
        with page.expect_response("**/e/upload"):
            page.evaluate("() => { fetch('/e/upload', {method: 'POST', body: '{}'}); }")
        return DONE

    assert Run(page, ssn, GO, CONTINUE, user)() == "entered"


def test_switch_failure_is_said(page, srv):
    ssn, _ = form_e(page, srv)
    run = Run(page, ssn, GO, CONTINUE, typing(page, SSN), switch=FakeSwitch(ok=False))
    assert run() == "entered"
    assert ALT_TAB in run.texts()


def test_field_gone(page, srv):
    ssn, _ = form_e(page, srv)
    page.evaluate("() => document.getElementById('ssn').remove()")
    assert Run(page, ssn, GO)() == "not_confirmed"


def test_crash_has_fixed_text_and_cleans_up(page, srv, seen, caplog):
    ssn, _ = form_e(page, srv)
    before = snapshot(page)

    def crash():
        page.keyboard.type(SSN)
        raise RuntimeError(SSN)

    run = Run(page, ssn, GO, CONTINUE, crash)
    with pytest.raises(HandoffError) as err:
        run()
    assert str(err.value) == FAILED and err.value.__context__ is None and err.value.__cause__ is None
    assert snapshot(page) == before and RESTORE in run.texts()
    run.no_leak(seen, caplog, repr(err.value))


class Fn:
    def __init__(self, call):
        self.call = call

    def __call__(self, *a):
        return self.call(*a)


class User32:
    def __init__(self, titles, obey=True):
        self.front = 1

        def enum(callback, _):
            for hwnd in titles:
                callback(hwnd, 0)
            return True

        def text(hwnd, buf, _):
            buf.value = titles[hwnd]
            return len(titles[hwnd])

        def bring(hwnd):
            if obey:
                self.front = hwnd
            return obey

        self.EnumWindows, self.GetWindowTextW = Fn(enum), Fn(text)
        self.SetForegroundWindow, self.GetForegroundWindow = Fn(bring), Fn(lambda: self.front)
        self.IsWindowVisible = Fn(lambda hwnd: True)


def test_window_switch(page):
    page.set_content("<title>Apply: Clerk</title>")
    titles = {1: "Job application helper", 2: "Apply: Clerk - Chromium", 3: "Apply: Clerk II - Chromium"}
    api = User32(titles)
    switch = WindowSwitch(page, 1, user32=api)
    assert switch.to_browser() and api.front == 2
    assert switch.to_app() and api.front == 1
    assert api.SetForegroundWindow.argtypes and api.GetForegroundWindow.restype
    assert not WindowSwitch(page, 1, user32=User32(titles, obey=False)).to_browser()
    assert not WindowSwitch(page, 1, user32=User32({2: titles[2], 4: titles[2]})).to_browser()  # ambiguous
    assert not WindowSwitch(page, 1, user32=User32({})).to_browser()


def test_a_page_open_before_install_is_not_handed_over(browser, srv):
    ctx = browser.new_context()
    pg = ctx.new_page()
    pg.goto(srv.url + "/e/")  # already open, so the init script never ran in it
    install(ctx)
    try:
        pg.set_content("<label for=s>Social Security number</label><input id=s>")
        (ssn,), _ = read_fields(pg, "p1")
        run = Run(pg, ssn, GO, CONTINUE)
        assert run() == "not_confirmed"
        assert UNGUARDED in run.texts() and not pg.evaluate("document.activeElement.id")
        assert pg.evaluate("String(HTMLFormElement.prototype.submit)") == "function submit() { [native code] }"
    finally:
        ctx.close()


def test_guard_is_idle_between_hand_overs(page, srv):
    """Enter and submit work for the site, including handlers registered before ours could be late."""
    page.context.route("**/made-up*", lambda r: r.fulfill(content_type="text/html", body=(
        "<script>window.log = []; addEventListener('keydown', e => log.push(e.key), true)</script>"
        "<form onsubmit='log.push(\"sent\"); return false'><label>Social Security number<input id=s></label></form>")))
    page.goto(srv.url + "/made-up")
    (ssn,), _ = read_fields(page, "p1")

    def user():
        page.keyboard.press("Enter")
        assert page.evaluate("window.log") == []
        return DONE

    Run(page, ssn, GO, CONTINUE, user, LEAVE)()
    page.locator("#s").press("Enter")
    assert page.evaluate("window.log") == ["Enter", "sent"]
