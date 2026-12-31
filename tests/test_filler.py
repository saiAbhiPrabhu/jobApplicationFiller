import traceback

import pytest
from playwright.sync_api import sync_playwright

from app.filler import FillError, date_order, date_parts, fill
from app.policy import PolicyError, PolicyGate
from app.reader import install, read_fields
from app.schemas import Field, Sensitivity
from practice_forms.server import start_servers

SECRET = "Zebra-Quartz-7731"  # a made-up value that must never appear in an error
FP = "fp1"


@pytest.fixture(scope="module")
def srv():
    s = start_servers(18835, 18836)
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
    ctx = browser.new_context()
    install(ctx)
    pg = ctx.new_page()
    yield pg
    ctx.close()


def read(page, html):
    page.set_content(html)
    return read_fields(page, "p1")[0]


def do(page, field, value, **kw):
    gate = PolicyGate("run")
    tok = gate.issue_fill(field, FP, user_approved=True)
    fill(page, field, value, gate=gate, token=tok, fingerprint=FP, **kw)


def fails(page, field, value, reason, **kw):
    with pytest.raises(FillError) as e:
        do(page, field, value, **kw)
    assert e.value.reason == reason and e.value.field_id == field.field_id
    text = "".join(traceback.format_exception(e.value))
    if isinstance(value, str):
        assert value not in text
    return e.value


def test_no_bad_token_touches_the_page(page):
    a, b = read(page, "<label>A <input id=a></label><label>B <input id=b></label>")
    gate = PolicyGate("run")
    used = gate.issue_fill(a, FP)
    gate.consume(used, "fill", a.field_id, FP)
    for token, fp in [(None, FP), (used, FP), (gate.issue_fill(b, FP), FP), (gate.issue_fill(a, FP), "changed")]:
        with pytest.raises(PolicyError) as e:
            fill(page, a, SECRET, gate=gate, token=token, fingerprint=fp)
        assert SECRET not in str(e.value)
    assert page.input_value("#a") == ""


def test_user_enters_is_refused_even_with_a_token(page):
    f = read(page, "<label>Name <input id=a></label>")[0]
    gate = PolicyGate("run")
    tok = gate.issue_fill(f, FP)
    locked = f.model_copy(update={"sensitivity": Sensitivity.USER_ENTERS, "current_value": None})
    with pytest.raises(FillError):
        fill(page, locked, SECRET, gate=gate, token=tok, fingerprint=FP)
    assert page.input_value("#a") == "" and tok.used


def test_reasons_and_no_value_in_errors(page, tmp_path):
    name, pick, short, off, radio, resume = read(page, """
      <label>Name <input id=a></label>
      <label>Pick <select><option>One</option></select></label>
      <label>Short <input maxlength=3></label>
      <label>Off <input disabled></label>
      <fieldset><legend>Shift</legend><label><input type=radio name=r>Day</label></fieldset>
      <label>Resume <input type=file></label>""")
    fails(page, pick, SECRET, "not_offered")
    fails(page, pick.model_copy(update={"options": []}), SECRET, "no_options")
    fails(page, radio, SECRET, "not_offered")
    fails(page, short, SECRET, "too_long")
    fails(page, off, SECRET, "ask_user")
    fails(page, resume, str(tmp_path / SECRET), "file_missing")
    page.evaluate("document.querySelector('#a').remove()")
    fails(page, name, SECRET, "gone")
    fails(page, name, SECRET, "gone", second_try=True)


def test_should_stop_halts_before_the_next_action(page):
    f = read(page, """<input role=combobox aria-label=City aria-controls=l>
      <ul id=l role=listbox><li role=option onclick="window.picked=1">Oslo</li></ul>""")[0]
    fails(page, f, "Oslo", "stopped", should_stop=lambda: True)
    assert page.input_value("input") == ""
    calls = iter([False] * 5)  # find, list attribute, frame handle, typable, focus
    fails(page, f, "Oslo", "stopped", should_stop=lambda: next(calls, True))
    assert page.input_value("input") == "" and page.evaluate("window.picked") is None


def test_combobox_not_offered_clears_and_never_presses_enter(page):
    f = read(page, """<form onsubmit="window.sent=1;return false">
      <input role=combobox aria-label=City aria-controls=l>
      <ul id=l role=listbox><li role=option>Oslo</li></ul></form>""")[0]
    fails(page, f, SECRET, "not_offered")
    assert page.input_value("input") == "" and page.evaluate("window.sent") is None


def test_hidden_checkbox_uses_label_and_uncheck(page):
    f = read(page, "<label><input type=checkbox id=c style='display:none'><span>Email me</span></label>")[0]
    do(page, f, True)
    assert page.is_checked("#c")
    do(page, f, "no")
    assert not page.is_checked("#c")
    do(page, f, "yes", second_try=True)
    assert page.is_checked("#c")


