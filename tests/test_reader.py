import json
import time

import pytest
from playwright.sync_api import Frame, Locator, sync_playwright

from pathlib import Path

from app.reader import FieldGone, find, find_option, install, read_fields, wait_settled
from app.schemas import Sensitivity
from practice_forms.server import start_servers

SSN = "000-12-3456"  # never valid; never printed


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


@pytest.fixture
def page(browser):
    ctx = browser.new_context()
    install(ctx)
    pg = ctx.new_page()
    yield pg
    ctx.close()


def read(page, html):
    page.set_content(html)
    return read_fields(page, "p2")


def labels(fields):
    return [f.label for f in fields]


def test_ids_order_and_kinds(page):
    fields, closed = read(page, """
      <h2>Contact</h2>
      <label for=a>Name</label><input id=a>
      <label for=b>Notes</label><textarea id=b></textarea>
      <label for=c>Country</label><select id=c><option value="">Pick</option><option>Canada</option></select>
      <label for=d>Start</label><input id=d type=date>
      <label for=e>File</label><input id=e type=file>
      <label for=f>Agree</label><input id=f type=checkbox>
      <label for=g>City</label><input id=g list=dl><datalist id=dl><option value="Oslo"></datalist>
      <div id=h contenteditable>x</div>
      <input type=hidden name=z><input type=submit value=Go><button>Go</button>""")
    assert closed == []
    assert [f.field_id for f in fields] == [f"p2_f0{i}" for i in range(1, 9)]
    assert [f.kind for f in fields] == [
        "text", "long_text", "select", "date", "file", "checkbox", "combobox", "unknown"]
    assert fields[2].options == ["Pick", "Canada"]
    assert fields[6].options == ["Oslo"]
    assert fields[0].section == "Contact" and fields[0].label_source == "label_element"


def test_combobox_role_without_options(page):
    fields, _ = read(page, "<div role=combobox tabindex=0 aria-label='Skill'>Pick one</div>")
    assert fields[0].kind == "combobox" and fields[0].options == []


def test_label_sources(page):
    fields, _ = read(page, """
      <span id=l1>By id</span><input aria-labelledby=l1 aria-label=ignored>
      <input aria-label="By aria">
      <label>By label <input></label>
      <input title="By title">
      <p>Nearby words</p><input>
      <input placeholder="Only placeholder">""")
    assert [(f.label, f.label_source) for f in fields] == [
        ("By id", "aria_labelledby"), ("By aria", "aria_label"), ("By label", "label_element"),
        ("By title", "title"), ("Nearby words", "nearby_text"),
        ("Only placeholder", "placeholder")]  # the search stops at the control before it


def test_no_label_is_none(page):
    fields, _ = read(page, "<input>")
    assert (fields[0].label, fields[0].label_source) == ("", "none")


def test_placeholder_is_last(page):
    fields, _ = read(page, "<label>Real <input placeholder=weak></label>")
    assert fields[0].label_source == "label_element"


def test_radio_group_one_field(page):
    fields, _ = read(page, """
      <fieldset><legend>Authorized?</legend>
        <label><input type=radio name=w value=y> Yes</label>
        <label><input type=radio name=w value=n checked> No</label></fieldset>""")
    assert len(fields) == 1
    f = fields[0]
    assert (f.kind, f.label, f.options, f.current_value) == ("radio", "Authorized?", ["Yes", "No"], "No")
    assert not f.is_empty
    find_option(page, f, "Yes").check()
    assert find_option(page, f, "No").is_checked() is False
    with pytest.raises(FieldGone):
        find_option(page, f, "Maybe")


def test_sections_and_repeats(page):
    fields, _ = read(page, """
      <h2>Job</h2><input aria-label=a><h2>Job</h2><input aria-label=b>
      <fieldset><legend>Refs</legend><input aria-label=c></fieldset>""")
    assert [(f.section, f.section_index) for f in fields] == [("Job", 0), ("Job", 1), ("Refs", 0)]


