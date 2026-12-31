import json
import urllib.error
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
    s = start_servers(18765, 18766)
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


def fill_a(page, tmp_path):
    a = expected("a")["answers"]
    page.get_by_label("First name").fill(a["first_name"])
    page.get_by_label("Last name").fill(a["last_name"])
    page.get_by_label("Email").fill(a["email"])
    page.get_by_label("Phone").fill(a["phone"])
    page.get_by_label("Phone").blur()
    page.get_by_label("Country").select_option(label=a["country"])
    page.get_by_label(a["work_auth"]).check()
    page.get_by_label("I agree to the privacy policy").check()
    f = tmp_path / a["resume"]
    f.write_bytes(b"%PDF-1.4 fake")
    page.get_by_label("Resume").set_input_files(str(f))
    expect(page.get_by_text("Selected file: " + a["resume"])).to_be_visible()


def fill_b(page):
    b = expected("b")["answers"]
    nxt = page.get_by_role("button", name="Next")
    for i, (heading, labels) in enumerate([
        ("Contact", ["First name", "Last name", "Email", "Phone"]),
        ("Work history", ["Employer", "Job title"]),
        ("Education", ["School", "Degree"]),
    ]):
        expect(page.get_by_text(f"Step {i + 1} of 5")).to_be_visible()
        expect(page.get_by_role("heading", name=heading)).to_be_visible()
        for lab in labels:
            page.get_by_label(lab).fill(b[lab.lower().replace(" ", "_")])
        nxt.click()
    expect(page.get_by_text("Step 4 of 5")).to_be_visible()
    page.get_by_label("Why do you want this job?").fill(b["why"])
    page.get_by_label("Are you authorized to work here?").select_option(label=b["work_auth"])
    nxt.click()
    expect(page.get_by_text("Step 5 of 5")).to_be_visible()
    expect(page.get_by_text(b["email"])).to_be_visible()


def test_form_a_submits_expected(page, srv, tmp_path):
    page.goto(srv.url + "/a/")
    expect(page.get_by_role("heading", level=1)).to_contain_text("Example Corp")
    fill_a(page, tmp_path)
    expect(page.get_by_label("Phone")).to_have_value("(301) 555-0142")
    page.get_by_role("button", name="Submit").click()
    expect(page.get_by_text("Confirmation number:")).to_be_visible()
    subs = submissions(srv)
    assert subs == [expected("a")["submission"]]
    assert page.locator("#number").inner_text() == "100001"


def test_form_a_blank_required_shows_errors(page, srv):
    page.goto(srv.url + "/a/")
    page.get_by_role("button", name="Submit").click()
    for lab in ["First name", "Last name", "Email", "Phone", "Country"]:
        el = page.get_by_label(lab)
        expect(el).to_have_attribute("aria-invalid", "true")
        expect(page.get_by_text(f"{lab} is required.")).to_be_visible()
        expect(el).to_have_accessible_description(f"{lab} is required.")
    assert submissions(srv) == []


def test_form_b_submits_expected(page, srv):
    page.goto(srv.url + "/b/")
    fill_b(page)
    page.get_by_role("button", name="Submit").click()
    expect(page.get_by_text("Confirmation number:")).to_be_visible()
    assert submissions(srv) == [expected("b")["submission"]]
    assert page.url == srv.url + "/b/"


def test_form_b_blank_step_does_not_advance(page, srv):
    page.goto(srv.url + "/b/")
    page.get_by_role("button", name="Next").click()
    expect(page.get_by_text("Step 1 of 5")).to_be_visible()
    expect(page.get_by_label("First name")).to_have_attribute("aria-invalid", "true")
    expect(page.get_by_text("First name is required.")).to_be_visible()
    assert submissions(srv) == []


def test_form_b_polls_constantly(page, srv):
    hits = []
    page.on("request", lambda r: hits.append(r.url) if r.url.endswith("/b/poll") else None)
    page.goto(srv.url + "/b/")
    page.wait_for_timeout(1500)
    assert len(hits) >= 3


def test_fault_no_confirmation(page, srv, tmp_path):
    page.goto(srv.url + "/a/?fault=no_confirmation")
    fill_a(page, tmp_path)
    page.get_by_role("button", name="Submit").click()
    expect(page.get_by_text("no confirmation was returned")).to_be_visible()
    assert len(submissions(srv)) == 1


def test_fault_session_expired(page, srv, tmp_path):
    page.goto(srv.url + "/a/?fault=session_expired")
    fill_a(page, tmp_path)
    page.get_by_role("button", name="Submit").click()
    expect(page.get_by_text("session expired")).to_be_visible()
    assert submissions(srv) == []


def test_fault_slow(page, srv, tmp_path):
    page.goto(srv.url + "/a/?fault=slow")
    fill_a(page, tmp_path)
    page.get_by_role("button", name="Submit").click()
    expect(page.get_by_text("Confirmation number:")).to_be_hidden(timeout=1000)
    expect(page.get_by_text("Confirmation number:")).to_be_visible(timeout=5000)


def post_file(url):
    body = (b"--X\r\nContent-Disposition: form-data; name=\"file\"; filename=\"r.pdf\"\r\n"
            b"Content-Type: application/pdf\r\n\r\nabc\r\n--X--\r\n")
    req = urllib.request.Request(url, body, {"Content-Type": "multipart/form-data; boundary=X"})
    return urllib.request.urlopen(req)


def test_upload_ok_and_upload_fail(srv):
    assert json.loads(post_file(srv.url + "/a/upload").read()) == {"name": "r.pdf"}
    with pytest.raises(urllib.error.HTTPError) as e:
        post_file(srv.url + "/a/upload?fault=upload_fail")
    assert e.value.code == 500


def test_second_origin_serves_same_forms(srv):
    assert b"Example Corp" in urllib.request.urlopen(srv.second_url + "/a/").read()


@pytest.mark.parametrize("path", ["/a/../server.py", "/a/%2e%2e/server.py", "/a/..%2fserver.py",
                                  "/a/%2e%2e%2fserver.py", "/../server.py", "/a/../b/index.html"])
def test_path_traversal_refused(srv, path):
    import socket
    s = socket.create_connection(("127.0.0.1", 18765))
    s.sendall(f"GET {path} HTTP/1.0\r\n\r\n".encode())
    data = s.recv(65536)
    s.close()
    assert b" 404 " in data.split(b"\r\n")[0]
    assert b"start_servers" not in data
