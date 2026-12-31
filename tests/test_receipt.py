import base64
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect, sync_playwright

from app.reader import install, read_fields
from app.receipt import Receipt, delete_run
from app.schemas import Field, Result, Sensitivity
from practice_forms.server import start_servers

SSN = "000-12-3456"  # never valid; never printed
WHOLE = SSN.replace("-", "")
ZIP = "20001-1234"
MAGENTA = [255, 0, 255]


@pytest.fixture(scope="module")
def srv():
    s = start_servers(18815, 18816)
    yield s
    s.stop()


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


def receipt(tmp_path, company="Example Corp", url="https://jobs.example.com/123?token=abc#top"):
    return Receipt(tmp_path / "out", "run-1", company, "Records Clerk", url)


def result(field, status="verified"):
    return Result(field_id=field.field_id, status=status)


def pixels(page, path, rect):
    """Distinct colours inside rect [x, y, w, h] of a PNG, decoded by the browser."""
    helper = page.context.new_page()
    try:
        return helper.evaluate("""async ([src, r]) => {
            const img = new Image(); img.src = src; await img.decode();
            const c = document.createElement('canvas'); c.width = img.width; c.height = img.height;
            const g = c.getContext('2d'); g.drawImage(img, 0, 0);
            const x = Math.ceil(r[0]), y = Math.ceil(r[1]);
            const w = Math.floor(r[0] + r[2]) - x, h = Math.floor(r[1] + r[3]) - y;
            if (w < 2 || h < 2 || x < 0 || y < 0 || x + w > img.width || y + h > img.height) return null;
            const d = g.getImageData(x, y, w, h).data, seen = new Set();
            for (let i = 0; i < d.length; i += 4) seen.add(d.slice(i, i + 3).join(','));
            return [...seen].map(s => s.split(',').map(Number));
        }""", ["data:image/png;base64," + base64.b64encode(Path(path).read_bytes()).decode(), rect])
    finally:
        helper.close()


def text_rect(loc, needle):
    """Where `needle` is drawn inside the element, in document coordinates."""
    return loc.evaluate("""(e, s) => {
        const n = [...e.childNodes].find(c => c.nodeType === 3 && c.data.includes(s));
        const r = document.createRange(); r.setStart(n, n.data.indexOf(s)); r.setEnd(n, n.data.indexOf(s) + s.length);
        const b = r.getBoundingClientRect();
        return [b.x + scrollX, b.y + scrollY, b.width, b.height];
    }""", needle)


def box(loc):
    return loc.evaluate("e => { const b = e.getBoundingClientRect(); return [b.x + scrollX, b.y + scrollY, b.width, b.height]; }")


def no_number_in(folder):
    for f in folder.iterdir():
        data = f.read_bytes()
        leaked = any(s.encode() in data for s in (SSN, WHOLE, SSN.replace("-", " ")))
        assert not leaked, f.name


STATE = """() => [document.documentElement.outerHTML, scrollX, scrollY,
    [...document.querySelectorAll('*')].map(e => e.scrollTop + ',' + e.scrollLeft).join(';')]"""


