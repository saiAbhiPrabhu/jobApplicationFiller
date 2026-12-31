"""The two model uses beyond matching: drafting a long answer and guessing an unlabeled control.

The model only suggests. A draft is checked in code against what was sent, read aloud and entered
only after an explicit "Use it". A label read from a picture is a guess the user must confirm.
The caller turns drafting on (config.drafting), runs its own Pause/Stop check afterwards, and
adds the returned cost to what was spent.

shortcut: the claim check is by words, so a lowercase invented employer or job title, or a true
quote put to a false use, gets through; the user hearing the whole draft is the last guard.
"""

import re
import secrets
from decimal import Decimal
from typing import Literal

from playwright.sync_api import Error as PlaywrightError
from pydantic import BaseModel

from app import policy, reader, receipt
from app.models.base import DraftRequest, LabelRequest
from app.prompts import Question, ask_valid, ask_yes_no
from app.schemas import Sensitivity
from app.user_profile import _LONG, _SSN, MONTHS, InputError, can_save_answer, clean_required

JOB_TEXT_LIMIT = 6000


class DraftOutcome(BaseModel):
    text: str | None = None  # set only when the user chose to use it
    approved: bool = False
    cost: Decimal = Decimal(0)
    # no_adapter, cap, not_allowed, unsupported, too_long, or the adapter's error code
    error: str | None = None
    # use: the draft as read; edited: the user's own words; own: ask the user as usual
    action: Literal["use", "edited", "own", "skip", "stop"] = "own"


class LabelOutcome(BaseModel):
    label: str | None = None  # only after the user's yes
    guess: str | None = None
    confirmed: bool = False
    sensitivity: Sensitivity = Sensitivity.NORMAL  # never lower than the control already had
    cost: Decimal = Decimal(0)
    error: str | None = None  # has_label, no_adapter, no_images, cap, private, page_type, screenshot, adapter code


# ---- what may be sent ----

_CONTACT = re.compile(
    r"[\w.+-]+@[\w-]+(\.[\w-]+)+"
    r"|(https?://|www\.|(linkedin|github)\.com/)\S+"
    r"|(?<!\d)(\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?!\d)"
    r"|(?<![\d-])\d{3}[.-]\d{4}(?![\d-])", re.I)
_ELIGIBILITY = re.compile(r"authori[sz]|sponsor|\bvisa\b|citizen|green card|work permit|right to work|eligib", re.I)


def _scrub(text: str, private: list[str]) -> str:
    for rx in (_CONTACT, _SSN, _LONG):
        text = rx.sub("[removed]", text)
    for v in sorted(private, key=len, reverse=True):
        if len(re.sub(r"\W", "", v)) >= 2:
            text = re.sub(rf"(?<!\w){re.escape(v)}(?!\w)", "[removed]", text, flags=re.I)
    return text


def _without_sensitive_lines(text: str) -> str:
    """Drops resume or description lines about protected traits, pay, records or work permission."""
    withheld = (Sensitivity.USER_ENTERS, Sensitivity.USER_DECIDES)
    return "\n".join(line for line in text.splitlines()
                     if policy.classify(line)[0] not in withheld and not _ELIGIBILITY.search(line))


def _month(v: str) -> str:
    m = re.fullmatch(r"(\d{4})-(0[1-9]|1[0-2])", v)
    return f"{v} ({MONTHS[int(m[2]) - 1].title()} {m[1]})" if m else v