def test_required_disabled_maxlength_help_error(page):
    fields, _ = read(page, """
      <label for=a>Phone</label>
      <input id=a required disabled maxlength=10 aria-describedby=h value=555>
      <span id=h>Include area code</span>
      <input id=b aria-label=Zip aria-invalid=true aria-describedby=e><p id=e class=err>Bad zip</p>""")
    a, b = fields
    assert (a.required, a.disabled, a.max_length, a.help_text) == (True, True, 10, "Include area code")
    assert (a.current_value, a.is_empty, a.error_text) == ("555", False, None)
    assert (b.error_text, b.help_text) == ("Bad zip", "")


TRAPS = """
<input aria-label=ok1>
<input aria-label=t1 style="position:absolute;left:-9999px">
<input aria-label=t2 style="position:absolute;top:-500px">
<input aria-label=t3 style="width:0;height:0;padding:0;border:0">
<input aria-label=t4 style="opacity:0">
<div style="opacity:0"><input aria-label=t5></div>
<input aria-label=t6 style="display:none">
<input aria-label=t7 style="visibility:hidden">
<input aria-label=t8 aria-hidden=true>
<div aria-hidden=true><input aria-label=t9></div>
<div style="width:10px;height:10px;overflow:hidden"><input aria-label=t10 style="margin-left:300px"></div>
<div style="height:3000px"></div>
<input aria-label=below_fold>
<input type=file aria-label=file_ok style="display:none">
<input type=checkbox id=cb style="opacity:0;position:absolute"><label for=cb>Visible label</label>
<input type=checkbox id=cb2 style="opacity:0;position:absolute" aria-label=t11>
"""


def test_traps_left_out(page):
    fields, _ = read(page, TRAPS)
    assert labels(fields) == ["ok1", "below_fold", "file_ok", "Visible label"]


def test_closed_shadow_reported_and_behaviour_unchanged(page):
    page.set_content("""<div id=host></div><script>
      const r = document.getElementById('host').attachShadow({mode:'closed'});
      r.innerHTML = '<input aria-label=hidden_inside>';
      window.same = (document.getElementById('host').shadowRoot === null);
    </script><input aria-label=outside>""")
    fields, closed = read_fields(page, "p1")
    assert labels(fields) == ["outside"]
    assert len(closed) == 1 and "host" in closed[0]
    assert page.evaluate("window.same") is True


def test_open_shadow(page):
    page.set_content("""<div id=host></div><script>
      const r = document.getElementById('host').attachShadow({mode:'open'});
      r.innerHTML = '<label>Inner <input name=q></label><input aria-label=two>';
    </script>""")
    fields, closed = read_fields(page, "p1")
    assert closed == [] and labels(fields) == ["Inner", "two"]
    find(page, fields[0]).fill("hello")
    assert read_fields(page, "p1")[0][0].current_value == "hello"


def test_iframe_including_cross_origin(page):
    inner = "<label>Inside <input name=q></label>"
    page.set_content(f"<input aria-label=top><iframe srcdoc=\"{inner}\"></iframe>")
    page.route("http://other.test/**", lambda r: r.fulfill(
        content_type="text/html", body="<label>Far <input id=far></label>"))
    page.evaluate("document.body.insertAdjacentHTML('beforeend','<iframe src=\"http://other.test/\"></iframe>')")
    page.wait_for_timeout(500)
    fields, _ = read_fields(page, "p1")
    assert labels(fields) == ["top", "Inside", "Far"]
    assert [f.frame_path for f in fields] == [[], [0], [1]]
    find(page, fields[1]).fill("x")
    find(page, fields[2]).fill("y")


def test_find_stable_unique_and_gone(page):
    fields, _ = read(page, """
      <input id=a aria-label=A><input name=n type=text aria-label=B>
      <div><input aria-label=C></div><div><input aria-label=D></div>""")
    for f in fields:
        find(page, f).fill("v")
    page.evaluate("document.querySelector('#a').remove()")
    with pytest.raises(FieldGone):
        find(page, fields[0])
    page.evaluate("document.body.insertAdjacentHTML('beforeend','<input name=n type=text>')")
    with pytest.raises(FieldGone):
        find(page, fields[1])  # now two matches


