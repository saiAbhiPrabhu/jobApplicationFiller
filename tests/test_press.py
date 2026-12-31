import json
import time
import urllib.request
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from app.filler import _SENDS, PressError, press, press_plain
from app.policy import PolicyError, PolicyGate
from app.reader import cookie_choice, install, read_page
from app.verifier import verify_advance, verify_submission
from practice_forms.server import start_servers

ANSWERS = {"f": "Maya"}
B = json.loads((Path(__file__).resolve().parent.parent / "practice_forms/b/expected.json").read_text())


@pytest.fixture(scope="module")
def srv():
    s = start_servers(18845, 18846)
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


def submissions(srv):
    return json.loads(urllib.request.urlopen(srv.url + "/submissions").read())


def control(info, text):
    [c] = [c for c in info.controls if c.visible_text == text]
    return c


def approve(gate, info, c, action=None, answers=ANSWERS):
    action = action or ("advance" if c.role == "next" else "submit")
    if action == "advance":
        return gate.issue_advance(c.control_id, info.fingerprint, user_said_yes=True)
    return gate.issue_submit(c.control_id, info.fingerprint, answers, user_said_yes=True)


def go(page, info, text, gate=None, **kw):
    gate = gate or PolicyGate("run")
    c = control(info, text)
    press(page, c, gate=gate, token=approve(gate, info, c), fingerprint=info.fingerprint,
          answers=ANSWERS, **kw)


def fill_step(page):
    """Fill every visible control with made-up data."""
    for name, value in B["answers"].items():
        loc = page.locator(f"[name={name}]")
        if loc.count() and loc.is_visible():
            loc.select_option(label=value) if name == "work_auth" else loc.fill(value)


def open_b(page, srv, step=0, query=""):
    page.goto(srv.url + "/b/" + query)
    if step:
        page.evaluate(f"show({step})")
    return read_page(page, "p1")


def open_f(page, srv, fault):
    page.goto(srv.url + "/f/?fault=" + fault)
    return page


def test_b_advances_and_submits(page, srv):
    page.goto(srv.url + "/b/")
    info = read_page(page, "p1")
    for n in range(4):
        fill_step(page)
        go(page, info, "Next")
        result, info = verify_advance(page, info, f"p{n + 2}")
        assert (result.status, result.evidence, result.field_id) == ("verified", ["new_step"], f"p{n + 1}")
    pressed = []
    go(page, info, "Submit", before_click=lambda: pressed.append(len(submissions(srv))))
    result, _, text, number = verify_submission(page, info, "p6")
    assert result.status == "verified"
    assert result.evidence == ["confirmation_text", "confirmation_number"]
    assert number == "100001" and "Confirmation number" in text
    assert pressed == [0] and submissions(srv) == [B["submission"]]


def test_blank_required_fields_fail(page, srv):
    info = open_b(page, srv)
    go(page, info, "Next")
    result, after = verify_advance(page, info, "p2")
    assert (result.status, result.evidence) == ("failed", ["errors_shown"])
    # pressing again shows the same errors: still failed, not merely unconfirmed
    go(page, after, "Next")
    assert verify_advance(page, after, "p3")[0].status == "failed"


def test_f_next_stuck(page, srv):
    open_f(page, srv, "next_stuck").evaluate("show(1)")
    page.fill("#phone", "(301) 555-0142")
    page.fill("#employer", "Sample Widgets Inc")
    info = read_page(page, "p1")
    go(page, info, "Next")
    start = time.monotonic()
    result, _ = verify_advance(page, info, "p2")
    assert (result.status, result.evidence) == ("could_not_confirm", [])
    assert time.monotonic() - start < 10  # gave up early, not at 30 s


def test_f_server_error_text(page, srv):
    open_f(page, srv, "server_error_text").evaluate("show(1)")
    page.fill("#phone", "555-0142")
    page.fill("#employer", "Sample Widgets Inc")
    info = read_page(page, "p1")
    go(page, info, "Next")
    result, _ = verify_advance(page, info, "p2")
    assert (result.status, result.evidence) == ("failed", ["errors_shown"])


