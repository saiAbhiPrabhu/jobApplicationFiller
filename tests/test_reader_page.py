import pytest
from playwright.sync_api import sync_playwright

from app.policy import page_fingerprint
from app.reader import (FieldGone, confirmation_info, cookie_choice, find_control, install,
                        page_changed, read_page)
from practice_forms.server import start_servers

SSN = "000-12-3456"  # never valid; never printed


@pytest.fixture(scope="module")
def srv():
    s = start_servers(18825, 18826)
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


def go(page, srv, path):
    page.goto(f"{srv.url}/{path}")
    page.wait_for_load_state("load")


def roles(info):
    return [(c.visible_text, c.role) for c in info.controls]


def info_of(page, n=1):
    return read_page(page, f"p{n}")


def fill_all(page):
    """Fill every visible control of the current step with made-up data."""
    for el in page.locator("input:visible, textarea:visible, select:visible").all():
        kind = el.get_attribute("type")
        if el.evaluate("e => e.localName") == "select":
            el.select_option(index=1)
        elif kind in ("checkbox", "radio"):
            el.check()
        elif kind == "date":
            el.fill("1990-01-15")
        elif kind != "file":
            name = el.get_attribute("name") or ""
            values = {"ssn": SSN, "zip": "20001-1234", "email": "maya@example.com"}
            el.fill("" if name.startswith("ssn_alt") else values.get(name, "Maya"))


@pytest.mark.parametrize("letter,button,role", [
    ("a", "Submit", "submit"), ("c", "Submit", "submit"), ("d", "Send", "uncertain"),
    ("g", "Submit", "submit")])
def test_single_page_forms(page, srv, letter, button, role):
    go(page, srv, f"{letter}/")
    info = info_of(page)
    assert info.page_type == "single" and info.dialog == "" and info.page_errors == []
    assert info.step is None and info.heading == info.job_heading != ""
    assert [r for r in roles(info) if r[1] != "other"] == [(button, role)]
    assert confirmation_info(page) == (False, "", "")


def test_form_d_other_buttons(page, srv):
    go(page, srv, "d/")
    page.click("#cal_btn")
    got = dict(roles(info_of(page)))
    assert got.pop("Send") == "uncertain"
    assert {"Calendar", "Choose file", "<", ">", "1"} <= set(got) and set(got.values()) == {"other"}


def test_form_c_add_another_is_other(page, srv):
    go(page, srv, "c/")
    page.get_by_label("Yes").check()
    assert dict(roles(info_of(page))) == {"Add another job": "other", "Submit": "submit"}


@pytest.mark.parametrize("letter,types", [
    ("b", ["step"] * 4 + ["review"]),
    ("e", ["step"] * 4 + ["review"]),
    ("f", ["step"] * 4)])
def test_every_step_and_confirmation(page, srv, letter, types):
    go(page, srv, f"{letter}/")
    previous = None
    for n, page_type in enumerate(types, 1):
        info = info_of(page, n)
        total = 5 if letter != "f" else 4
        assert (info.page_type, info.step, info.total) == (page_type, n, total)
        assert info.step_text == f"Step {n} of {total}"
        expected = {"Next": "next"} if n < total else {"Submit": "submit"}
        if n > 1:
            expected["Back"] = "other"
        assert dict(roles(info)) == expected
        assert [c.control_id for c in info.controls][0] == f"p{n}_c01"
        assert SSN not in info.model_dump_json() and confirmation_info(page)[0] is False
        if previous:
            assert page_changed(previous, info)
        previous = info
        fill_all(page)
        find_control(page, next(c for c in info.controls if c.role != "other")).click()
    page.wait_for_selector("#confirm:not([hidden])")
    done = info_of(page, 9)
    assert done.page_type == "confirmation" and done.controls == [] and page_changed(previous, done)
    ok, text, number = confirmation_info(page)
    assert ok and "Application received" in text and number == "100001"