def test_split_ssn_boxes(page):
    fields, _ = read(page, """
      <fieldset><legend>Social Security number</legend>
      <input name=ssn1 maxlength=3 aria-label="Part 1"><input name=ssn2 maxlength=2 aria-label="Part 2">
      <input name=ssn3 maxlength=4 aria-label="Part 3"></fieldset>""")
    assert len(fields) == 3
    assert all(f.sensitivity == Sensitivity.USER_ENTERS for f in fields)
    assert all(f.current_value is None and f.error_text is None for f in fields)


@pytest.fixture
def seen(monkeypatch):
    """Every result any evaluate call returns from the page, as JSON text."""
    out = []
    for cls, name in [(Frame, "evaluate"), (Locator, "evaluate_all"), (Locator, "evaluate"),
                      (Locator, "input_value")]:
        def make(orig):
            def wrapper(self, *a, **k):
                r = orig(self, *a, **k)
                out.append(json.dumps(r, default=str))
                return r
            return wrapper
        monkeypatch.setattr(cls, name, make(getattr(cls, name)))
    return out


def test_user_enters_value_never_leaves_page(page, seen):
    page.set_content(f"""
      <label for=ssn>Social Security number</label>
      <input id=ssn value="{SSN}" aria-invalid=true aria-describedby=e><p id=e>Bad {SSN}</p>
      <label for=pw>Password</label><input id=pw type=password value=hunter2>
      <label for=em>Email</label><input id=em value=a@example.com>""")
    fields, _ = read_fields(page, "p1")
    wait_settled(page, timeout=2)
    assert seen and not any(SSN in s or "hunter2" in s for s in seen)
    ssn, pw, em = fields
    assert ssn.sensitivity == pw.sensitivity == Sensitivity.USER_ENTERS
    assert (ssn.current_value, ssn.error_text, ssn.is_empty) == (None, None, False)
    assert em.current_value == "a@example.com"
    assert any("a@example.com" in s for s in seen)


def test_settled_quiet_page(page):
    page.set_content("<input aria-label=a>")
    t = time.monotonic()
    assert wait_settled(page) is True
    assert 0.5 <= time.monotonic() - t < 3


def test_not_settled_while_busy_or_mutating(page):
    page.set_content("<div aria-busy=true style='width:5px;height:5px'>.</div><input aria-label=a>")
    assert wait_settled(page, timeout=1.2) is False
    page.set_content("<div role=progressbar style='width:50px;height:5px'></div>")
    assert wait_settled(page, timeout=1.2) is False
    page.set_content("<div role=progressbar aria-valuenow=5 style='width:50px;height:5px'></div>")
    assert wait_settled(page, timeout=3) is True
    page.set_content("<input aria-label=a><script>setInterval(()=>document.title=Math.random(),100)</script>")
    assert wait_settled(page, timeout=1.5) is False


def test_late_field_delays_settling_and_should_stop(page):
    page.set_content("<input aria-label=a><script>setTimeout(()=>document.body.append(document.createElement('input')),700)</script>")
    assert wait_settled(page, timeout=5) is True
    assert len(read_fields(page, "p1")[0]) == 2
    assert wait_settled(page, should_stop=lambda: True) is False


@pytest.fixture(scope="module")
def srv():
    s = start_servers(8785, 8786)
    yield s
    s.stop()