def _sources(profile, resume_text, job_text):
    """(profile values, resume, job post) exactly as sent: the only things a claim can quote."""
    c = profile.contact
    names = [c.first_name, c.middle_name, c.last_name, c.preferred_name, c.email, c.phone,
             c.address.line1, c.address.line2, c.address.postal_code]
    values = {}
    for group, items in (("work", profile.work), ("education", profile.education)):
        for i, item in enumerate(items):
            for key, v in item.model_dump(exclude={"current"}).items():
                if v:
                    values[f"{group}[{i}].{key}"] = _month(v)
    for i, sa in enumerate(profile.saved_answers):
        if sa.answer and can_save_answer(sa.question) and not _ELIGIBILITY.search(sa.question):
            values[f"saved_answers[{i}].answer"] = sa.answer
    values = {k: s for k, v in values.items() if (s := _without_sensitive_lines(_scrub(v, names)))}
    resume = _without_sensitive_lines(_scrub(resume_text, names + [c.address.city]))
    return values, resume, _scrub(job_text, names)[:JOB_TEXT_LIMIT]


# ---- checking a reply ----

_STARTERS = frozenset(
    "a an the i my me we our in on at as to of for from with and but or so this that these those it its "
    "is am are was were be been have has had do did will would can could should may might while when "
    "where which who what why how because since after before during over under also additionally "
    "finally first then there here dear hello hi thank thanks sincerely regards please your you their "
    "they he she each every all both most more some many such one if not no yes by about into through "
    "throughout together overall currently previously recently furthermore moreover however therefore "
    "working having being led using".split())
_NUMBER = re.compile(
    r"\d+(?:[.,]\d+)*|\b(?:two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|"
    r"fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|"
    r"hundreds?|thousands?|millions?|billions?|dozens?|decades?)\b", re.I)
_DEGREE = re.compile(r"\b(bachelor|master|doctor(?:ate|al)|ph\.?d|mba|associate's|diploma|certifi|licen[sc])", re.I)
_WORD = re.compile(r"[^\W\d_][\w'+#&]*")


def _flat(s: str) -> str:
    return " ".join(s.replace("’", "'").split()).casefold()


def _numbers(s: str) -> set[str]:
    return {n.replace(",", "").casefold() for n in _NUMBER.findall(s)}


def _words(s: str) -> set[str]:
    return {w.casefold().removesuffix("'s").rstrip("'") for w in _WORD.findall(s.replace("’", "'"))}


def _unsupported(draft, sources: dict[str, str]) -> list[str]:
    """What the draft says that its claims do not back up. Empty means it passed."""
    bad, mine, anyone = [], [], []  # verified quotes: from the applicant's sources, from any source
    for claim in draft.claims:
        quote, source = _flat(claim.text), _flat(sources.get(claim.source_key or "", ""))
        if not quote or not re.search(rf"(?<!\w){re.escape(quote)}(?!\w)", source):
            bad.append(claim.text)
            continue
        anyone.append(claim.text)
        if claim.source_key != "job_post":  # a job's requirements are not the applicant's record
            mine.append(claim.text)
    if not draft.claims:
        bad.append("the whole draft, which names no source")

    text = draft.text.replace("’", "'")
    mine_text, named = " ".join(mine), _words(" ".join(anyone))
    bad += sorted(_numbers(text) - _numbers(mine_text))
    bad += [m[0] for m in _DEGREE.finditer(text) if m[1].casefold() not in _flat(mine_text)]
    lower = {w for s in sources.values() for w in _WORD.findall(s) if w.islower()}
    for m in _WORD.finditer(text):
        word = m[0]
        if word.islower():
            continue
        base = word.casefold().removesuffix("'s").rstrip("'")
        before = text[:m.start()].rstrip(" \t\"'(-*")
        first = not before or before[-1] in ".!?:\n"
        if base in named or base == "i" or base.startswith("i'") or first and (base in _STARTERS or base in lower):
            continue
        bad.append(word)
    return bad


def _units(text: str) -> int:
    return len(text.encode("utf-16-le", "replace")) // 2  # what the browser's maxlength counts


def _over_cap(spent, out_cost, adapter, request, cap) -> bool:
    return spent >= cap or spent + out_cost + adapter.estimate_cost(request) > cap


# ---- drafting ----