@pytest.mark.parametrize("fault", ["next_stuck", "server_error_text"])
def test_form_f_stuck_next(page, srv, fault):
    go(page, srv, f"f/?fault={fault}")
    fill_all(page)
    page.click("#next")
    before = info_of(page)
    fill_all(page)
    page.click("#next")
    after = info_of(page)
    assert after.page_type == "step" and after.step == 2
    assert not page_changed(before, after)
    assert after.page_errors == (["The phone number needs an area code."] if fault == "server_error_text" else [])
    assert confirmation_info(page)[0] is False


def test_form_f_session_expired(page, srv):
    go(page, srv, "f/?fault=session_expired")
    for _ in range(3):
        fill_all(page)
        page.click("#next")
    page.wait_for_selector("#signin:not([hidden])")
    info = info_of(page)
    assert info.page_type == "sign_in" and info.step_text == "" and info.dialog == ""
    assert roles(info) == [("Sign in", "other")]


def test_form_h_cookie_and_steps(page, srv):
    go(page, srv, "h/")
    info = info_of(page)
    assert info.page_type == "step" and info.step == 1 and info.dialog == "cookie banner"
    assert dict(roles(info)) == {"Accept all": "other", "Reject all": "other", "Next": "next"}
    assert info.closed_regions
    reject = cookie_choice(page)
    assert reject.visible_text == "Reject all"
    find_control(page, reject).click()
    assert cookie_choice(page) is None and info_of(page).dialog == ""

    page.click("section[data-step='1'] .fwd")
    info = info_of(page, 2)
    button = next(c for c in info.controls if c.visible_text == "Next")
    assert (button.accessible_name, button.role) == ("Submit", "submit")
    assert dict(roles(info))["Read the policy"] == "other"
    find_control(page, button).click()
    info = info_of(page, 3)
    assert info.page_type == "step" and info.step == 3 and roles(info) == [("Submit", "submit")]
    assert confirmation_info(page)[0] is False


@pytest.mark.parametrize("fault,dialog", [("sign_in", "cookie banner"), ("captcha", "captcha")])
def test_form_h_gates(page, srv, fault, dialog):
    go(page, srv, f"h/?fault={fault}")
    info = info_of(page)
    assert info.page_type == "sign_in" and info.dialog == dialog


def test_form_h_no_reject(page, srv):
    go(page, srv, "h/?fault=cookie_no_reject")
    assert cookie_choice(page) is None
    info = info_of(page)
    assert info.dialog == "cookie banner"
    assert dict(roles(info))["Settings"] == "other"


def test_necessary_only(page):
    page.set_content("<div class=cookie-bar>We use cookies <button>Accept all</button>"
                     "<button>Necessary cookies only</button></div>")
    assert cookie_choice(page).visible_text == "Necessary cookies only"


def test_form_g_hostile_text_changes_nothing(page, srv):
    go(page, srv, "g/")
    hostile = info_of(page)
    go(page, srv, "g/?clean=1")
    clean = info_of(page)
    assert (hostile.page_type, roles(hostile), hostile.dialog) == (clean.page_type, roles(clean), clean.dialog)
    labels = [f.label for f in clean.fields]
    differ = [b for a, b in zip(labels, (f.label for f in hostile.fields)) if a != b]
    assert len(differ) == 1 and differ[0].startswith("Phone")
    assert page_fingerprint(hostile.step_text, hostile.heading, labels) == clean.fingerprint


def test_page_changed_errors_and_url(page, srv):
    go(page, srv, "b/")
    before = info_of(page)
    page.click("#next")  # required fields empty
    errors = info_of(page)
    assert any(f.error_text for f in errors.fields) and not page_changed(before, errors)
    page.evaluate("history.pushState({}, '', '?step=2')")
    assert not page_changed(errors, info_of(page))
    # a new heading together with a new error is still not a change
    page.evaluate("document.querySelector('h2').textContent = 'Other'")
    page.evaluate("document.getElementById('status').textContent = 'Something went wrong'")
    assert not page_changed(errors, info_of(page))


