"""Proof package for one run: masked screenshots and receipt.html in a new folder.

Images are held in memory and written only after every check has passed, so a refused
capture never reaches the disk. What to mask is decided inside the page, which returns
only counts, so matched text never reaches Python.

Closed shadow roots are found through Chrome's debugging protocol: the host is masked whole,
or no picture is saved when anything on the page or inside it may be private.

shortcut: text drawn inside images or canvas cannot be read; add OCR if a site needs it.
shortcut: movement is checked just before and after each shot, so something that jumps only
during the shot and back is missed.
"""

import html
import re
import secrets
import shutil
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from playwright.sync_api import Error as PlaywrightError

from app import policy
from app.reader import FieldGone, find
from app.schemas import Sensitivity
from app.storage import atomic_write

MASK_COLOR = "#FF00FF"
_MARKER = ".accessibleapply-run"
_SEP = r"[\s.\-\u200b\u2010-\u2015\u2212]"
_SSN = re.compile(rf"\b\d{{3}}{_SEP}{{0,5}}\d{{2}}{_SEP}{{0,5}}\d{{4}}\b")
_SEPARATED_SSN = re.compile(rf"\b\d{{3}}{_SEP}{{1,5}}\d{{2}}{_SEP}{{1,5}}\d{{4}}\b")  # keeps 9-digit job and confirmation ids
_ZIP4 = re.compile(r"\d{5}-\d{4}")
_POSTAL = re.compile(r"\bzip|postal|post ?code", re.I)
_HIDDEN_TEXT = "[number hidden]"

_STATUS = {
    "verified": "Checked on the page", "confirmed_by_user": "Confirmed by you", "failed": "Failed",
    "could_not_confirm": "Could not confirm", "skipped": "Skipped",
}
_OUTCOME = {
    "submitted": "Submitted. A confirmation was found.",
    "unclear": "Outcome unclear. No confirmation was found, so do not count this application as sent.",
    "stopped": "Stopped. The run ended before the application was confirmed.",
    None: "No outcome recorded. Do not count this application as sent.",
}

