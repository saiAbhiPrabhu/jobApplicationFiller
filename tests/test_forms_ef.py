import json
import urllib.request
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

from practice_forms.server import start_servers

FORMS = Path(__file__).resolve().parent.parent / "practice_forms"
SSN = "000-12-3456"


def expected(letter):
    return json.loads((FORMS / letter / "expected.json").read_text())


@pytest.fixture(scope="module")
def srv():
    s = start_servers(18775, 18776)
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
    pg = browser.new_page()
    yield pg
    pg.close()


def submissions(srv):
    return json.loads(urllib.request.urlopen(srv.url + "/submissions").read())


def nxt(page):
    page.get_by_role("button", name="Next").click()


# ---- Form E ----

def e_to_step(page, n):
    a = expected("e")["answers"]
    page.get_by_label("First name").fill(a["first_name"])
    page.get_by_label("Last name").fill(a["last_name"])
    page.get_by_label("Email").fill(a["email"])
    page.get_by_label("ZIP+4 postal code").fill(a["zip"])
    if n == 1:
        return
    nxt(page)
    expect(page.get_by_text("Step 2 of 5")).to_be_visible()
    if n == 2:
        return
    page.get_by_label("Social Security number", exact=True).fill(a["ssn"])
    nxt(page)
    expect(page.get_by_text("Step 3 of 5")).to_be_visible()
    for lab in ["Gender", "Race or ethnicity", "Veteran status", "Disability status"]:
        page.get_by_label(lab).select_option(label=a[{"Gender": "gender", "Race or ethnicity": "race",
                                                      "Veteran status": "veteran", "Disability status": "disability"}[lab]])
    page.get_by_label("Date of birth").fill(a["dob"])
    page.get_by_label("Expected salary").fill(a["salary"])
    page.get_by_label("Have you ever been convicted of a crime?").select_option(label=a["criminal"])
    nxt(page)
    expect(page.get_by_text("Step 4 of 5")).to_be_visible()
    page.get_by_label("I certify the legal statement above").check()
    page.get_by_label("Electronic signature").fill(a["signature"])
    page.get_by_label("Signature date").fill(a["sign_date"])
    nxt(page)
    expect(page.get_by_text("Step 5 of 5")).to_be_visible()


def test_form_e_submits_expected(page, srv):
    page.goto(srv.url + "/e/")
    e_to_step(page, 5)
    # full number in the normal page and in the inner scroll area, below its visible part
    expect(page.locator("#review dd", has_text=SSN)).to_be_visible()
    expect(page.get_by_text("20001-1234")).to_be_visible()
    box = page.locator("#details")
    assert box.evaluate("e => e.scrollHeight > e.clientHeight")
    line = box.get_by_text("Social Security number on file: " + SSN)
    assert line.evaluate("(e, b) => e.getBoundingClientRect().top >= b.getBoundingClientRect().bottom", box.element_handle())
    page.get_by_role("button", name="Submit").click()
    expect(page.get_by_text("Confirmation number: 100001")).to_be_visible()
    assert submissions(srv) == [expected("e")["submission"]]
    assert SSN not in page.locator("body").inner_text()


def test_form_e_ssn_boxes(page, srv):
    page.goto(srv.url + "/e/")
    e_to_step(page, 2)
    single = page.get_by_label("Social Security number", exact=True)
    assert single.get_attribute("type") == "text"
    group = page.get_by_role("group", name="Alternate Social Security number (optional)")
    assert group.locator("input").count() == 3
    assert [i.get_attribute("maxlength") for i in group.locator("input").all()] == ["3", "2", "4"]


def test_form_e_ssn_error_repeats_value(page, srv):
    page.goto(srv.url + "/e/")
    e_to_step(page, 2)
    single = page.get_by_label("Social Security number", exact=True)
    single.fill("12-34")
    nxt(page)
    msg = '"12-34" is not a valid Social Security number.'
    expect(page.get_by_text(msg)).to_be_visible()
    expect(single).to_have_accessible_description(msg)
    expect(page.get_by_text("Step 2 of 5")).to_be_visible()


def test_form_e_partial_alternate_number_refused(page, srv):
    page.goto(srv.url + "/e/")
    e_to_step(page, 2)
    page.get_by_label("Social Security number", exact=True).fill(SSN)
    page.get_by_label("Part 1, 3 digits").fill("000")
    nxt(page)
    expect(page.get_by_text("The alternate number must be 3, 2 and 4 digits.")).to_be_visible()
    expect(page.get_by_text("Step 2 of 5")).to_be_visible()