def test_f_no_confirmation_is_never_verified(page, srv):
    open_f(page, srv, "no_confirmation").evaluate("show(3)")
    page.fill("#why", "I enjoy making products easier to use.")
    info = read_page(page, "p1")
    go(page, info, "Submit")
    result, _, text, number = verify_submission(page, info, "p2", timeout=2)
    assert (result.status, result.evidence, text, number) == ("could_not_confirm", [], "", "")
    assert len(submissions(srv)) == 1  # it did arrive, and still is not claimed


def test_submission_error_fails_and_new_step_is_reported(page, srv):
    info = open_b(page, srv, step=4, query="?fault=session_expired")
    go(page, info, "Submit")
    result = verify_submission(page, info, "p2")[0]
    assert (result.status, result.evidence) == ("failed", ["errors_shown"])
    info = open_b(page, srv)
    fill_step(page)
    go(page, info, "Next")
    result = verify_submission(page, info, "p2")[0]
    assert (result.status, result.evidence) == ("could_not_confirm", ["new_step"])


def test_stopped_verification_and_closed_page(page, srv):
    info = open_b(page, srv)
    assert verify_advance(page, info, "p2", should_stop=lambda: True)[0].status == "could_not_confirm"
    page.close()
    assert verify_advance(page, info, "p2", timeout=2)[0].status == "could_not_confirm"
    assert verify_submission(page, info, "p2", timeout=2)[0].status == "could_not_confirm"


def h_step2(page, srv):
    page.goto(srv.url + "/h/")
    page.get_by_role("button", name="Reject all").click()
    page.evaluate("show(1)")
    info = read_page(page, "p1")
    return info, control(info, "Next")


def d_form(page, srv):
    page.goto(srv.url + "/d/")
    info = read_page(page, "p1")
    return info, control(info, "Send")


@pytest.mark.parametrize("opened", [h_step2, d_form])
def test_disguised_submit_needs_submit_token(page, srv, opened):
    info, c = opened(page, srv)
    assert c.role in ("submit", "uncertain")
    before = page.content()
    gate = PolicyGate("run")
    with pytest.raises(PolicyError):
        press(page, c, gate=gate, token=approve(gate, info, c, "advance"), fingerprint=info.fingerprint,
              answers=ANSWERS)
    with pytest.raises(PressError, match="not_forward"):
        press_plain(page, c)
    assert page.content() == before and submissions(srv) == []


def test_token_failures_leave_page_alone(page, srv):
    info = open_b(page, srv, step=4)
    c = control(info, "Submit")
    gate = PolicyGate("run")
    good = approve(gate, info, c)
    other = c.model_copy(update={"control_id": "p1_c99"})
    before, calls = page.content(), []
    for kw in (
        {"token": None},
        {"token": approve(gate, info, c, "advance")},
        {"token": approve(gate, info, other)},
        {"token": PolicyGate("other").issue_submit(c.control_id, info.fingerprint, ANSWERS, user_said_yes=True)},
        {"token": good, "fingerprint": "changed"},
        {"token": good, "answers": {"f": "changed"}},
        {"token": good, "answers": None},
    ):
        args = {"fingerprint": info.fingerprint, "answers": ANSWERS, **kw}
        with pytest.raises(PolicyError):
            press(page, c, gate=gate, before_click=lambda: calls.append(1), **args)
    assert page.content() == before and submissions(srv) == [] and calls == []


def test_before_click_raising_means_no_click(page, srv):
    info = open_b(page, srv, step=4)

    def boom():
        raise OSError("disk full")

    before = page.content()
    with pytest.raises(OSError):
        go(page, info, "Submit", before_click=boom)
    page.wait_for_timeout(300)
    assert page.content() == before and submissions(srv) == []


def test_one_token_one_submission(page, srv):
    info = open_b(page, srv, step=4)
    c = control(info, "Submit")
    gate = PolicyGate("run")
    kw = {"gate": gate, "token": approve(gate, info, c), "fingerprint": info.fingerprint, "answers": ANSWERS}
    press(page, c, **kw)
    with pytest.raises((PolicyError, PressError)):
        press(page, c, **kw)
    assert verify_submission(page, info, "p2")[0].status == "verified"
    assert len(submissions(srv)) == 1


