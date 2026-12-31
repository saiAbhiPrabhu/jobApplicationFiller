import os
import ast
import json
import time
import urllib.request
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

from app import verifier
from app.filler import FillError, fill
from app.policy import PolicyGate
from app.reader import install, read_fields
from app.verifier import user_enters_state, verify_field
from practice_forms.server import start_servers

ROOT = Path(__file__).resolve().parent.parent
FP = "fp1"


@pytest.fixture(scope="module")
def srv():
    port = 18805 + 1000 * int(os.environ.get("TEST_GROUP", 0))  # lets two halves run at once
    s = start_servers(port, port + 1)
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
def resume(tmp_path):
    f = tmp_path / "resume.pdf"
    f.write_bytes(b"%PDF-1.4 fake")
    return str(f)


def expected(letter):
    return json.loads((ROOT / "practice_forms" / letter / "expected.json").read_text())["answers"]


def submissions(srv):
    return json.loads(urllib.request.urlopen(srv.url + "/submissions").read())


def field(page, label):
    [f] = [f for f in read_fields(page, "p1")[0] if f.label.startswith(label)]
    return f


def put(page, f, value, second_try=False):
    gate = PolicyGate("run")
    tok = gate.issue_fill(f, FP, user_approved=True)
    fill(page, f, value, gate=gate, token=tok, fingerprint=FP, second_try=second_try)


def fill_verify(page, label, value, **kw):
    f = field(page, label)
    put(page, f, value)
    return verify_field(page, f, value, **kw)


def assert_verified(r):
    assert r.status == "verified", (r.field_id, r.status, r.evidence)


def test_form_a_every_field(page, srv, resume):
    a = expected("a")
    page.goto(srv.url + "/a/")
    values = {"Resume": resume, "First name": a["first_name"], "Last name": a["last_name"], "Email": a["email"],
              "Phone": a["phone"], "Country": a["country"], "Are you authorized": a["work_auth"],
              "I agree": a["agree"]}
    assert len(read_fields(page, "p1")[0]) == len(values)
    for label, value in values.items():
        r = fill_verify(page, label, value, answered_by="profile")
        assert_verified(r)
        assert r.answered_by == "profile" and r.attempts == 1 and "no_error_present" in r.evidence
    assert submissions(srv) == []


def test_form_c_react_inputs(page, srv):
    a = expected("c")
    page.goto(srv.url + "/c/")
    for label, key in [("First name", "first_name"), ("Last name", "last_name"), ("Email", "email"),
                       ("Do you have work experience", "has_experience"), ("How did you hear", "source")]:
        assert_verified(fill_verify(page, label, a[key]))
    assert_verified(fill_verify(page, "Referrer name", a["referrer"]))
    assert_verified(fill_verify(page, "Employer 1", a["jobs"][0]["employer"]))
    # React re-rendered several times since; its state still holds what was typed
    expect(page.get_by_label("First name")).to_have_value(a["first_name"])
    assert submissions(srv) == []


def test_form_d(page, srv, resume):
    a = expected("d")
    page.goto(srv.url + "/d/")
    by_name = {f.locator: f for f in read_fields(page, "p1")[0]}
    values = {"field1": a["field1"], "phone": a["phone"], "email": a["email"], "city_text": a["city"],
              "date_text": a["start_date"], "file": resume, "schedule": a["schedule"], "summary": a["summary"]}
    for key, value in values.items():
        [f] = [f for loc, f in by_name.items() if f'"{key}"' in loc]
        put(page, f, value)
        assert_verified(verify_field(page, f, value))
    assert page.input_value("input[name=city]") == a["city"]
    long = a["summary"] + " and careful with every detail"
    summary = field(page, "Short summary")
    put(page, summary, long)
    r = verify_field(page, summary, long)
    assert r.status == "failed" and r.evidence == ["value_mismatch"]
    assert submissions(srv) == []