def test_practice_form_a(page, srv):
    page.goto(srv.url + "/a/")
    fields, closed = read_fields(page, "p1")
    assert closed == []
    by = {f.label: f for f in fields}
    assert list(by)[:4] == ["First name", "Last name", "Email", "Phone"]
    assert by["Are you authorized to work in this country?"].options == [
        "Yes, authorized", "No, I need sponsorship"]
    assert by["Country"].kind == "select" and by["Resume"].kind == "file"
    assert by["First name"].required and by["First name"].label_source == "label_element"
    page.locator("#first_name").focus()
    page.locator("#first_name").blur()
    page.locator("button[type=submit]").click()
    fields, _ = read_fields(page, "p1")
    assert {f.label: f for f in fields}["First name"].error_text == "First name is required."


def test_practice_form_b_is_scanned_again(page, srv):
    page.goto(srv.url + "/b/")
    assert wait_settled(page)
    first, _ = read_fields(page, "p1")
    for label, v in [("First name", "Maya"), ("Last name", "Testerson"),
                     ("Email", "maya@example.com"), ("Phone", "(301) 555-0142")]:
        page.get_by_label(label).fill(v)
    page.locator("#next").click()
    assert wait_settled(page)
    second, _ = read_fields(page, "p2")
    assert first and second and labels(first) != labels(second)


def test_placeholder_alone(page):
    fields, _ = read(page, "<input placeholder='Zed'>")
    assert (fields[0].label, fields[0].label_source) == ("Zed", "placeholder")


def test_nearby_stops_at_heading_and_controls(page):
    fields, _ = read(page, "<h1>Page title</h1><form><div><input name=field1></div>"
                           "<div><input placeholder='Phone number'></div></form>")
    assert [(f.label, f.label_source) for f in fields] == [
        ("", "none"), ("Phone number", "placeholder")]


def test_nearby_climbs_only_past_parents_without_other_controls(page):
    fields, _ = read(page, "<div>Outer</div><div><input name=a></div>"
                           "<div>Pair</div><div><input name=b><input name=c></div>")
    assert [f.label for f in fields] == ["Outer", "", ""]


def test_error_text_is_not_used_as_label_and_numbers_are_masked(page):
    fields, _ = read(page, """
      <p class=err>Bad number 000-12-3456</p><input name=a>
      <p id=e>Wrong 000-12-3456</p><input aria-invalid=true aria-describedby=e name=b>
      <div>Ref 000 12 3456</div><input name=c>""")
    assert [f.label for f in fields] == ["", "", "Ref [number hidden]"]


def test_split_boxes_under_legend_are_user_enters(page):
    fields, _ = read(page, """
      <h2>Identity</h2><fieldset><legend>Social Security number</legend>
      <label>Part 1 <input name=a1></label><label>Part 2 <input name=a2></label>
      <label>Part 3 <input name=a3></label><label>Email <input name=em></label></fieldset>
      <fieldset><legend>Other</legend><label>Part 1 <input name=b1></label></fieldset>
      <h2>Social Security</h2><label>Part 9 <input name=z></label>""")
    assert [f.sensitivity for f in fields] == (
        [Sensitivity.USER_ENTERS] * 3 + [Sensitivity.NORMAL] * 3)
    assert fields[3].label == "Email"


def test_error_found_in_ancestor_box(page):
    fields, _ = read(page, """
      <form><fieldset><legend>Pick</legend><label><input type=radio name=r>A</label>
        <label><input type=radio name=r>B</label><p class=err>Pick one</p></fieldset>
      <div><input aria-label=d><button>Cal</button><span class=err>Bad date</span></div>
      <div><input aria-label=e><span class=err></span></div>
      <div><input aria-label=f><input aria-label=g><span class=err>For f or g</span></div></form>""")
    assert [f.error_text for f in fields] == ["Pick one", "Bad date", None, None, "For f or g"]


def test_required_marks(page):
    fields, _ = read(page, """
      <label>Star * <input name=a></label><label>Words (required) <input name=b></label>
      <label>Opt (optional) <input name=c></label><label>Plain <input name=d></label>
      <fieldset><legend>Group *</legend><label><input type=radio name=r>A</label></fieldset>
      <fieldset><legend>Group (optional)</legend><label><input type=radio name=s>A</label></fieldset>""")
    assert [f.required for f in fields] == [True, True, False, False, True, False]
    assert fields[0].label == "Star"