def test_date_formats(page):
    dmy, iso, month, none, native = read(page, """
      <label>From DD/MM/YYYY <input></label>
      <label>Start <input placeholder=YYYY-MM-DD></label>
      <label>Since MM/YYYY <input></label>
      <label>When <input></label>
      <label>Day <input type=date></label>""")
    inputs = page.locator("input")
    do(page, dmy, "2027-03-02")
    do(page, iso, "2027-03-02")
    do(page, month, "2027-03")
    do(page, native, "2027-03-02")
    assert [inputs.nth(i).input_value() for i in (0, 1, 2, 4)] == ["02/03/2027", "2027-03-02", "03/2027", "2027-03-02"]
    # no day is invented, and no order is guessed
    for f, v in [(dmy, "2027-03"), (native, "2027-03"), (native, "03/02/2027"), (dmy, "2027-13-01")]:
        fails(page, f, v, "ask_user")
    fails(page, none.model_copy(update={"kind": "date"}), "2027-03-02", "ask_user")


def test_date_helpers():
    f = Field(field_id="x", page_id="p", label="Date", help_text="MM-DD-YYYY")
    assert date_order("text", f, "") == ("mdy", "-")
    assert date_order("text", f, "DD/MM/YYYY") is None  # the page contradicts itself
    assert date_order("week", f, "") is None
    assert date_parts("3/2/2027", "mdy") == {"m": 3, "d": 2, "y": 2027}
    assert date_parts("3/2/27", "mdy") is None and date_parts("02/30/2027", "mdy") is None


def test_calendar_never_presses_a_submit_button(page):
    f = read(page, """<form onsubmit="window.sent=1;return false"><div>
      <label>Start MM/DD/YYYY <input readonly></label><button>Calendar</button></div></form>""")[0]
    fails(page, f, "2027-03-02", "ask_user")
    assert page.evaluate("window.sent") is None


def test_second_method_for_select_combobox_datalist_and_file(page, tmp_path):
    pick, combo, listed, resume = read(page, """
      <label>Pick <select onchange="window.n=1"><option>One</option><option>United States</option></select></label>
      <input role=combobox aria-label=City aria-controls=l>
      <ul id=l role=listbox><li role=option onclick="document.querySelector('[role=combobox]').value='Oslo'">Oslo</li></ul>
      <label>Town <input list=d></label><datalist id=d><option value=Bergen></datalist>
      <label>Resume <input type=file onchange="window.files=(window.files||0)+1"></label>""")
    do(page, pick, "USA", second_try=True)
    assert page.eval_on_selector("select", "e => [e.value, window.n]") == ["United States", 1]
    do(page, combo, "oslo", second_try=True)
    assert page.input_value("[role=combobox]") == "Oslo"
    do(page, listed, "bergen")
    assert page.input_value("[list]") == "Bergen"
    path = tmp_path / "resume.pdf"
    path.write_bytes(b"x")
    do(page, resume, str(path))
    do(page, resume, str(path), second_try=True)
    assert page.evaluate("window.files") >= 2


FORM = "<form onsubmit=\"window.sent = 1; return false\">{}</form>"


@pytest.mark.parametrize("handler", [
    "onchange='this.form.requestSubmit()'",
    "onchange='setTimeout(() => this.form.submit(), 0)'",
    "onfocusout='this.form.requestSubmit()'",
    "onchange='setTimeout(() => this.form.requestSubmit(), 100)'",
], ids=["requestSubmit", "timeout-0", "focusout", "timeout-100"])
def test_a_field_that_submits_is_stopped_and_asked_about(page, handler):
    [field] = read(page, FORM.format(f"<label>Name<input {handler}></label>"))
    fails(page, field, "Maya", "tried_to_submit")
    assert page.evaluate("window.sent") is None
    page.evaluate("document.forms[0].requestSubmit()")  # the guard is gone afterwards
    assert page.evaluate("window.sent") == 1


def test_an_ordinary_select_fills_and_leaves_no_guard(page):
    [field] = read(page, FORM.format("<label>Country<select onchange='window.changed = 1'>"
                                     "<option>Pick<option>Canada</select></label>"))
    do(page, field, "Canada")
    assert page.evaluate("[document.querySelector('select').value, window.changed]") == ["Canada", 1]
    assert page.evaluate("String(HTMLFormElement.prototype.submit)") == "function submit() { [native code] }"


def test_no_control_character_is_typed(page):
    [field] = read(page, "<label>City<input role=combobox aria-controls=x></label><ul id=x role=listbox>"
                   "<li role=option onclick=\"document.querySelector('input').value = 'Oslo'\">Oslo</li></ul>"
                   "<script>window.keys = []; addEventListener('keydown', e => keys.push(e.key), true)</script>")
    do(page, field, "\tOslo\r\n")
    assert not {"Enter", "Tab"} & set(page.evaluate("window.keys"))
    assert page.locator("input").input_value() == "Oslo"