@pytest.mark.parametrize("script,reason", [
    ("next.textContent = 'Submit'", "gone"),
    ("next.setAttribute('aria-label', 'Submit')", "gone"),
    ("next.remove()", "gone"),
    ("next.disabled = true", "disabled"),
    ("next.setAttribute('aria-disabled', 'true')", "disabled"),
])
def test_changed_or_disabled_control_is_refused(page, srv, script, reason):
    info = open_b(page, srv)
    page.evaluate(script)
    with pytest.raises(PressError) as e:
        go(page, info, "Next")
    assert e.value.reason == reason


def test_stop_and_unclear_click(page, srv):
    info = open_b(page, srv)
    with pytest.raises(PressError, match="stopped"):
        go(page, info, "Next", should_stop=lambda: True)
    # something covers the button: one attempt, reported as unclear
    page.evaluate("""() => { const d = document.createElement('div');
        d.style = 'position:fixed;inset:0'; document.body.append(d); }""")
    calls = []
    with pytest.raises(PressError) as e:
        go(page, info, "Next", before_click=lambda: calls.append(1))
    assert (e.value.reason, str(e.value), calls) == ("click_unclear", "click_unclear", [1])


def test_press_plain(page, srv):
    info = open_b(page, srv, step=1)
    for text, role in (("Next", "next"), ("Next", "other"), ("Back", "submit")):
        with pytest.raises(PressError, match="not_forward"):
            press_plain(page, control(info, text).model_copy(update={"role": role}))
    for name in ("Submit", "Continue"):  # either text is enough, whatever the role says
        with pytest.raises(PressError, match="not_forward"):
            press_plain(page, control(info, "Back").model_copy(update={"accessible_name": name}))
    assert page.locator("#progress").inner_text() == "Step 2 of 5"
    with pytest.raises(PressError, match="not_forward"):
        press(page, control(info, "Back"), gate=PolicyGate("run"), token=None, fingerprint=info.fingerprint)
    press_plain(page, control(info, "Back"))
    assert page.locator("#progress").inner_text() == "Step 1 of 5"


@pytest.mark.parametrize("html", [
    "<form><button id=t>Decline</button></form>",
    "<form><input id=t type=image alt=Decline></form>",
    "<form id=f></form><button id=t form=f>Decline</button>",
    "<form><button><span id=t>Decline</span></button></form>",
    "<form><label id=t for=b>Decline</label><button id=b>x</button></form>",
    "<form><div id=t role=button><input type=submit value=Decline></div></form>",
    "<form><button><span id=h></span></button></form><script>h.attachShadow({mode:'open'})"
    ".innerHTML='<b id=t>Decline</b>'</script>",
], ids=["button", "image", "form-attribute", "inside-button", "label", "wraps-button", "shadow"])
def test_what_would_submit_is_recognised(page, html):
    page.set_content(html)
    assert page.locator("#t").evaluate(_SENDS)


@pytest.mark.parametrize("button, pressed", [
    ("<button type=button onclick='window.hit = 1'>Decline cookies</button>", None),
    ("<button type=button onclick='this.form.requestSubmit()'>Decline cookies</button>", "tried_to_submit"),
    ("<button>Decline cookies</button>", "would_submit"),
], ids=["ordinary", "scripted-submit", "submit-button"])
def test_cookie_buttons(page, button, pressed):
    page.set_content(f"<form><div class=consent>We use cookies. {button}</div></form>"
                     "<script>window.sent = 0; addEventListener('submit', e => { sent++; e.preventDefault() })</script>")
    control = cookie_choice(page)
    if pressed:
        with pytest.raises(PressError, match=pressed):
            press_plain(page, control)
    else:
        press_plain(page, control)
        assert page.evaluate("window.hit") == 1
    assert page.evaluate("window.sent") == 0
