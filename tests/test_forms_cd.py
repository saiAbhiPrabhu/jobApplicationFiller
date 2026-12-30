import json
import time
import urllib.request
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

from practice_forms.server import start_servers

FORMS = Path(__file__).resolve().parent.parent / "practice_forms"


def expected(letter):
    return json.loads((FORMS / letter / "expected.json").read_text())


@pytest.fixture(scope="module")
def srv():
    s = start_servers(8795, 8796)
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


def pdf(tmp_path):
    f = tmp_path / "resume.pdf"
    f.write_bytes(b"%PDF-1.4 fake")
    return str(f)


# ---- Form C ----

def test_form_c_submits_expected(page, srv, tmp_path):
    a = expected("c")["answers"]
    page.goto(srv.url + "/c/")
    page.get_by_label("Resume").set_input_files(pdf(tmp_path))
    # the parse overwrites the profile values late; wait for it, then correct them
    expect(page.get_by_label("First name")).to_have_value("Mya", timeout=3000)
    page.get_by_label("First name").fill(a["first_name"])
    page.get_by_label("Last name").fill(a["last_name"])
    page.get_by_label("Email").fill(a["email"])
    expect(page.get_by_label("Employer 1")).to_have_count(0)
    page.get_by_label("Yes").check()
    for i, job in enumerate(a["jobs"]):
        if i:
            page.get_by_role("button", name="Add another job").click()
        page.get_by_label(f"Employer {i + 1}").fill(job["employer"])
        page.get_by_label(f"Job title {i + 1}").fill(job["title"])
    expect(page.get_by_label("Referrer name")).to_have_count(0)
    page.get_by_label("How did you hear about us?").select_option(label=a["source"])
    page.get_by_label("Referrer name").fill(a["referrer"])
    page.get_by_role("button", name="Submit").click()
    expect(page.get_by_text("Confirmation number:")).to_be_visible()
    assert submissions(srv) == [expected("c")["submission"]]


def test_form_c_resume_overwrites_late(page, srv, tmp_path):
    page.goto(srv.url + "/c/")
    page.get_by_label("First name").fill("Maya")
    page.get_by_label("Email").fill("maya.testerson@example.com")
    page.get_by_label("Resume").set_input_files(pdf(tmp_path))
    time.sleep(0.5)
    expect(page.get_by_label("First name")).to_have_value("Maya")
    expect(page.get_by_label("First name")).to_have_value("Mya", timeout=3000)
    expect(page.get_by_label("Email")).to_have_value("maya.testerson@example.org")


def test_form_c_add_job_is_delayed(page, srv):
    page.goto(srv.url + "/c/")
    page.get_by_label("Yes").check()
    page.get_by_role("button", name="Add another job").click()
    time.sleep(0.4)
    assert page.get_by_label("Employer 2").count() == 0
    expect(page.get_by_label("Employer 2")).to_be_visible(timeout=3000)


def test_form_c_blank_validates_on_blur(page, srv):
    page.goto(srv.url + "/c/")
    el = page.get_by_label("First name")
    el.focus()
    el.blur()
    expect(el).to_have_attribute("aria-invalid", "true")
    expect(page.get_by_text("First name is required.")).to_be_visible()
    page.get_by_role("button", name="Submit").click()
    expect(page.get_by_text("Email is required.")).to_be_visible()
    assert submissions(srv) == []


# ---- Form D ----

def fill_d(page, tmp_path, summary=None):
    a = expected("d")["answers"]
    page.locator("input[name=field1]").fill(a["field1"])
    page.get_by_placeholder("Phone number").fill(a["phone"])
    page.locator("input[name=email]").fill(a["email"])
    page.get_by_role("combobox").fill(a["city"])
    page.get_by_role("option", name=a["city"]).click()
    page.get_by_placeholder("MM/DD/YYYY").fill(a["start_date"])
    page.get_by_text(a["schedule"]).click()
    page.locator("#summary").fill(summary or a["summary"])
    page.locator("#file").set_input_files(pdf(tmp_path))


def test_form_d_submits_expected(page, srv, tmp_path):
    page.goto(srv.url + "/d/")
    fill_d(page, tmp_path)
    expect(page.locator("#file_name")).to_have_text("resume.pdf")
    page.get_by_role("button", name="Send").click()
    expect(page.get_by_text("Confirmation number:")).to_be_visible()
    assert submissions(srv) == [expected("d")["submission"]]


def test_form_d_poor_markup(page, srv):
    page.goto(srv.url + "/d/")
    assert page.get_by_label("Phone number").count() == 0  # placeholder is not a label
    assert page.locator("input[name=field1]").evaluate(
        "e => !e.labels.length && !e.placeholder && !e.getAttribute('aria-label') && !e.getAttribute('aria-labelledby')")
    assert page.locator("#summary").get_attribute("maxlength") is None
    assert page.locator("input[type=radio]").first.is_hidden()
    assert page.locator("#file").is_hidden()


def test_form_d_combobox_delayed_filtered_and_lost_on_blur(page, srv):
    page.goto(srv.url + "/d/")
    cb = page.get_by_role("combobox")
    cb.fill("City 04")
    time.sleep(0.3)
    assert page.get_by_role("option").count() == 0
    expect(page.get_by_role("option").first).to_be_visible(timeout=3000)
    assert page.get_by_role("option").count() == 10  # City 040..049
    cb.fill("City 5")
    expect(page.get_by_role("option")).to_have_count(1, timeout=3000)  # City 500 only
    cb.blur()
    expect(cb).to_have_value("")
    cb.fill("City")
    expect(page.get_by_role("option")).to_have_count(500, timeout=3000)


def test_form_d_text_cut_at_40(page, srv):
    page.goto(srv.url + "/d/")
    page.locator("#summary").fill("x" * 60)
    expect(page.locator("#summary")).to_have_value("x" * 40)


def test_form_d_errors_have_no_aria(page, srv):
    page.goto(srv.url + "/d/")
    page.get_by_role("button", name="Send").click()
    errs = page.locator(".err[data-for]")
    for i in range(4):
        expect(errs.nth(i)).to_have_text("Required")
    assert page.locator("[aria-invalid], [aria-describedby], [aria-errormessage], [role=alert], [aria-live]").count() == 0
    assert submissions(srv) == []