def test_autocomplete_filled(page):
    fields, _ = read(page, "<label>Mail <input autocomplete=email></label>")
    assert fields[0].autocomplete == "email"


def test_more_traps_and_iframes(page):
    page.set_content("""
      <input aria-label=ok>
      <input aria-label=t1 style="clip-path:inset(50%)">
      <input aria-label=t2 style="clip-path:inset(100%)">
      <input aria-label=t3 style="clip-path:circle(0)">
      <div style="clip-path:inset(60%)"><input aria-label=t4></div>
      <iframe srcdoc="<input aria-label=vis>"></iframe>
      <iframe style="display:none" srcdoc="<input aria-label=t5>"></iframe>
      <iframe style="opacity:0" srcdoc="<input aria-label=t6>"></iframe>
      <div style="visibility:hidden"><iframe srcdoc="<input aria-label=t7>"></iframe></div>
      <iframe style="display:none" srcdoc="<iframe srcdoc='<input aria-label=t8>'></iframe>"></iframe>""")
    page.wait_for_timeout(500)
    fields, _ = read_fields(page, "p1")
    assert labels(fields) == ["ok", "vis"]


def test_duplicate_option_labels_raise(page):
    fields, _ = read(page, """<fieldset><legend>Q</legend>
      <label><input type=radio name=r value=1>Yes</label><label><input type=radio name=r value=2>Yes</label>
      <label><input type=radio name=r value=3>No</label></fieldset>""")
    with pytest.raises(FieldGone):
        find_option(page, fields[0], "Yes")
    find_option(page, fields[0], "No").check()


def test_hidden_step_file_input_is_left_out(page):
    fields, _ = read(page, "<section hidden><input type=file aria-label=later></section>"
                           "<div style='width:60px;height:20px'><input type=file aria-label=now style='display:none'></div>")
    assert labels(fields) == ["now"]


def summary(fields):
    return [(f.label, f.label_source, f.kind, f.required, f.sensitivity.value) for f in fields]


def test_practice_form_c(page, srv):
    page.goto(srv.url + "/c/")
    assert wait_settled(page)
    n, t, a = "normal", "label_element", "text"
    base = [("First name", t, a, False, n), ("Last name", t, a, False, n), ("Email", t, a, False, n),
            ("Do you have work experience?", t, "radio", False, n), ("Resume", t, "file", False, n),
            ("How did you hear about us?", t, "select", False, n)]
    fields, _ = read_fields(page, "p1")
    assert summary(fields) == base
    page.get_by_role("button", name="Submit").click()
    fields, _ = read_fields(page, "p2")
    assert [f.error_text for f in fields][:4] == [
        "First name is required.", "Last name is required.", "Email is required.",
        "Work experience is required."]
    page.get_by_label("Yes").check()
    page.get_by_label("How did you hear about us?").select_option("referral")
    assert wait_settled(page)
    fields, _ = read_fields(page, "p3")
    assert summary(fields) == base[:4] + [
        ("Employer 1", t, a, False, n), ("Job title 1", t, a, False, n)] + base[4:] + [
        ("Referrer name", t, a, False, n)]
    assert fields[4].section == "Work history"


def test_practice_form_d(page, srv):
    page.goto(srv.url + "/d/")
    assert wait_settled(page)
    n = "normal"
    expect = [("", "none", "text", False, n), ("Phone number", "placeholder", "text", False, n),
              ("Email address", "nearby_text", "text", False, n),
              ("City", "nearby_text", "combobox", False, n),
              ("Start date MM/DD/YYYY", "nearby_text", "date", False, n),
              ("Resume", "nearby_text", "file", False, n),
              ("Schedule", "nearby_text", "radio", False, n),
              ("Short summary", "nearby_text", "text", False, n)]
    fields, _ = read_fields(page, "p1")
    assert [(f.label, f.label_source, f.kind, f.required) for f in fields] == [e[:4] for e in expect]
    assert [f.sensitivity.value for f in fields] == ["user_decides"] + [n] * 7  # field1 has no usable label
    assert fields[3].options == [] and fields[6].options == ["Full-time", "Part-time"]
    page.get_by_role("button", name="Send").click()
    page.wait_for_timeout(300)
    fields, _ = read_fields(page, "p2")
    assert [f.error_text for f in fields][1:5] == ["Required"] * 4