def go_form_e(page, srv, number, r):
    """Fill form E to the review page, capturing the identity step on the way."""
    page.goto(srv.url + "/e/")
    page.get_by_label("First name").fill("Maya")
    page.get_by_label("Last name").fill("Testerson")
    page.get_by_label("Email").fill("maya.testerson@example.com")
    page.get_by_label("ZIP+4 postal code").fill(ZIP)
    nxt = page.get_by_role("button", name="Next")
    nxt.click()
    single = page.get_by_label("Social Security number", exact=True)
    single.fill(number)
    for label, part in zip(["Part 1, 3 digits", "Part 2, 2 digits", "Part 3, 4 digits"], SSN.split("-")):
        page.get_by_label(label).fill(part)
    fields, _ = read_fields(page, "p2")
    fields = [f for f in fields if f.sensitivity != Sensitivity.NORMAL]
    assert len(fields) == 4
    before = page.evaluate(STATE)
    shots = r.capture_page(page, "p2", fields, page_type="step")
    assert shots and page.evaluate(STATE) == before
    for control in [single] + [page.locator(f"#alt{i}") for i in (1, 2, 3)]:
        assert pixels(page, shots[0], box(control)) == [MAGENTA]
    for f in fields:
        r.add_result("p2", f, result(f))
    nxt.click()
    for label in ["Gender", "Race or ethnicity", "Veteran status", "Disability status",
                  "Have you ever been convicted of a crime?"]:
        page.get_by_label(label).select_option(index=1)
    page.get_by_label("Date of birth").fill("1990-01-15")
    page.get_by_label("Expected salary").fill("65000")
    nxt.click()
    page.get_by_label("I certify the legal statement above").check()
    page.get_by_label("Electronic signature").fill("Maya Testerson")
    page.get_by_label("Signature date").fill("2026-01-20")
    nxt.click()
    expect(page.get_by_text("Step 5 of 5")).to_be_visible()


@pytest.mark.parametrize("number", [WHOLE, SSN], ids=["whole", "dashed"])
def test_form_e_number_never_saved_or_visible(page, srv, tmp_path, number):
    r = receipt(tmp_path)
    go_form_e(page, srv, number, r)

    def dd(label):
        return page.locator(f"#review dt:text-is('{label}') + dd")

    area = page.locator("#details")
    line = area.locator("p", has_text="on file")
    area.evaluate("e => e.scrollTop = 7")
    page.evaluate("scrollTo(0, 30)")
    targets = [text_rect(dd("Social Security number"), number)]
    targets += [box(dd(f"Alternate SSN, Part {i}, {n} digits")) for i, n in ((1, 3), (2, 2), (3, 4))]
    zip_rect = text_rect(dd("ZIP+4 postal code"), ZIP)
    name_rect = text_rect(dd("First name"), "Maya")
    before = page.evaluate(STATE)
    # a review page that shows the number gets no image at all
    assert r.capture_page(page, "p5", [], page_type="review") == []
    assert "review page shows a number" in r.save().read_text()
    assert not list(r.folder.glob("page-02*"))
    # if the page type were misread, the masks must still cover it
    shots = r.capture_page(page, "p5", [], page_type="step")
    assert page.evaluate(STATE) == before
    full = shots[0]
    for rect in targets:
        assert pixels(page, full, rect) == [MAGENTA]
    for rect in (zip_rect, name_rect):
        colours = pixels(page, full, rect)
        assert MAGENTA not in colours and len(colours) > 1

    # in the last step of the scroll area the number is on screen, and covered
    area.evaluate("e => e.scrollTop = e.scrollHeight")
    ax, ay = box(area)[:2]
    lx, ly, lw, lh = text_rect(line, number)
    parts = [s for s in shots if "-area" in s.name]
    assert len(parts) >= 3
    assert pixels(page, parts[-1], [lx - ax, ly - ay, lw, lh]) == [MAGENTA]

    r.save()
    no_number_in(r.folder)


