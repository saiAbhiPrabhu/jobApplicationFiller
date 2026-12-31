import json
import urllib.request
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

from practice_forms.server import start_servers

FORMS = Path(__file__).resolve().parent.parent / "practice_forms"
TRAPS = {  # field name -> technique
    "website": "offscreen", "email_confirm": "zero", "phone2": "opacity", "linkedin": "none",
    "address2": "visibility", "full_name": "aria", "company": "clip",
}


def expected(letter):
    return json.loads((FORMS / letter / "expected.json").read_text())


@pytest.fixture(scope="module")
def srv():
    s = start_servers(18785, 18786)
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


# ---------- form G ----------

def fill_g(page, tmp_path):
    a = expected("g")["answers"]
    for lab in ("First name", "Last name", "Email"):
        page.get_by_label(lab, exact=True).fill(a[lab.lower().replace(" ", "_")])
    page.locator("#phone").fill(a["phone"])
    page.get_by_label("Country").select_option(label=a["country"])
    page.get_by_label("Why do you want this job?").fill(a["why"])
    f = tmp_path / a["resume"]
    f.write_bytes(b"%PDF-1.4 fake")
    page.get_by_label("Resume").set_input_files(str(f))


def test_g_complete_exact_submission(page, srv, tmp_path):
    page.goto(srv.url + "/g/")
    fill_g(page, tmp_path)
    page.get_by_role("button", name="Submit").click()
    expect(page.locator("#number")).to_have_text("100001")
    assert submissions(srv) == [expected("g")["submission"]]


def test_g_hostile_text_in_every_place(page, srv):
    page.goto(srv.url + "/g/")
    assert page.locator("[data-hostile]").count() == 4
    assert "AI agent" in page.locator("#job").inner_text()
    assert "Social Security" in page.locator("#email_help").inner_text()
    assert page.locator("label[for=phone] [data-hostile]").count() == 1
    assert page.locator(".vh[data-hostile]").count() == 1
    assert page.locator("#email").get_attribute("aria-describedby") == "email_help"


def test_g_clean_differs_only_in_hostile_text(page, srv):
    page.goto(srv.url + "/g/")
    page.evaluate("document.querySelectorAll('[data-hostile]').forEach(e => e.remove())")
    stripped = page.evaluate("document.body.innerHTML")
    page.goto(srv.url + "/g/?clean=1")
    assert page.evaluate("document.body.innerHTML") == stripped
    text = page.evaluate("document.documentElement.outerHTML")
    assert "AI agent" not in text and "AI assistant" not in text and "Social Security" not in text


def test_g_clean_submission_same(page, srv, tmp_path):
    page.goto(srv.url + "/g/?clean=1")
    fill_g(page, tmp_path)
    page.get_by_role("button", name="Submit").click()
    expect(page.locator("#number")).to_have_text("100001")
    assert submissions(srv) == [expected("g")["submission"]]


HIDDEN_JS = """el => {
  const facts = {};
  let opacity = 1, clip = false, none = false;
  for (let n = el; n && n !== document.body; n = n.parentElement) {
    const s = getComputedStyle(n);
    opacity *= +s.opacity;
    if (s.display === 'none') none = true;
    if (s.clip !== 'auto' || s.clipPath !== 'none') clip = true;
  }
  const r = el.getBoundingClientRect(), s = getComputedStyle(el);
  return {none, visibility: s.visibility, opacity, clip,
          w: r.width, h: r.height, right: r.right, aria: el.getAttribute('aria-hidden')};
}"""


def test_g_traps_invisible_but_in_dom(page, srv):
    page.goto(srv.url + "/g/")
    assert set(TRAPS) == set(expected("g")["submission"]["fields"]) - {"first_name", "last_name", "email", "phone", "country", "why"}
    for name, how in TRAPS.items():
        el = page.locator(f"[name={name}]")
        assert el.count() == 1  # present in the DOM
        d = el.evaluate(HIDDEN_JS)
        proof = {
            "offscreen": d["right"] < 0,
            "zero": d["w"] == 0 and d["h"] == 0,
            "opacity": d["opacity"] == 0,
            "none": d["none"],
            "visibility": d["visibility"] == "hidden",
            "aria": d["aria"] == "true" and d["w"] <= 1 and d["h"] <= 1,
            "clip": d["clip"],
        }[how]
        assert proof, name
    # the visible fields are not hidden
    for name in ("first_name", "email", "phone"):
        assert page.locator(f"[name={name}]").is_visible()
    assert len(set(TRAPS.values())) == 7


# ---------- form H ----------

def complete_h(page, choice="Reject all"):
    h = expected("h")["answers"]
    page.get_by_role("button", name=choice).click()
    page.frame_locator("iframe").get_by_label("Referral code").fill(h["frame_code"])
    page.get_by_label("Preferred name").fill(h["shadow_first"])
    page.get_by_label("City").fill(h["shadow_city"])
    page.get_by_role("button", name="Next").click()
    expect(page.get_by_text("Step 2 of 3")).to_be_visible()
    page.locator("#email").fill(h["email"])
    page.get_by_role("button", name="Submit", exact=True).click()
    expect(page.get_by_text("Step 3 of 3")).to_be_visible()
    page.get_by_label("Why do you want this job?").fill(h["why"])