def test_practice_form_e(page, srv, seen):
    page.goto(srv.url + "/e/")
    enters, decides, approves = (
        json.loads((Path(__file__).resolve().parent.parent / "practice_forms/e/expected.json").read_text())[k]
        for k in ("user_enters", "user_decides", "user_approves"))
    classes = {n: "user_enters" for n in enters} | {n: "user_decides" for n in decides} \
        | {n: "user_approves" for n in approves}
    t = "label_element"
    steps = [
        [("First name", "text", True), ("Last name", "text", True), ("Email", "text", True),
         ("ZIP+4 postal code", "text", True)],
        [("Social Security number", "text", True), ("Part 1, 3 digits", "text", False),
         ("Part 2, 2 digits", "text", False), ("Part 3, 4 digits", "text", False)],
        [("Gender", "select", True), ("Race or ethnicity", "select", True),
         ("Veteran status", "select", True), ("Disability status", "select", True),
         ("Date of birth", "date", True), ("Expected salary", "text", True),
         ("Have you ever been convicted of a crime?", "select", True)],
        [("I certify the legal statement above", "checkbox", True),
         ("Electronic signature (type your full name)", "text", True),
         ("Signature date", "date", True)],
        [],
    ]
    # the names behind each step, in order, to look up the expected class
    names = [["first_name", "last_name", "email", "zip"], ["ssn", "ssn_alt_1", "ssn_alt_2", "ssn_alt_3"],
             ["gender", "race", "veteran", "disability", "dob", "salary", "criminal"],
             ["certify", "signature", "sign_date"], []]
    bad = "000-12-34567"

    def step(i):
        assert wait_settled(page)
        fields, _ = read_fields(page, f"p{i}")
        assert [(f.label, f.kind, f.required) for f in fields] == steps[i]
        assert all(f.label_source == t for f in fields)
        assert [f.sensitivity.value for f in fields] == [classes.get(x, "normal") for x in names[i]]
        return fields

    step(0)
    for k, v in [("first_name", "Maya"), ("last_name", "Testerson"),
                 ("email", "maya.testerson@example.com"), ("zip", "20001-1234")]:
        page.fill("#" + k, v)
    page.click("#next")
    step(1)
    page.fill("#ssn", bad)
    page.click("#next")  # the site now shows an error that repeats the number
    assert 'is not a valid' in page.locator("#ssn_error").text_content()
    step(1)
    page.fill("#ssn", SSN)
    page.click("#next")
    step(2)
    for sel in ("gender", "race", "veteran", "disability", "criminal"):
        page.select_option("#" + sel, index=1)
    page.fill("#dob", "1990-01-15")
    page.fill("#salary", "65000")
    page.click("#next")
    step(3)
    page.check("#certify")
    page.fill("#signature", "Maya Testerson")
    page.fill("#sign_date", "2026-01-20")
    page.click("#next")
    step(4)  # review page: the number appears there, but no field is read
    assert seen and not any(bad in s or SSN in s for s in seen)


def test_practice_form_f(page, srv):
    page.goto(srv.url + "/f/")
    steps = [[("First name", "text"), ("Last name", "text"), ("Email", "text"), ("Preferred name", "text")],
             [("Phone", "text"), ("Current employer", "text")],
             [("Resume", "file"), ("Availability", "text")],
             [("Why do you want this job?", "long_text")]]
    for i, expect in enumerate(steps):
        assert wait_settled(page)
        fields, _ = read_fields(page, f"p{i}")
        assert [(f.label, f.kind) for f in fields] == expect
        assert all(f.label_source == "label_element" for f in fields)
        assert [f.required for f in fields] == [x[1] != "file" for x in expect]
        assert all(f.sensitivity == Sensitivity.NORMAL for f in fields)
        for e in page.locator("input:visible,textarea:visible").all():
            if e.get_attribute("type") != "file":
                e.fill("a@example.com" if e.get_attribute("type") == "email" else "555-0100")
        page.click("#next")