def test_frames_shadow_tables_pairs_and_split_text(page, tmp_path):
    page.set_content(f"""
      <table><tr><th scope=row>Gender</th><td id=t>Female</td></tr></table>
      <table><tr><th>Name</th><th>Salary</th></tr><tr><td>Maya</td><td id=c>65000</td></tr></table>
      <div><span>Date of birth</span><span id=s>1990-01-15</span></div>
      <p id=split><span>000</span>-<span>12</span>-<span>3456</span></p>
      <div id=host></div><iframe srcdoc="<p>id {WHOLE} here</p>" width=300 height=80></iframe>
      <p id=zip>ZIP code: {ZIP}</p><textarea id=ta>{SSN}</textarea>
      <script>document.getElementById('host').attachShadow({{mode:'open'}}).innerHTML = '<b>{SSN}</b>';</script>""")
    page.frame_locator("iframe").locator("p").wait_for()
    r = receipt(tmp_path)
    shots = r.capture_page(page, "p1", [], page_type="step")
    for sel in ["#t", "#c", "#s", "#ta", "#host b"]:
        assert pixels(page, shots[0], box(page.locator(sel))) == [MAGENTA], sel
    assert pixels(page, shots[0], box(page.locator("#split span").first)) == [MAGENTA]
    inner = page.frame_locator("iframe").locator("p").bounding_box()
    assert pixels(page, shots[0], [inner["x"], inner["y"], inner["width"], inner["height"]]) == [MAGENTA]
    assert MAGENTA not in pixels(page, shots[0], box(page.locator("#zip")))
    assert page.locator("[data-jaf-mask], [id=t]").count() == 1
    assert not re.search("data-jaf", page.evaluate("document.body.outerHTML"))


def missing_field():
    return Field(field_id="p1_f01", page_id="p1", label="Password", locator="#gone",
                 sensitivity=Sensitivity.USER_ENTERS)


@pytest.mark.parametrize("fields,kwargs,why", [
    ([missing_field()], {"page_type": "step"}, "was not found"),
    ([], {"page_type": "step", "blocked": True}, "in progress"),
    ([], {"page_type": "sign_in"}, "sign-in"),
])
def test_refusals_save_nothing(page, tmp_path, fields, kwargs, why):
    page.set_content("<p>Hello</p>")
    r = receipt(tmp_path)
    assert r.capture_page(page, "p1", fields, **kwargs) == []
    assert not list(r.folder.glob("*.png"))
    assert why in r.save().read_text()


def test_unmaskable_number_and_count_mismatch(page, tmp_path, monkeypatch):
    r = receipt(tmp_path)
    page.set_content(f"<style>html,body{{height:0;width:0;margin:0}}</style>{SSN}")
    assert r.capture_page(page, "p1", [], page_type="review") == []
    assert "could not be masked" in r.save().read_text()
    # the page changes what must be masked while the picture is taken
    page.set_content("<input type=password>")
    real = page.screenshot

    def changing(**kw):
        data = real(**kw)
        page.evaluate("document.body.insertAdjacentHTML('beforeend', '<input type=password>')")
        return data

    monkeypatch.setattr(page, "screenshot", changing)
    assert r.capture_page(page, "p2", [], page_type="step") == []
    assert "not the number expected" in r.save().read_text()
    assert not list(r.folder.glob("*.png"))
    assert "data-jaf" not in page.evaluate("document.body.outerHTML")


def test_receipt_text(tmp_path):
    hostile = '<script>alert(1)</script>"&'
    r = receipt(tmp_path, company=hostile, url="https://user:pw@jobs.example.com/1?secret=q#frag")
    name = Field(field_id="p1_f01", page_id="p1", label=hostile)
    zipf = Field(field_id="p1_f02", page_id="p1", label="ZIP code")
    ssn = Field(field_id="p1_f03", page_id="p1", label="Social Security number",
                sensitivity=Sensitivity.USER_ENTERS)
    gender = Field(field_id="p1_f04", page_id="p1", label="Gender", sensitivity=Sensitivity.USER_DECIDES)
    r.add_result("p1", name, result(name), f"{hostile} {SSN}")
    r.add_result("p1", zipf, result(zipf, "could_not_confirm"), ZIP)
    r.add_result("p1", ssn, result(ssn, "confirmed_by_user"))
    r.add_result("p1", gender, result(gender, "skipped"), "Female")
    with pytest.raises(ValueError) as err:
        r.add_result("p1", ssn, result(ssn), SSN)
    assert SSN not in str(err.value)
    r.set_confirmation(f"Thanks {SSN}", "123456789")
    r.set_outcome("unclear")
    text = r.save().read_text()
    assert "<script" not in text and "&lt;script&gt;" in text
    for bad in ("secret=q", "frag", "user:pw", "Female", "http://", "Submitted.", "Confirmation number"):
        assert bad not in text
    assert ZIP in text and "entered by user" in text and "do not count" in text
    assert '<html lang="en">' in text and text.count("<h1>") == 1 and "<caption>" in text
    assert 'scope="col"' in text and 'scope="row"' in text and "123456789" in text
    no_number_in(r.folder)
    with pytest.raises(ValueError):
        r.set_outcome("done")