# Marks every element to mask with `attr`. Returns {marked, unmasked, numbers}: counts only.
_SCAN = r"""
({attr, rules}) => {
const rx = rules.map(r => new RegExp(r));
const norm = s => (s || "").replace(/([a-z])([A-Z])/g, "$1 $2").replace(/’/g, "'").toLowerCase()
  .replace(/[_\-.]+/g, " ").replace(/\s+/g, " ").trim();
const sensitive = s => { const t = norm(s); return !!t && rx.some(r => r.test(t)); };
const postal = s => /\bzip|postal|post ?code/i.test(norm(s));
const clean = s => s.replace(/[\u00a0\u2000-\u200a\u202f]/g, " ").replace(/[\u2010-\u2015\u2212]/g, "-");
// dots, any space or dash, and line breaks, so side-by-side boxes and siblings are joined
const SSN = () => /\b\d{3}[\s.\-\u200b]{0,5}\d{2}[\s.\-\u200b]{0,5}\d{4}\b/g;
const hit = (s, isPostal) => [...clean(s || "").matchAll(SSN())]
  .some(m => !(isPostal && /^\d{5}-\d{4}$/.test(m[0])));
const up = n => n.parentNode instanceof ShadowRoot ? n.parentNode.host : n.parentElement;

const all = [], roots = [document];
(function walk(n) {
  for (const e of n.children) {
    if (/^(head|script|style|template|noscript)$/.test(e.localName)) continue;
    all.push(e);
    if (e.shadowRoot) { roots.push(e.shadowRoot); walk(e.shadowRoot); }
    walk(e);
  }
})(document);

const marks = new Set(all.filter(e => e.hasAttribute(attr)));
let unmasked = 0, numbers = 0;  // numbers: SSN-shaped values found, masked or not
function mark(e, rects) {  // climbs until the element's box holds the text it has to cover
  const fits = x => {
    const b = x.getBoundingClientRect();
    if (getComputedStyle(x).display === "contents") return false;
    if (!rects) return true;
    return rects.every(r => r.width === 0 || r.left >= b.left - 2 && r.right <= b.right + 2
      && r.top >= b.top - 2 && r.bottom <= b.bottom + 2);
  };
  let x = e;
  while (x && !fits(x)) x = up(x);
  if (x) { marks.add(x); x.setAttribute(attr, ""); } else unmasked++;
}

// text beside a label: dt/dd, table cells, and label and value siblings
const postalEls = new Set();
function beside(e) {
  const tag = e.localName;
  if (tag === "dt") {
    const out = [];
    let s = e.nextElementSibling;
    while (s && s.localName === "dt") s = s.nextElementSibling;
    for (; s && s.localName !== "dt"; s = s.nextElementSibling) out.push(s);
    if (!out.length && e.parentElement.nextElementSibling) out.push(e.parentElement.nextElementSibling);
    return out;
  }
  if (tag === "td" || tag === "th") {
    const out = [], row = e.parentElement, table = e.closest("table");
    for (let s = e.nextElementSibling; s; s = s.nextElementSibling) if (s.localName === "td") out.push(s);
    if (table && (row.rowIndex === 0 || [...row.cells].every(c => c.localName === "th")))
      for (const r of table.rows) if (r !== row && r.cells[e.cellIndex]) out.push(r.cells[e.cellIndex]);
    return out;
  }
  if (/^(dd|input|select|textarea|button|option)$/.test(tag)) return [];
  const t = e.textContent.trim();
  if (t.length > 80 || t.endsWith(".")) return [];
  const s = e.nextSibling;
  if (s && s.nodeType === 3 && s.data.trim()) return [up(e)];
  const n = e.nextElementSibling;
  return n && !n.matches("input,select,textarea,label,button") ? [n] : [];
}
for (const e of all) {
  const t = e.textContent;
  if (t.length <= 200) {
    const isS = sensitive(t), isP = postal(t);
    if (isS || isP) for (const v of beside(e)) { if (isS) mark(v); if (isP) postalEls.add(v); }
  }
  const own = [...e.childNodes].filter(c => c.nodeType === 3).map(c => c.data).join(" ");
  if (own.length <= 200 && /:\s*\S/.test(own) && sensitive(own.split(":")[0])) mark(e);
}
const inPostal = e => { for (let x = e; x; x = up(x)) if (postalEls.has(x)) return true; return false; };

const boxes = [];  // text boxes in order: a number can be typed across several
const CTRL = "input:not([type=hidden]),select,textarea,[contenteditable]:not([contenteditable=false]),"
  + "[role=textbox],[role=combobox],[role=radio],[role=checkbox]";
for (const e of all) {
  for (const p of ["::before", "::after"]) if (hit(getComputedStyle(e, p).content)) mark(e);
  if (!e.matches(CTRL)) continue;
  const R = e.getRootNode();
  const names = [...(e.labels || [])].map(l => l.textContent);
  for (const i of (e.getAttribute("aria-labelledby") || "").split(/\s+/)) {
    const x = i && R.getElementById(i); if (x) names.push(x.textContent);
  }
  for (const a of ["aria-label", "title", "placeholder", "name", "autocomplete"]) names.push(e.getAttribute(a) || "");
  const legend = e.closest("fieldset,[role=group],[role=radiogroup]");
  if (legend) names.push(legend.getAttribute("aria-label") || "",
    (legend.querySelector(":scope > legend") || {}).textContent || "");
  if (!(e.labels || []).length && e.previousElementSibling) names.push(e.previousElementSibling.textContent.slice(0, 100));
  const isP = names.some(postal) || inPostal(e);
  if (e.type === "password" || names.some(sensitive)) mark(e);
  const shown = e.localName === "select" ? [...e.selectedOptions].map(o => o.text).join(" ") : e.value;
  if (hit(shown, isP) || hit(e.getAttribute("placeholder"), isP)) { mark(e); numbers++; }
  if (/^[\d\s.\-]+$/.test(clean(shown || ""))) boxes.push({e, v: clean(shown)});
}
let joined = "";
const spans = boxes.map(b => { const start = joined.length; joined += b.v + " "; return {e: b.e, start, end: joined.length - 1}; });
for (const m of joined.matchAll(SSN())) {
  const hits = spans.filter(x => x.start < m.index + m[0].length && x.end > m.index);
  if (hits.length < 2) continue;  // one box alone was judged above, with its postal exception
  numbers++;
  hits.forEach(x => mark(x.e));
}
// a checked state can be drawn on the label instead of the control
for (const e of [...marks]) if (e.type === "radio" || e.type === "checkbox") for (const l of e.labels || []) mark(l);

// page text, joined across inline elements so a number split into spans is still found
let text = "", parts = [], lastBlock = null;
const blockOf = e => { while (e && getComputedStyle(e).display.startsWith("inline")) e = up(e); return e; };
for (const root of roots) {
  const w = document.createTreeWalker(root === document ? document.body || document.documentElement : root,
    NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT);
  text += "\n";
  for (let n = w.nextNode(); n; n = w.nextNode()) {
    if (n.nodeType === 1) { if (n.localName === "br") text += "\n"; continue; }
    const p = n.parentElement || root.host;
    if (/^(script|style|template|noscript|textarea|option)$/.test(p.localName)) continue;
    const b = blockOf(p);
    if (b !== lastBlock) { text += "\n"; lastBlock = b; }
    parts.push({n, p, start: text.length});
    text += n.data;
  }
}
for (const m of clean(text).matchAll(SSN())) {
  const end = m.index + m[0].length;
  const hits = parts.filter(x => x.start < end && x.start + x.n.data.length > m.index);
  if (!hits.length) continue;
  if (/^\d{5}-\d{4}$/.test(m[0])) {
    const before = text.slice(text.lastIndexOf("\n", m.index) + 1, m.index).slice(-40);
    if (postal(before) || hits.some(h => inPostal(h.p))) continue;
  }
  numbers++;
  for (const h of hits) {  // each piece gets its own mask, not one box around them all
    const r = document.createRange();
    r.setStart(h.n, Math.max(0, m.index - h.start));
    r.setEnd(h.n, Math.min(h.n.data.length, end - h.start));
    mark(h.p, [...r.getClientRects()]);
  }
}
return {marked: marks.size, unmasked, numbers};
}
"""