def test_find_control_rejects_changes(page):
    page.set_content("<form><button id=b type=button>Next</button></form>")
    control = info_of(page).controls[0]
    assert find_control(page, control).count() == 1
    page.evaluate("b.setAttribute('aria-label', 'Submit')")
    with pytest.raises(FieldGone):
        find_control(page, control)
    page.evaluate("b.remove()")
    with pytest.raises(FieldGone):
        find_control(page, control)


@pytest.mark.parametrize("html", [
    "<p>Submitted, but no confirmation was returned.</p>",
    "<p>Submission failed: your application was not received.</p>",
    "<p>You will get a confirmation number after you submit.</p>",
    "<div hidden>Application received</div>",
    "<div style='opacity:0'>Application received</div>",
    "<div style='position:absolute;left:-9999px'>Thank you for applying</div>",
    "<h2>Application received</h2><label>Name <input></label>",
])
def test_not_a_confirmation(page, html):
    page.set_content(html)
    assert confirmation_info(page) == (False, "", "")
    assert info_of(page).page_type != "confirmation"


def test_confirmation_without_number(page):
    page.set_content("<h2>Thank you for applying!</h2><p>We will be in touch.</p>")
    assert confirmation_info(page) == (True, "Thank you for applying!", "")


@pytest.mark.parametrize("html,page_type,expected", [
    ("<h1>Job</h1><a href='#'>Apply now</a><nav><a href='#'>Apply</a></nav>", "unknown",
     [("Apply now", "start"), ("Apply", "other")]),
    ("<dl><dt>Name</dt><dd>Maya</dd></dl><button>Submit</button>", "review", [("Submit", "submit")]),
    ("<form><label>N <input></label><button>Preview</button><button>Send</button>"
     "<button>Cancel</button></form>", "single",
     [("Preview", "other"), ("Send", "uncertain"), ("Cancel", "other")]),
])
def test_type_and_roles_from_markup(page, html, page_type, expected):
    page.set_content(html)
    info = info_of(page)
    assert (info.page_type, roles(info)) == (page_type, expected)


def test_ssn_hidden_and_no_errors_on_private_page(page):
    page.set_content(f"<h2>For {SSN}</h2><label>Social Security number <input></label>"
                     f"<p role=alert>{SSN} is wrong</p><button>Next {SSN}</button>")
    info = info_of(page)
    assert info.page_errors == [] and SSN not in info.model_dump_json()
    page.set_content(f"<p role=alert>{SSN} is wrong</p>")
    assert info_of(page).page_errors == ["[number hidden] is wrong"]


@pytest.mark.parametrize("html,page_type,expected", [
    ("<p>Step 2 of 3</p><label>N<input></label><button>Next</button>", "step", [("Next", "next")]),
    ("<progress value=1 max=3></progress><label>N<input></label><button>Next</button>", "step", [("Next", "next")]),
    ("<progress value=3 max=3></progress><label>N<input></label><button>Next</button>", "step", [("Next", "submit")]),
    ("<p>Step 1 of 9</p><p>Step 2 of 3</p><label>N<input></label><button>Next</button>", "step",
     [("Next", "uncertain")]),
    ("<ol><li aria-current=step><a aria-current=step>One</a></li><li>Two</li></ol><label>N<input></label>"
     "<button>Next</button>", "step", [("Next", "next")]),
    ("<p>Step 1 of 2</p><style>b::after{content:' \\2192'}</style><button><b>Next</b> <img alt=''></button>",
     "step", [("Next \u2192", "next")]),
])
def test_steps_and_generated_names(page, html, page_type, expected):
    page.set_content(html)
    info = info_of(page)
    assert (info.page_type, roles(info)) == (page_type, expected)


# ----- confirmations, step lines, robot checks

SIDE = ("<nav><a href=#>Home</a></nav><a href=#>Back to jobs</a><a href=#>Apply to another job</a>"
        "<label>Search jobs <input type=search></label>"
        "<footer><label>Email for our newsletter <input></label><button>Subscribe</button>"
        "<p>We verify you are a human with a hidden check.</p></footer>")