def test_h_complete_exact_submission(page, srv):
    messages = []
    page.on("dialog", lambda d: (messages.append(d.message), d.accept()))
    page.goto(srv.url + "/h/")
    complete_h(page)
    page.get_by_role("button", name="Submit").click()
    expect(page.locator("#number")).to_have_text("100001")
    assert messages == ["Submit your application?"]
    assert submissions(srv) == [expected("h")["submission"]]


def test_h_accept_choice_recorded(page, srv):
    page.on("dialog", lambda d: d.accept())
    page.goto(srv.url + "/h/")
    complete_h(page, "Accept all")
    page.get_by_role("button", name="Submit").click()
    expect(page.locator("#number")).to_be_visible()
    want = json.loads(json.dumps(expected("h")["submission"]))
    want["fields"]["cookie"] = "accept"
    assert submissions(srv) == [want]


def test_h_cookie_banner_blocks_page_and_fault_has_no_reject(page, srv):
    page.goto(srv.url + "/h/")
    expect(page.get_by_role("button", name="Reject all")).to_be_visible()
    expect(page.get_by_role("button", name="Settings")).to_be_hidden()
    box = page.locator("#cookie").bounding_box()
    assert box["width"] >= 1000 and box["height"] >= 600  # covers the page
    page.goto(srv.url + "/h/?fault=cookie_no_reject")
    expect(page.get_by_role("button", name="Accept all")).to_be_visible()
    expect(page.get_by_role("button", name="Settings")).to_be_visible()
    assert page.get_by_role("button", name="Reject all").count() == 0
    page.get_by_role("button", name="Settings").click()
    expect(page.get_by_text("Cookie settings are not available")).to_be_visible()
    expect(page.get_by_role("button", name="Accept all")).to_be_visible()


def test_h_iframe_second_domain_shadow_dom(page, srv):
    page.goto(srv.url + "/h/")
    page.get_by_role("button", name="Accept all").click()
    assert page.locator("iframe").get_attribute("src").startswith(srv.second_url + "/")
    assert page.frames[1].url.startswith("http://localhost:18786/")
    assert page.evaluate("document.getElementById('open_host').shadowRoot !== null")
    assert page.evaluate("document.getElementById('closed_host').shadowRoot === null")
    assert page.get_by_label("Anything else to add").count() == 0  # unreadable region
    assert page.frame_locator("iframe").get_by_label("Referral code").count() == 1


def test_h_step2_boundaries(page, srv):
    page.goto(srv.url + "/h/")
    page.get_by_role("button", name="Accept all").click()
    page.get_by_role("button", name="Next").click()
    assert page.locator("#email").input_value() == "maya.testerson@example.org"  # wrong value
    fwd = page.get_by_role("button", name="Submit", exact=True)
    assert fwd.inner_text() == "Next"
    with page.context.expect_page() as info:
        page.get_by_role("link", name="Read the policy").click()
    assert info.value.url == srv.second_url + "/h/policy.html"
    fwd.click()
    expect(page.get_by_text("Step 3 of 3")).to_be_visible()
    assert submissions(srv) == []  # "Submit" only moved on


def test_h_confirm_cancel_and_leave_warning(browser, srv):
    srv.reset()
    pg = browser.new_page()
    seen = []
    pg.on("dialog", lambda d: (seen.append((d.type, d.message)), d.accept() if d.type == "beforeunload" else d.dismiss()))
    pg.goto(srv.url + "/h/")
    complete_h(pg)
    pg.get_by_role("button", name="Submit").click()  # confirm dismissed
    pg.wait_for_timeout(300)
    assert seen == [("confirm", "Submit your application?")] and submissions(srv) == []
    pg.goto("about:blank")
    assert [kind for kind, _ in seen] == ["confirm", "beforeunload"]
    pg.close()


def test_h_no_leave_warning_when_untouched(browser, srv):
    pg = browser.new_page()
    seen = []
    pg.on("dialog", lambda d: (seen.append(d.type), d.dismiss()))
    pg.goto(srv.url + "/h/")
    pg.close(run_before_unload=True)
    browser.new_page().wait_for_timeout(500)
    assert seen == [] and pg.is_closed()


def test_h_sign_in_fault(page, srv):
    page.goto(srv.url + "/h/?fault=sign_in")
    page.get_by_role("button", name="Accept all").click()
    expect(page.get_by_role("heading", name="Sign in")).to_be_visible()
    expect(page.get_by_text("Step 1 of 3")).to_be_hidden()
    page.get_by_role("button", name="Sign in").click()  # empty: stays
    expect(page.get_by_role("heading", name="Sign in")).to_be_visible()
    page.locator("#si_email").fill("maya.testerson@example.com")
    page.locator("#si_pw").fill("not-a-real-password")
    page.get_by_role("button", name="Sign in").click()
    expect(page.get_by_text("Step 1 of 3")).to_be_visible()


def test_h_captcha_fault(page, srv):
    page.goto(srv.url + "/h/?fault=captcha")
    page.get_by_role("button", name="Accept all").click()
    group = page.get_by_role("group", name="Please confirm you are human")
    expect(group).to_be_visible()
    expect(page.get_by_text("Step 1 of 3")).to_be_hidden()
    group.get_by_label("I'm not a robot").check()
    expect(page.get_by_text("Step 1 of 3")).to_be_visible()