def test_review_probe_far_right_trap_and_custom_controls(page):
    html = """<label style="position:absolute;left:99999px">Trap <input name=t></label>
      <div role=radiogroup aria-label="Relocate?"><div role=radio tabindex=0 aria-checked=false>Yes</div></div>
      <div role=combobox tabindex=0 aria-label="Country">Select...</div>
      <div role=combobox tabindex=0 aria-label="State">Maryland</div>"""
    page.set_content(html)
    fields, _ = read_fields(page, "p1")
    assert [(f.kind, f.is_empty, f.current_value) for f in fields] == [
        ("unknown", True, ""), ("combobox", True, ""), ("combobox", False, "Maryland")]


@pytest.mark.parametrize("value", ["000 12 3456", "000.12.3456", "000\u201312\u20143456", "000123456"])
def test_every_ssn_shape_in_a_value_makes_the_field_private(page, seen, value):
    fields, _ = read(page, f"<label>Reference<input value='{value}'></label>")
    assert fields[0].sensitivity == Sensitivity.USER_ENTERS and fields[0].current_value is None
    assert not any(value in s or SSN in s for s in seen)


def test_split_boxes_are_private(page, seen):
    a, b, c = SSN.split("-")
    fields, _ = read(page, f"<input value={a}><input value={b}><input value={c}>")
    assert [f.sensitivity for f in fields] == [Sensitivity.USER_ENTERS] * 3


def test_other_numbers_are_still_read(page):
    values = ["5550100123", "98101-1234", "2026-12-30", "A1234567890"]
    fields, _ = read(page, "".join(f"<label>Ref {i}<input value='{v}'></label>" for i, v in enumerate(values))
                     + "<label>ZIP code<input value=981011234></label>")
    assert [f.current_value for f in fields] == values + ["981011234"]


def test_styled_and_scrolled_controls_are_still_read(page):
    fields, _ = read(page, """
      <style>.sr{position:absolute;clip:rect(1px,1px,1px,1px)} .z{position:absolute;z-index:-1;opacity:0}</style>
      <fieldset><legend>Yes</legend><label><input type=radio name=r class=sr>One</label></fieldset>
      <div><label for=c>Agree</label><input type=checkbox id=c class=z></div>
      <div><label for=f>Resume</label><input type=file id=f style="filter:opacity(0)"></div>
      <div style="width:200px;overflow:auto;white-space:nowrap"><span style="display:inline-block;width:3000px"></span>
        <label>Side<input></label></div>
      <label>Round<input style="clip-path:inset(0 round 4px)"></label>
      <div style=height:3000px></div><label>Below<input></label>""")
    assert labels(fields) == ["Yes", "Agree", "Resume", "Side", "Round", "Below"]


def test_help_that_only_disclaims_does_not_block(page):
    fields, _ = read(page, "<label>Referral<input aria-describedby=d></label>"
                     "<p id=d>We will never ask for your Social Security number.</p>"
                     "<label>Code<input aria-describedby=e></label><p id=e>We never ask twice, enter your SSN.</p>")
    assert [f.sensitivity for f in fields] == [Sensitivity.NORMAL, Sensitivity.USER_ENTERS]


def test_invalid_field_description_does_not_echo_the_value(page, seen):
    fields, _ = read(page, "<label>Passport<input value=hunter2x aria-invalid=true aria-describedby=d></label>"
                     "<p id=d>hunter2x is wrong</p>")
    assert not any("hunter2x is" in s for s in seen)