def draft_answer(field, *, profile, job_text, resume_text="", adapter, prompt, say, spent, cap,
                 retries=1) -> DraftOutcome:
    def failed(error, message, cost=Decimal(0)):
        say(message)
        return DraftOutcome(error=error, cost=cost)

    asked = f"{field.label}\n{field.help_text}".strip()
    if (field.sensitivity != Sensitivity.NORMAL or _ELIGIBILITY.search(asked)
            or policy.classify(field.label, nearby=field.help_text)[0] != Sensitivity.NORMAL):
        return failed("not_allowed", "I don't draft answers to this kind of question, so please answer it yourself.")
    if adapter is None:
        return failed("no_adapter", "No model is set up, so please write this answer yourself.")

    values, resume, job = _sources(profile, resume_text, job_text)
    request = DraftRequest(
        field_id=field.field_id, question=_scrub(asked, []), profile_keys=list(values),
        profile_values=values, resume_text=resume, job_post=job, max_length=field.max_length)
    sources = {**values, "resume": resume, "job_post": job}
    cost, error, bad, text = Decimal(0), "bad_output", [], None
    for _ in range(retries + 1):
        if _over_cap(spent, cost, adapter, request, cap):
            if not cost:
                return failed("cap", "The spending limit for this application is reached, "
                                     "so please write this answer yourself.")
            break
        reply = adapter.draft_answer(request)
        cost += reply.cost
        draft, bad = reply.result, []
        if reply.error or draft is None or draft.field_id != field.field_id or not draft.text.strip():
            error = reply.error or "bad_output"
            continue
        bad = _unsupported(draft, sources)
        if bad or _SSN.search(draft.text) or _LONG.search(draft.text):
            error = "unsupported"
        elif field.max_length and _units(draft.text.strip()) > field.max_length:
            error = "too_long"
        else:
            text = draft.text.strip()
            break

    if text is None:
        if error == "unsupported" and bad:
            return failed(error, f"I could not find a source for this: {'; '.join(bad[:5])}. Is it true? "
                                 "If so, put it in your own answer.", cost)
        if error == "too_long":
            return failed(error, f"The draft was longer than the {field.max_length} characters this field "
                                 "allows, so please write this answer yourself.", cost)
        return failed(error, "The model did not give a draft I can use, so please write this answer yourself.", cost)
    return _approve(field, text, prompt, say, cost)


def _approve(field, text, prompt, say, cost) -> DraftOutcome:
    def check(value):
        value = clean_required(str(value or ""))
        if field.max_length and _units(value) > field.max_length:
            raise InputError(f"That is longer than the {field.max_length} characters this field allows.")
        return value

    def pick(value):
        if value not in ("Use it", "Change it", "Write my own"):
            raise InputError("Choose Use it, Change it or Write my own.")
        return value

    edited, heading = False, "Here is the draft."
    question = Question(text=f"What should I do with the draft for {field.label or 'this field'}?",
                        kind="choice", options=["Use it", "Change it", "Write my own"],
                        can_skip=not field.required)
    error = ""
    while True:
        say(f"{heading} {text}")
        say(question.text)
        a = prompt.ask(question, error)
        error = ""
        if a.action in ("repeat", "details"):
            continue
        if a.action == "skip" and not field.required:
            return DraftOutcome(action="skip", cost=cost)
        if a.action != "answer":  # stop, closed window, silence
            return DraftOutcome(action="stop", cost=cost)
        try:
            choice = pick(a.value)
        except InputError as e:
            error = str(e)
            say(error)
            continue
        if choice == "Use it":
            return DraftOutcome(text=text, approved=True, cost=cost, action="edited" if edited else "use")
        if choice == "Write my own":
            return DraftOutcome(cost=cost)
        say("Type your text.")
        typed = ask_valid(prompt, Question(text="Type your text.", can_go_back=True), check, say)
        if typed.action == "answer":
            text, edited, heading = typed.value, True, "Your text is:"
        elif typed.action != "back":
            return DraftOutcome(action="stop", cost=cost)