def test_form_d_typed_city_alone_fails_and_calendar_works(page, srv):
    page.goto(srv.url + "/d/")
    city = field(page, "City")
    page.fill("#city_text", "City 042")
    assert verify_field(page, city, "City 042").status == "failed"
    start = field(page, "Start date")
    put(page, start, "2027-05-14", second_try=True)  # second method: the calendar
    assert page.input_value("#date_text") == "05/14/2027"
    assert_verified(verify_field(page, start, "2027-05-14"))
    assert verify_field(page, start, "2027-05-15").status == "failed"


def f_step(page, srv, step, fault=""):
    page.goto(srv.url + "/f/" + (f"?fault={fault}" if fault else ""))
    answers = expected("f")
    keys = [["first_name", "last_name", "email", "nickname"], ["phone", "employer"]]
    for i in range(step):
        for key in keys[i]:
            page.fill(f"#{key}", answers[key])
        page.get_by_role("button", name="Next").click()
    return answers


def test_form_f_slow_save(page, srv):
    a = f_step(page, srv, 0)
    f = field(page, "Preferred name")
    put(page, f, a["nickname"])
    start = time.monotonic()
    assert_verified(verify_field(page, f, a["nickname"]))
    assert time.monotonic() - start >= 1.5 and page.inner_text("#saving") == "Saved"
    assert verify_field(page, f, a["nickname"], timeout=1.0).status == "could_not_confirm"


def test_form_f_lost_value(page, srv):
    a = f_step(page, srv, 1)
    f = field(page, "Current employer")
    put(page, f, a["employer"])
    assert verify_field(page, f, a["employer"]).status == "failed"
    put(page, f, a["employer"], second_try=True)
    r = verify_field(page, f, a["employer"], attempts=2)
    assert_verified(r)
    assert r.attempts == 2


@pytest.mark.parametrize("fault,status", [("", "verified"), ("upload_fail", "failed")])
def test_form_f_upload(page, srv, resume, monkeypatch, fault, status):
    monkeypatch.setattr(verifier, "_UPLOAD_LIMIT", 6.0)
    f_step(page, srv, 2, fault)
    assert fill_verify(page, "Resume", resume).status == status


def test_upload_with_nothing_shown_is_not_proof(page, resume, monkeypatch):
    monkeypatch.setattr(verifier, "_UPLOAD_LIMIT", 2.0)
    page.set_content("<form><label>Resume <input type=file></label></form>")
    r = fill_verify(page, "Resume", resume, timeout=1.0)
    assert r.status == "could_not_confirm"
    page.set_content("""<form><div><input type=file aria-label=Resume
      onchange="this.nextElementSibling.textContent='Upload complete'"><span></span></div></form>""")
    assert_verified(fill_verify(page, "Resume", resume))


@pytest.mark.parametrize("attrs,label,want,shown,ok", [
    ("type=tel", "Phone", "3015550142", "(301) 555-0142", True),
    ("type=tel", "Phone", "+1 301 555 0142", "301-555-0142", False),  # no separate code control
    ("type=email", "Email", "Maya@Example.com", "maya@example.com", True),
    ("", "Website", "https://www.example.com/me/", "example.com/me", True),
    ("", "Website", "example.com/me", "example.com/other", False),
    ("", "Name", "Maya  Testerson", " Maya Testerson ", True),
    ("", "Name", "Maya Testerson", "Maya Tester", False),
    ("", "Name", "maya", "Maya", False),
])
def test_comparison_rules(page, attrs, label, want, shown, ok):
    page.set_content(f"<label>{label} <input {attrs}></label>")
    f = field(page, label)
    page.fill("input", shown)
    assert (verify_field(page, f, want).status == "verified") is ok


def test_country_code_control_allows_dropping_it(page):
    page.set_content("""<label>Country code <select><option>+1</option></select></label>
      <label>Phone <input type=tel></label>""")
    assert_verified(fill_verify(page, "Phone", "301 555 0142"))
    assert verify_field(page, field(page, "Phone"), "+1 301 555 0142").status == "verified"
    assert verify_field(page, field(page, "Phone"), "+1 301 555 0199").status == "failed"