def test_folder_name_and_delete_run(tmp_path):
    a = receipt(tmp_path, company='A<b>:c"/d\\e|f?g*. ')
    b = receipt(tmp_path, company='A<b>:c"/d\\e|f?g*. ')
    assert a.folder != b.folder and not re.search(r'[<>:"/\\|?*]|[. ]$', a.folder.name)
    root = tmp_path / "out"
    outside = receipt(tmp_path / "elsewhere").folder
    (root / "link").symlink_to(outside, target_is_directory=True)
    (root / "plain").mkdir()
    for bad in [root, root / "link", root / "plain", outside, root / "missing",
                root / "plain" / ".." / a.folder.name, root / ".."]:
        with pytest.raises(ValueError):
            delete_run(bad, root)
    assert outside.exists() and a.folder.exists()
    delete_run(a.folder, root)
    assert not a.folder.exists() and b.folder.exists()


def test_a_review_page_without_the_number_is_saved(page, tmp_path):
    page.set_content("<h1>Review</h1><dl><dt>Name</dt><dd>Maya</dd><dt>Postal code</dt><dd>20001-1234</dd></dl>")
    assert receipt(tmp_path).capture_page(page, "p1", [], page_type="review")


def test_three_number_boxes_are_masked(page, tmp_path):
    page.set_content("".join(f"<input id=b{i} value='{part}'>" for i, part in enumerate(SSN.split("-"))))
    shots = receipt(tmp_path).capture_page(page, "p1", [], page_type="step")
    for i in range(3):
        assert pixels(page, shots[0], box(page.locator(f"#b{i}"))) == [MAGENTA]


def test_closed_shadow(page, tmp_path):
    plain = "<div id=h><template shadowrootmode=closed><b>Our logo</b></template></div><p id=p>Hello</p>"
    page.context.route("**/made-up*", lambda r: r.fulfill(content_type="text/html", body=page_body[0]))
    r = receipt(tmp_path)
    page_body = [plain]
    page.goto("http://127.0.0.1:18815/made-up")
    shots = r.capture_page(page, "p1", [], page_type="step")  # nothing private: host masked, rest shown
    assert pixels(page, shots[0], box(page.locator("#h"))) == [MAGENTA]
    assert MAGENTA not in pixels(page, shots[0], box(page.locator("#p")))
    for i, body in enumerate([plain + "<input type=password>",
                              "<div><template shadowrootmode=closed><input></template></div>",
                              "<div><template shadowrootmode=closed><b style=position:fixed;top:99px>x</b>"
                              "</template></div>",
                              f"<iframe srcdoc='{plain}<input type=password>'></iframe>"]):
        page_body[0] = body
        page.goto(f"http://127.0.0.1:18815/made-up{i}")
        page.wait_for_load_state()
        assert r.capture_page(page, "p2", [], page_type="step") == [], i
    assert "closed to the app" in r.save().read_text()


def test_ordinary_page_with_sticky_and_animated_parts_gets_a_picture(page, tmp_path):
    page.set_content("<style>@keyframes s{to{transform:rotate(1turn)}}i{display:block;width:9px;height:9px;"
                     "animation:s 1s linear infinite}header{position:sticky;top:0}</style><header>Jobs</header>"
                     "<i></i><input type=password><div style=height:2000px></div>"
                     "<p style=position:fixed;bottom:0>Help</p>")
    assert receipt(tmp_path).capture_page(page, "p1", [], page_type="step")