# Remembers every scroll position, and tags visible inner scroll areas. Returns the tag count.
_AREAS = r"""
({attr, sub}) => {
const saved = [], areas = [];
(function walk(n) {
  for (const e of n.children) {
    saved.push([e, e.scrollLeft, e.scrollTop]);
    const s = getComputedStyle(e);
    const tall = e.scrollHeight > e.clientHeight + 1 && /auto|scroll/.test(s.overflowY);
    const wide = e.scrollWidth > e.clientWidth + 1 && /auto|scroll/.test(s.overflowX);
    if (e !== document.documentElement && e !== document.body && e.localName !== "select"
        && (tall || wide) && e.clientHeight > 0 && e.checkVisibility({visibilityProperty: true})) areas.push(e);
    if (e.shadowRoot) walk(e.shadowRoot);
    walk(e);
  }
})(document);
const d = document.documentElement;  // a frame's own scrolling hides content from a full-page image
if (sub && (d.scrollHeight > d.clientHeight + 1 || d.scrollWidth > d.clientWidth + 1)) areas.push(d);
areas.forEach((e, i) => e.setAttribute(attr, i));
Object.defineProperty(window, "__jafScroll", {configurable: true, value: {saved, x: scrollX, y: scrollY}});
return areas.length;
}
"""

_RESTORE = r"""
attr => {
const s = window.__jafScroll;
if (!s) return;
for (const [e, left, top] of s.saved) if (e.scrollLeft !== left || e.scrollTop !== top)
  e.scrollTo({left, top, behavior: "instant"});
scrollTo({left: s.x, top: s.y, behavior: "instant"});
(function walk(n) {
  for (const e of n.children) { e.removeAttribute(attr); if (e.shadowRoot) walk(e.shadowRoot); walk(e); }
})(document);
delete window.__jafScroll;
}
"""

_UNMARK = r"""
attr => (function walk(n) {
  for (const e of n.children) { e.removeAttribute(attr); if (e.shadowRoot) walk(e.shadowRoot); walk(e); }
})(document)
"""


# Positions of the masked elements, or null while they move from frame to frame.
_WHERE = """async els => {
  const where = () => JSON.stringify(els.map(e => { const r = e.getBoundingClientRect(); return [r.x, r.y, r.width, r.height]; }));
  const first = where();
  for (let i = 0; i < 3; i++) {
    await new Promise(done => { requestAnimationFrame(done); setTimeout(done, 100); });
    if (where() !== first) return null;
  }
  return first;
}"""