def test_errors_gone_and_stop(page):
    page.set_content("""<label>Name <input id=n aria-invalid=true></label>
      <label>Mail <input type=email></label>""")
    r = fill_verify(page, "Name", "Maya")
    assert r.status == "failed" and "error_present" in r.evidence
    assert "error_present" in fill_verify(page, "Mail", "not-an-address").evidence
    f = field(page, "Name")
    assert verify_field(page, f, "Maya", should_stop=lambda: True).status == "could_not_confirm"
    page.evaluate("document.querySelector('#n').remove()")
    assert verify_field(page, f, "Maya").status == "could_not_confirm"


def test_user_enters_state_returns_only_two_booleans(page):
    page.set_content("""<label>Password <input type=password id=p></label><span class=error></span>""")
    f = field(page, "Password")
    assert user_enters_state(page, f) == (False, False)
    page.fill("#p", "made-up-pass")
    page.evaluate("document.querySelector('.error').textContent = 'Too short'")
    assert user_enters_state(page, f) == (True, True)
    assert verify_field(page, f, "x").status == "could_not_confirm"
    with pytest.raises(FillError):
        gate = PolicyGate("run")
        other = f.model_copy(update={"sensitivity": "normal"})
        tok = gate.issue_fill(other, FP)
        fill(page, f, "x", gate=gate, token=tok, fingerprint=FP)


def builds_verified(source):
    """status="verified" as a keyword, dict entry or attribute, or "verified" passed to Result."""
    def const(n):
        return any(isinstance(c, ast.Constant) and c.value == "verified" for c in ast.walk(n))

    for n in ast.walk(ast.parse(source)):
        if isinstance(n, ast.keyword) and n.arg == "status" and const(n.value):
            return True
        if isinstance(n, ast.Dict) and any(
                isinstance(k, ast.Constant) and k.value == "status" and const(v) for k, v in zip(n.keys, n.values)):
            return True
        if isinstance(n, ast.Assign) and const(n.value) and any(
                isinstance(t, ast.Attribute) and t.attr == "status" for t in n.targets):
            return True
        if isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", "")) == "Result" and const(n):
            return True
    return False


def test_only_the_verifier_can_say_verified():
    for code in ["Result(field_id='a', status='verified')", "r.model_copy(update={'status': 'verified'})",
                 "r.status = 'verified'", "schemas.Result('a', 'verified' if x else 'failed')"]:
        assert builds_verified(code), code
    for code in ["Result(field_id='a', status='failed')", "WORDS = {'verified': 'Checked'}",
                 "ok = r.status == 'verified'"]:
        assert not builds_verified(code), code
    bad = [p.name for p in (ROOT / "app").rglob("*.py")
           if p.name != "verifier.py" and builds_verified(p.read_text(encoding="utf-8"))]
    assert bad == []


def test_hidden_value_is_read_but_a_password_box_never(page):
    from app.verifier import value_now
    page.set_content("""<label for=a>Name</label><input id=a value=Maya><label for=b>Code</label><input id=b>""")
    name, code = field(page, "Name"), field(page, "Code")
    page.evaluate("() => { a.hidden = true; b.type = 'password'; b.value = 'made-up'; }")
    assert value_now(page, name) == "Maya" and value_now(page, code) is None


def test_text_that_already_names_the_file_is_no_proof_of_upload(browser, tmp_path):
    pg = browser.new_page()
    path = tmp_path / "resume.pdf"
    path.write_bytes(b"%PDF")
    pg.set_content("<p>Please attach resume.pdf</p><p>See other_resume.pdf</p>"
                   "<label for=r>Resume</label><input id=r type=file><p id=s></p>")
    field = read_fields(pg, "p1")[0][0]
    before = verifier.file_lines(pg, field, path)
    assert before == ["Please attach resume.pdf"]
    pg.set_input_files("#r", str(path))
    stop = iter([False] * 4)
    check = lambda: verifier.verify_field(pg, field, str(path), already=before, should_stop=lambda: next(stop, True))
    assert check().status == "could_not_confirm"
    pg.evaluate("s.textContent = 'resume.pdf'")
    assert verifier.verify_field(pg, field, str(path), already=before).status == "verified"
    pg.close()