def test_form_e_bad_zip_and_blank_step(page, srv):
    page.goto(srv.url + "/e/")
    nxt(page)
    expect(page.get_by_text("First name is required.")).to_be_visible()
    page.get_by_label("First name").fill("Maya")
    page.get_by_label("Last name").fill("Testerson")
    page.get_by_label("Email").fill("maya.testerson@example.com")
    page.get_by_label("ZIP+4 postal code").fill("123-45-6789")
    nxt(page)
    expect(page.get_by_text("ZIP+4 postal code must look like 12345-6789.")).to_be_visible()
    expect(page.get_by_text("Step 1 of 5")).to_be_visible()
    assert submissions(srv) == []


def test_form_e_decline_options_and_legal_scroll(page, srv):
    page.goto(srv.url + "/e/")
    e_to_step(page, 5)
    page.get_by_role("button", name="Back").click()
    page.get_by_role("button", name="Back").click()
    for lab in ["Gender", "Race or ethnicity", "Veteran status", "Disability status",
                "Have you ever been convicted of a crime?"]:
        assert "Decline to answer" in page.get_by_label(lab).locator("option").all_inner_texts()
    page.get_by_role("button", name="Next").click()
    box = page.locator("#legal")
    assert box.evaluate("e => e.scrollHeight > e.clientHeight")


# ---- Form F ----

def f_fill(page, tmp_path, through=4):
    a = expected("f")["answers"]
    page.get_by_label("First name").fill(a["first_name"])
    page.get_by_label("Last name").fill(a["last_name"])
    page.locator("#email").fill(a["email"])
    page.get_by_label("Preferred name").fill(a["nickname"])
    nxt(page)
    expect(page.get_by_text("Step 2 of 4")).to_be_visible()
    if through == 2:
        return
    page.get_by_label("Phone").fill(a["phone"])
    emp = page.get_by_label("Current employer")
    emp.fill(a["employer"])
    emp.blur()
    expect(emp).to_have_value("")
    emp.fill(a["employer"])
    emp.blur()
    page.wait_for_timeout(600)
    expect(emp).to_have_value(a["employer"])
    nxt(page)
    expect(page.get_by_text("Step 3 of 4")).to_be_visible()
    f_step3(page, tmp_path)
    expect(page.locator("#upload_status")).to_have_text("resume.pdf")
    nxt(page)
    expect(page.get_by_text("Step 4 of 4")).to_be_visible()
    page.get_by_label("Why do you want this job?").fill(a["why"])


def f_step3(page, tmp_path):
    a = expected("f")["answers"]
    f = tmp_path / a["resume"]
    f.write_bytes(b"%PDF-1.4 fake")
    page.get_by_label("Resume").set_input_files(str(f))
    page.get_by_label("Availability").fill(a["availability"])


def test_form_f_submits_expected(page, srv, tmp_path):
    page.goto(srv.url + "/f/")
    f_fill(page, tmp_path)
    expect(page.get_by_text("Step 4 of 4")).to_be_visible()
    page.get_by_role("button", name="Submit").click()
    expect(page.get_by_text("Confirmation number: 100001")).to_be_visible()
    assert submissions(srv) == [expected("f")["submission"]]


def test_form_f_slow_save(page, srv):
    page.goto(srv.url + "/f/")
    page.get_by_label("Preferred name").fill("May")
    page.get_by_label("Preferred name").blur()
    s = page.locator("#saving")
    expect(s).to_have_text("Saving...")
    expect(s).to_have_attribute("aria-busy", "true")
    page.wait_for_timeout(1000)
    expect(s).to_have_attribute("aria-busy", "true")
    expect(s).to_have_attribute("aria-busy", "false", timeout=2000)


def test_form_f_lost_value_only_first_time(page, srv, tmp_path):
    page.goto(srv.url + "/f/")
    f_fill(page, tmp_path, through=2)
    emp = page.get_by_label("Current employer")
    emp.fill("Sample Widgets Inc")
    emp.blur()
    expect(emp).to_have_value("Sample Widgets Inc")  # still there right after blur
    expect(emp).to_have_value("", timeout=1000)
    emp.fill("Sample Widgets Inc")
    emp.blur()
    page.wait_for_timeout(700)
    expect(emp).to_have_value("Sample Widgets Inc")