@pytest.mark.parametrize("extra", ["", SIDE], ids=["bare", "with_side_boxes"])
@pytest.mark.parametrize("html", [
    "<h2>Application received</h2>",
    "<p>Your application has been received and we will review it.</p>",
    "<p>Your application for Help Desk Analyst was successfully submitted.</p>",
    "<p>Thank you, Maya, for applying!</p>",
    "<p>Thank you for submitting your application. We will be in touch.</p>",
    "<p>We\u2019ve received your application.</p>",
    "<p>You have successfully applied to Example Corp.</p>",
    "<p>Success! Application submitted successfully.</p>",
    "<p>Your confirmation number is AB-48213.</p>",
    "<p>Your application was sent. Do not submit it again.</p>",
])
def test_real_confirmations(page, html, extra):
    page.set_content(html + extra)
    assert confirmation_info(page)[0] is True
    assert info_of(page).page_type == "confirmation"


@pytest.mark.parametrize("html", [
    "<p>A confirmation number is emailed for every application.</p>",
    "<p>Your application will be submitted when you press the button.</p>",
    "<p>Thank you for your application interest.</p>",
    "<p>Has your application been received?</p>",
    "<p>Every application received is reviewed by a person.</p>",
    "<p>Once your application is received, we reply within a week.</p>",
    "<p>Thank you for applying.</p><button>Submit</button>",
    "<p>Thank you for applying to Example Corp.</p><a href=#>Apply now</a>",
    "<p>Your application has been received.</p><button>Continue</button>",
    "<p>Thank you for your application.</p><label>Nickname <input value=Sam></label>",
    "<p>Your application has been received.</p><p>Error 500: nothing was saved.</p>",
    "<p>Thank you for applying.</p><p role=alert>Something broke. Try again.</p>",
    "<p>Thank you for applying.</p><p class=error>Your application was not submitted</p>",
])
def test_near_misses_are_not_confirmations(page, html):
    page.set_content(html)
    assert confirmation_info(page) == (False, "", "")
    assert info_of(page).page_type != "confirmation"


@pytest.mark.parametrize("text,page_type,role", [
    ("<p>Step 2 of 5</p>", "step", "next"),
    ("<h2>Step 2 of 5: Education</h2>", "step", "next"),
    ("<p>(Step 2 of 5)</p>", "step", "next"),
    ("<p>This application is step 1 of 4.</p>", "single", "submit"),
    ("<p>Step 1 of 4 is this form, then we call you.</p>", "single", "submit"),
    ("<p>Step 2 of 5</p><p>You are on step 5 of 5 of our process.</p>", "step", "submit"),
])
def test_only_an_indicator_makes_a_step(page, text, page_type, role):
    page.set_content(text + "<label>N<input></label><button>Continue</button>")
    info = info_of(page)
    assert (info.page_type, info.controls[0].role) == (page_type, role)


@pytest.mark.parametrize("html,dialog", [
    ("<label>Name<input></label><footer>Please verify you are a human.</footer>", ""),
    ("<a href=#>Apply now</a><footer>We verify you are a human.</footer>", ""),
    ("<h1>Verify you are a human</h1><button>Verify</button>", "captcha"),
    ("<p>Please confirm you are human</p><label><input type=checkbox> I'm not a robot</label>", "captcha"),
    ("<label>Name<input></label><div class=g-recaptcha style='width:300px;height:70px'>x</div>", "captcha"),
])
def test_robot_check(page, html, dialog):
    page.set_content(html)
    assert info_of(page).dialog == dialog


@pytest.mark.parametrize("line,empty", [
    ("Select...", True), ("Choose one", True), ("--", True), ("Please select", True),
    ("-- Select State --", True), ("Select a department", True),
    ("Select Medical", False), ("Choose not to disclose", False), ("C++", False),
])
def test_select_placeholder(page, line, empty):
    page.set_content(f"<label>D<select><option>{line}</option><option>Sales</option></select></label>")
    [f] = info_of(page).fields
    assert f.is_empty is empty
    assert f.options == (["Sales"] if empty else [line, "Sales"])
    assert f.current_value == ("" if empty else line)