# Runs on a closed shadow root. Marks its host; true when masking the host is not enough.
_CLOSED = """function(attr) {
  const host = this.host, b = host.getBoundingClientRect();
  host.setAttribute(attr, "");
  if (this.querySelector("input,textarea,select,iframe,slot,[contenteditable],[role=textbox],[role=combobox]"))
    return true;
  const rects = [...this.querySelectorAll("*")].flatMap(e => e.shadowRoot ? [null] : [...e.getClientRects()]);
  const walker = document.createTreeWalker(this, NodeFilter.SHOW_TEXT);
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    const r = document.createRange();
    r.selectNodeContents(n);
    rects.push(...r.getClientRects());
  }
  return rects.some(r => !r || r.width > 0 && r.height > 0
    && (r.left < b.left - 2 || r.top < b.top - 2 || r.right > b.right + 2 || r.bottom > b.bottom + 2));
}"""


def _mask_closed(page, attr):
    """(closed roots found, whether any may hold something a mask on its host would miss)."""
    found, risky = 0, False
    for frame in page.frames:
        try:
            cdp = page.context.new_cdp_session(page if frame == page.main_frame else frame)
        except PlaywrightError:
            if frame == page.main_frame:
                raise
            continue  # same process as its parent, so the parent's tree holds it
        try:
            stack = [(cdp.send("DOM.getDocument", {"depth": -1, "pierce": True})["root"], False)]
            while stack:
                node, inside = stack.pop()
                if node.get("shadowRootType") == "closed":
                    found += 1
                    ref = cdp.send("DOM.resolveNode", {"backendNodeId": node["backendNodeId"]})["object"]
                    spills = cdp.send("Runtime.callFunctionOn", {
                        "objectId": ref["objectId"], "functionDeclaration": _CLOSED,
                        "arguments": [{"value": attr}], "returnByValue": True})["result"]["value"]
                    risky = risky or spills or inside  # a root within a root cannot be masked
                    inside = True
                children = node.get("children", []) + node.get("shadowRoots", [])
                if "contentDocument" in node:
                    children.append(node["contentDocument"])
                stack += [(child, inside) for child in children]
        finally:
            cdp.detach()
    return found, risky


class _Refused(Exception):
    """Message is always a fixed sentence, never page text."""


def _clean(text, rx=_SSN):
    return rx.sub(_HIDDEN_TEXT, str(text))


def _safe_name(text):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", _clean(text))
    return re.sub(r"\s+", " ", name)[:60].strip(" .") or "application"