# ---- job post text ----

_JOB = "() => {" + reader._LIB + r"""
const roots = [document], skip = new Set();
for (const r of roots) for (const e of r.querySelectorAll("*")) if (e.shadowRoot) roots.push(e.shadowRoot);
for (const r of roots) for (const c of r.querySelectorAll(CTRL)) {
  for (const a of ["aria-labelledby", "aria-describedby", "aria-errormessage"])
    for (const id of (c.getAttribute(a) || "").split(/\s+/)) { const x = id && r.getElementById(id); if (x) skip.add(x); }
  let box = c;  // the wrapper that holds only this field: its help and echoed value
  for (let i = 0; i < 3; i++) {
    const p = parentOf(box);
    if (!p || /^(form|body|html|main)$/i.test(p.localName) || p.querySelectorAll(CTRL).length > 1
        || p.textContent.length > 300) break;
    box = p;
  }
  skip.add(box);
}
const no = "label,legend,fieldset,noscript,template,iframe,[role=alert],[role=listbox]," + ERR + "," + CTRL;
let out = "";
(function rec(x) {
  for (const n of (x.shadowRoot || x).childNodes) {
    if (n.nodeType === 3) out += n.data;
    else if (n.nodeType === 1 && !SKIP.test(n.localName) && !n.matches(no) && !skip.has(n)
             && !isEditable(n) && (getComputedStyle(n).display === "contents" || !hidden(n))) {
      const block = !/^(inline|contents)/.test(getComputedStyle(n).display);
      if (block) out += "\n";
      rec(n);
      if (block) out += "\n";
    }
  }
})(document.body || document.documentElement);
return out.split("\n").map(T).filter(Boolean).join("\n");
}"""


def job_text(page) -> str:
    """Visible text of the job post: no form controls or their wrappers, at most JOB_TEXT_LIMIT."""
    parts = []
    for frame, _ in reader._frames(page):
        try:
            parts.append(frame.evaluate(_JOB))
        except PlaywrightError:
            continue
    return "\n".join(p for p in parts if p)[:JOB_TEXT_LIMIT]


# ---- unlabeled controls ----

# Marks every filled control, and any text repeating a typed value or an email, for masking.
_FILLED = r"""
attr => {
const all = [];
(function walk(n) { for (const e of n.children) { all.push(e); if (e.shadowRoot) walk(e.shadowRoot); walk(e); } })(document);
const values = [];
for (const e of all) {
  let v = "";
  if (e.matches("input[type=radio],input[type=checkbox]")) v = e.checked ? "on" : "";
  else if (e.matches("[role=radio],[role=checkbox],[role=switch]")) v = e.getAttribute("aria-checked") === "true" ? "on" : "";
  else if (e.matches("input:not([type=button]):not([type=submit]):not([type=reset]):not([type=image]),textarea")) v = e.value;
  else if (e.localName === "select") v = e.value && [...e.selectedOptions].map(o => o.text).join(" ");
  else if (e.matches("[contenteditable]:not([contenteditable=false]),[role=textbox],[role=combobox]")) v = e.value || e.textContent;
  v = String(v || "").trim();
  if (!v) continue;
  e.setAttribute(attr, "");
  for (const l of e.labels || []) if (e.type === "radio" || e.type === "checkbox") l.setAttribute(attr, "");
  if (v.length >= 3 && v !== "on") values.push(v.toLowerCase());
}
for (const e of all) {
  if (/^(script|style|option)$/.test(e.localName)) continue;
  const own = [...e.childNodes].filter(c => c.nodeType === 3).map(c => c.data).join(" ").toLowerCase();
  if (/\S+@\S+\.\S+/.test(own) || values.some(v => own.includes(v))) e.setAttribute(attr, "");
}
}
"""


class _Skip(Exception):
    """The message is the error code."""