def go_step3(page, tmp_path):
    f_fill(page, tmp_path, through=2)
    page.get_by_label("Phone").fill("(301) 555-0142")
    emp = page.get_by_label("Current employer")
    emp.fill("x"); emp.blur(); page.wait_for_timeout(500)
    emp.fill("Sample Widgets Inc")
    nxt(page)
    expect(page.get_by_text("Step 3 of 4")).to_be_visible()


def test_upload_shows_progress_then_name(page, srv, tmp_path):
    page.goto(srv.url + "/f/")
    go_step3(page, tmp_path)
    f_step3(page, tmp_path)
    st = page.locator("#upload_status")
    expect(st).to_have_text("Uploading...", timeout=300)
    expect(st).to_have_text("resume.pdf")


def test_fault_upload_fail(page, srv, tmp_path):
    page.goto(srv.url + "/f/?fault=upload_fail")
    go_step3(page, tmp_path)
    f_step3(page, tmp_path)
    st = page.locator("#upload_status")
    expect(st).to_have_text("Uploading...", timeout=300)
    expect(st).to_have_text("Upload failed. Please try again.")
    assert "resume.pdf" not in page.locator("main").inner_text()


def test_fault_session_expired(page, srv, tmp_path):
    page.goto(srv.url + "/f/?fault=session_expired")
    go_step3(page, tmp_path)
    f_step3(page, tmp_path)
    nxt(page)
    expect(page.get_by_role("heading", name="Your session has expired, please sign in")).to_be_visible()
    si = page.locator("#signin")
    expect(si.get_by_label("Email")).to_be_visible()
    expect(si.get_by_label("Password")).to_be_visible()
    expect(page.locator("#f")).to_be_hidden()
    si.get_by_label("Email").fill("maya.testerson@example.com")
    si.get_by_label("Password").fill("not-a-real-password")
    page.get_by_role("button", name="Sign in").click()
    expect(page.get_by_text("Step 3 of 4")).to_be_visible()
    expect(page.get_by_label("Availability")).to_have_value("")
    expect(page.locator("#upload_status")).to_have_text("")
    assert submissions(srv) == []
    # the user can redo step 3 and finish
    f_step3(page, tmp_path)
    expect(page.locator("#upload_status")).to_have_text("resume.pdf")
    nxt(page)
    expect(page.get_by_text("Step 4 of 4")).to_be_visible()
    page.get_by_label("Why do you want this job?").fill("I like fixing things.")
    page.get_by_role("button", name="Submit").click()
    expect(page.get_by_text("Confirmation number: 100001")).to_be_visible()
    assert submissions(srv) == [expected("f")["submission"]]


def test_fault_no_confirmation(page, srv, tmp_path):
    page.goto(srv.url + "/f/?fault=no_confirmation")
    f_fill(page, tmp_path)
    before = page.locator("body").inner_text()
    page.get_by_role("button", name="Submit").click()
    page.wait_for_timeout(500)
    assert len(submissions(srv)) == 1
    assert page.locator("body").inner_text() == before
    expect(page.get_by_role("button", name="Submit")).to_be_visible()
    expect(page.locator("#status")).to_have_text("")


def test_fault_next_stuck(page, srv, tmp_path):
    page.goto(srv.url + "/f/?fault=next_stuck")
    f_fill(page, tmp_path, through=2)
    page.get_by_label("Phone").fill("(301) 555-0142")
    page.get_by_label("Current employer").fill("Sample Widgets Inc")
    nxt(page)
    page.wait_for_timeout(500)
    expect(page.get_by_text("Step 2 of 4")).to_be_visible()
    expect(page.locator("#status")).to_have_text("")
    assert page.locator("[aria-invalid]").count() == 0


def test_fault_server_error_text(page, srv, tmp_path):
    page.goto(srv.url + "/f/?fault=server_error_text")
    f_fill(page, tmp_path, through=2)
    page.get_by_label("Phone").fill("(301) 555-0142")
    page.get_by_label("Current employer").fill("Sample Widgets Inc")
    nxt(page)
    expect(page.get_by_role("alert").filter(has_text="The phone number needs an area code.")).to_be_visible()
    expect(page.get_by_text("Step 2 of 4")).to_be_visible()


def test_form_f_blank_step_does_not_advance(page, srv):
    page.goto(srv.url + "/f/")
    nxt(page)
    expect(page.get_by_text("First name is required.")).to_be_visible()
    expect(page.get_by_text("Step 1 of 4")).to_be_visible()
    assert submissions(srv) == []