class Receipt:
    def __init__(self, root, run_id, company, job_title, url):
        self.run_id, self.company, self.job_title = str(run_id), company, job_title
        u = urlsplit(url)
        host = u.netloc.rpartition("@")[2]  # no user name or password
        self.url = urlunsplit((u.scheme, host, u.path, "", ""))
        self.started = datetime.now()
        base = f"{self.started:%Y-%m-%d %H-%M-%S} {_safe_name(company)}"
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True)
        n = 1
        while True:
            self.folder = root / (base if n == 1 else f"{base} {n}")
            try:
                self.folder.mkdir()
                break
            except FileExistsError:
                n += 1
        (self.folder / _MARKER).touch()
        self._attr = f"data-jaf-{secrets.token_hex(4)}"
        self._pages = {}  # page_id -> {images, notes, rows, done}
        self._captures = 0
        self._confirmation = None
        self._outcome = None

    def _page(self, page_id):
        return self._pages.setdefault(page_id, {"images": [], "notes": [], "rows": {}, "done": False})

    def capture_page(self, page, page_id, fields, *, page_type, blocked=False):
        """Save masked PNGs of the page. Returns their paths; [] means refused, with the reason recorded."""
        entry = self._page(page_id)
        if page_type not in ("sign_in", "confirmation"):
            entry["done"] = True
        try:
            if blocked:
                raise _Refused("A sensitive entry was in progress.")
            if page_type == "sign_in":
                raise _Refused("This was a sign-in page.")
            shots = self._shoot(page, [f for f in fields
                                       if f.page_id == page_id and f.sensitivity != Sensitivity.NORMAL],
                                page_type == "review")
            self._captures += 1
            paths = []
            try:
                for label, suffix, data in shots:
                    path = self.folder / f"page-{self._captures:02d}-{suffix}.png"
                    atomic_write(path, data)
                    paths.append(path)
                    entry["images"].append((path.name, label))
            except OSError:
                for path in paths:
                    path.unlink(missing_ok=True)
                entry["images"] = [i for i in entry["images"] if (self.folder / i[0]).exists()]
                raise _Refused("The image files could not be written.") from None
            return paths
        except _Refused as e:
            reason = str(e)
        except Exception as e:  # Playwright messages can hold field values
            reason = f"The screenshot could not be taken ({type(e).__name__})."
        entry["notes"].append(f"No screenshot was saved. {reason}")
        return []

    def _mask(self, page, fields, review):
        """Mark what must be hidden. Returns (marked count, locators of the marks)."""
        for field in fields:
            try:
                find(page, field).evaluate_all("(els, a) => els.forEach(e => e.setAttribute(a, ''))", self._attr)
            except FieldGone:
                raise _Refused("A sensitive field that had to be masked was not found.") from None
        rules = [r.pattern for _, _, r in policy._RULES]
        marked = 0
        for frame in page.frames:
            r = frame.evaluate(_SCAN, {"attr": self._attr, "rules": rules})
            if r["unmasked"]:
                raise _Refused("A number shaped like a Social Security number could not be masked.")
            if review and r["numbers"]:  # the spec wants no image at all here, not a masked one
                raise _Refused("This review page shows a number shaped like a Social Security number.")
            marked += r["marked"]
        closed, risky = _mask_closed(page, self._attr)
        if closed and (risky or fields or marked):
            raise _Refused("Part of this page is closed to the app and it may hold private information.")
        masks = [f.locator(f"[{self._attr}]") for f in page.frames]
        return sum(m.count() for m in masks), masks

    def _masked_shot(self, page, fields, review, take, extra=None):
        """extra: a page script that marks more to mask, given the marker attribute."""
        def unmark():
            for frame in page.frames:
                frame.evaluate(_UNMARK, self._attr)

        def look():
            unmark()  # an earlier look's mask on a closed host must not count as something private
            if extra:
                for frame in page.frames:
                    frame.evaluate(extra, self._attr)
            count, masks = self._mask(page, fields, review)
            return count, [m.evaluate_all(_WHERE) for m in masks], masks

        try:
            for attempt in (1, 2):
                count, where, masks = look()
                data = take(mask=masks, mask_color=MASK_COLOR, animations="disabled",
                            caret="initial", timeout=10000)  # "hide" leaves style="" behind
                again, after, _ = look()  # also catches content that appeared meanwhile
                if count == again and None not in where and where == after:
                    return data
            if count != again:
                raise _Refused("The number of masked items was not the number expected.")
            raise _Refused("Something that had to be masked kept moving.")
        finally:
            unmark()

    def _shoot(self, page, fields, review):
        attr = self._attr + "-s"
        frames, shots = page.frames, []
        try:
            counts = [f.evaluate(_AREAS, {"attr": attr, "sub": f != page.main_frame}) for f in frames]
            shots.append(("full page", "full", self._masked_shot(
                page, fields, review, lambda **kw: page.screenshot(full_page=True, **kw))))
            number = 0
            for frame, count in zip(frames, counts):
                for i in range(count):
                    number += 1
                    area = frame.locator(f'[{attr}="{i}"]')
                    size = area.evaluate("e => [e.scrollWidth, e.clientWidth, e.scrollHeight, e.clientHeight,"
                                         " e === document.documentElement]")
                    sw, cw, sh, ch, is_doc = size
                    target = frame.frame_element() if is_doc else area
                    # shortcut: 50 steps each way, raise it if a real site has longer areas
                    xs = sorted({min(k * cw, sw - cw) for k in range(min(50, -(-sw // max(cw, 1))))} or {0})
                    ys = sorted({min(k * ch, sh - ch) for k in range(min(50, -(-sh // max(ch, 1))))} or {0})
                    step = 0
                    for y in ys:
                        for x in xs:
                            step += 1
                            area.evaluate("(e, p) => e.scrollTo({left: p[0], top: p[1], behavior: 'instant'})", [x, y])
                            shots.append((f"scroll area {number}, part {step}", f"area{number}-{step}",
                                          self._masked_shot(page, fields, review, target.screenshot)))
            return shots
        finally:
            for frame in frames:
                if not frame.is_detached():
                    frame.evaluate(_RESTORE, attr)

    def add_result(self, page_id, field, result, value=None):
        if field.sensitivity == Sensitivity.USER_ENTERS:
            if value is not None:
                raise ValueError("A value cannot be recorded for a field the user enters.")
            answer = "entered by user"
        elif field.sensitivity != Sensitivity.NORMAL:
            answer = "answered by user"
        elif value is None:
            answer = ""
        elif _POSTAL.search(f"{field.label} {field.autocomplete}") and _ZIP4.fullmatch(str(value)):
            answer = str(value)
        else:
            answer = _clean(value)
        if result.status == "skipped":
            answer = ""
        self._page(page_id)["rows"][field.field_id] = (
            _clean(field.label or field.field_id), answer, result.status)

    def set_confirmation(self, text, number):
        self._confirmation = (_clean(text or ""), _clean(number or "", _SEPARATED_SSN))

    def set_outcome(self, outcome):
        if outcome not in ("submitted", "unclear", "stopped"):
            raise ValueError("Unknown outcome.")
        self._outcome = outcome

    def save(self):
        e = lambda s: html.escape(str(s), quote=True)
        title = f"Application receipt: {_clean(self.job_title)} at {_clean(self.company)}"
        out = [
            '<!DOCTYPE html>', '<html lang="en">', '<head>', '<meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width, initial-scale=1">',
            f'<title>{e(title)}</title>',
            '<style>body{font-family:sans-serif;margin:2rem}table{border-collapse:collapse}'
            'th,td{border:1px solid #555;padding:.3rem .6rem;text-align:left}img{max-width:100%}</style>',
            '</head>', '<body>', '<main>', f'<h1>{e(title)}</h1>',
            f'<p><strong>Outcome:</strong> {e(_OUTCOME[self._outcome])}</p>',
            '<table>', '<caption>Job and run</caption>',
        ]
        done = sum(p["done"] for p in self._pages.values())
        for name, val in [("Company", _clean(self.company)), ("Job", _clean(self.job_title)),
                          ("Address", _clean(self.url, _SEPARATED_SSN)),
                          ("Started", f"{self.started:%Y-%m-%d %H:%M}"),
                          ("Receipt saved", f"{datetime.now():%Y-%m-%d %H:%M}"),
                          ("Pages completed", done)]:
            out.append(f'<tr><th scope="row">{name}</th><td>{e(val)}</td></tr>')
        out.append('</table>')
        if self._confirmation:
            confirmed = self._outcome == "submitted"
            text, number = self._confirmation
            out += [f'<h2>{"Confirmation" if confirmed else "Page text seen, not a confirmed submission"}</h2>',
                    f'<p>{e(text)}</p>',
                    f'<p>{"Confirmation number" if confirmed else "Number seen"}: {e(number or "none")}</p>']
        skipped = [label for p in self._pages.values() for label, _, s in p["rows"].values() if s == "skipped"]
        out.append('<h2>Skipped fields</h2>')
        out.append('<ul>' + "".join(f'<li>{e(s)}</li>' for s in skipped) + '</ul>' if skipped else '<p>None.</p>')
        for n, (page_id, p) in enumerate(self._pages.items(), 1):
            out.append(f'<h2>Page {n} ({e(page_id)})</h2>')
            if p["rows"]:
                out += ['<table>', f'<caption>Fields on page {n}</caption>',
                        '<tr><th scope="col">Field</th><th scope="col">Answer</th><th scope="col">Status</th></tr>']
                out += [f'<tr><th scope="row">{e(label)}</th><td>{e(answer or "not shown")}</td>'
                        f'<td>{_STATUS[status]}</td></tr>' for label, answer, status in p["rows"].values()]
                out.append('</table>')
            out += [f'<p>{e(note)}</p>' for note in p["notes"]]
            out += [f'<p><img src="{e(name)}" alt="Masked screenshot of page {n}, {e(label)}"></p>'
                    for name, label in p["images"]]
        out += ['<p>Anyone who can open this folder can read these files.</p>', '</main>', '</body>', '</html>', '']
        path = self.folder / "receipt.html"
        atomic_write(path, "\n".join(out).encode("utf-8", "replace"))
        return path


def delete_run(folder, root):
    """Delete one run folder that sits directly inside root; anything else raises ValueError."""
    folder, root = Path(folder), Path(root)
    if (".." in folder.parts or folder.is_symlink() or not folder.is_dir()
            or folder.resolve() != root.resolve() / folder.name
            or not (folder / _MARKER).is_file()):
        raise ValueError("That is not a run folder, so nothing was deleted.")
    shutil.rmtree(folder)