def _picture(page, control) -> bytes:
    """A masked crop around the control, or _Skip. Masking and counting are receipt.py's."""
    info = reader.read_page(page, control.page_id)
    if info.page_type in ("sign_in", "review", "confirmation"):
        raise _Skip("page_type")
    if any(f.sensitivity == Sensitivity.USER_ENTERS
           or f.sensitivity != Sensitivity.NORMAL and not f.is_empty for f in info.fields):
        raise _Skip("private")
    by_rule = [f for f in info.fields if f.sensitivity_reason.startswith("rule:") and f.sensitivity != Sensitivity.NORMAL]
    find = reader.find_control if isinstance(control, reader.Control) else reader.find
    target = find(page, control).first
    target.scroll_into_view_if_needed(timeout=2000)
    box = target.bounding_box(timeout=2000)
    if not box:
        raise _Skip("screenshot")
    x, y = page.evaluate("[scrollX, scrollY]")
    left, top = max(0, box["x"] + x - 250), max(0, box["y"] + y - 90)
    clip = {"x": left, "y": top, "width": box["x"] + x + box["width"] + 100 - left,
            "height": box["y"] + y + box["height"] + 40 - top}
    shooter = object.__new__(receipt.Receipt)  # only its masking: no run folder, nothing written
    shooter._attr = f"data-jaf-{secrets.token_hex(4)}"
    try:
        for frame in page.frames:
            frame.evaluate(_FILLED, shooter._attr)
        # review=True: any SSN-shaped number on the page means no picture at all
        return shooter._masked_shot(page, by_rule, True,
                                    lambda **kw: page.screenshot(full_page=True, clip=clip, **kw))
    finally:
        for frame in page.frames:
            frame.evaluate(receipt._UNMARK, shooter._attr)


def label_control(page, field_or_control, *, adapter, prompt, say, spent, cap) -> LabelOutcome:
    item = field_or_control
    is_control = isinstance(item, reader.Control)
    before = Sensitivity.NORMAL if is_control else item.sensitivity
    out = LabelOutcome(sensitivity=before)
    has_label = (item.visible_text or item.accessible_name) if is_control \
        else item.label and item.label_source not in ("placeholder", "none")

    def failed(error, message="I could not get a safe picture of this control, so please look at it yourself."):
        out.error = error
        if message:
            say(message)
        return out

    if has_label:
        return failed("has_label", "")
    if adapter is None:
        return failed("no_adapter", "This control has no label and no model is set up to guess it.")
    if not adapter.supports_images:
        return failed("no_images", "This control has no label and the model cannot read pictures.")
    if spent >= cap:
        return failed("cap", "This control has no label and the spending limit is reached.")
    try:
        image = _picture(page, item)
    except _Skip as e:
        return failed(str(e), "This control has no label, and this page may not be pictured.")
    except Exception:  # Playwright messages can hold page values
        return failed("screenshot")
    sent_id = item.control_id if is_control else item.field_id
    request = LabelRequest(field_id=sent_id, image_png=image)
    if _over_cap(spent, Decimal(0), adapter, request, cap):
        return failed("cap", "This control has no label and the spending limit is reached.")
    reply = adapter.label_control(request)
    out.cost = reply.cost
    result = reply.result
    guess = " ".join(result.label.split())[:100] if result and result.field_id == sent_id else ""
    if reply.error or not guess:
        return failed(reply.error or "bad_output", "This control has no label and the model could not guess one.")
    out.guess = receipt._clean(guess)
    out.sensitivity = policy.raise_sensitivity(before, policy.classify(
        out.guess, autocomplete="" if is_control else item.autocomplete,
        options=() if is_control else item.options)[0])
    question = (f"My guess from a picture is that this control is “{out.guess}”. "
                "It may be wrong. Is that right?")
    say(question)
    if ask_yes_no(prompt, question):
        out.label, out.confirmed = out.guess, True
    return out
