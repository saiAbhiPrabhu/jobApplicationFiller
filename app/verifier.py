"""Reads the page again to decide what really happened. Only this module may say "verified"."""

import os
import re
import time
from collections import Counter

from playwright.sync_api import Error as PlaywrightError

from app.filler import checked_wanted, date_order, date_parts
from app.matcher import resolve_option
from app.reader import (
    _LIB, _POSTAL, _VALUE, FieldGone, PageInfo, _scan, confirmation_info, find, page_changed, read_fields, read_page, wait_settled,
)
from app.schemas import Result, Sensitivity

_MS = 800
_NOTHING_HAPPENED = 5.0

# Returns two booleans only, so it is safe for fields the user enters.
_STATE = "els => {" + _LIB + r"""
if (!els.length) return [false, true];
const filled = els.some(e => ["radio", "checkbox"].includes(e.type) ? e.checked
  : e.type === "file" ? e.files.length > 0
  : "value" in e && e.localName !== "div" ? e.value !== "" : customValue(e) !== "");
const invalid = els.some(e => (e.getAttribute("aria-invalid") || "false") !== "false"
  || (e.willValidate && !e.validity.valid));
return [filled, invalid || errorEls(els).some(e => textOf(e) !== "")];
}"""

# A combobox that stores its choice in a hidden input leaves it empty for typed text.
_UNCHOSEN = """el => {
  const h = el.parentElement.querySelectorAll("input[type=hidden]");
  return h.length === 1 && h[0].value === "";
}"""

# Visible text of the frame, and of the area that belongs to this file input.
_NEAR = """els => {
  const el = els[0], CTRL = "input:not([type=hidden]),select,textarea";
  if (!el) return "";
  let s = "";
  for (let n = el.nextElementSibling; n; n = n.nextElementSibling) {
    if (n.matches(CTRL + ",label") || n.querySelector(CTRL)) break;
    s += "\\n" + n.innerText;
  }
  const p = el.parentElement;
  if (!/^(form|body)$/i.test(p.localName) && p.querySelectorAll(CTRL).length === 1) s += "\\n" + p.innerText;
  return s;
}"""
_BAD = re.compile(r"fail|error|could ?n[o']t|unable|invalid|too (large|big)|not (accepted|allowed|supported)", re.I)
_PENDING = re.compile(r"uploading|processing|scanning", re.I)
_SUCCESS = re.compile(r"upload(ed)? (complete|successful)|successfully (uploaded|attached)|file (uploaded|attached|received)", re.I)


def user_enters_state(page, field) -> tuple[bool, bool]:
    """(is not empty, shows a validation error). The value and error text stay in the page."""
    try:
        filled, error = find(page, field).evaluate_all(_STATE)
    except PlaywrightError:
        raise FieldGone(f"field {field.field_id} not found") from None
    return filled, error


# wording that may mean an application arrived; deliberately wide
_RECEIVED = re.compile(r"thank(s| you)|received|submitted|\bsent\b|confirmation|we( wi|['’])ll be in touch", re.I)
PRIVATE_NOW = "a private number"


def received_lines(page) -> set[str]:
    """Lines that may say something was received. Only for comparing: never say or store them."""
    return {t for _, d in _scan(page) for t in d["lines"] + d["alerts"] if _RECEIVED.search(t)}


def value_now(page, field) -> str | None:
    """What a control holds, hidden or not. None when it can't be read. Never for user_enters."""
    try:
        loc = find(page, field)
        if loc.first.evaluate("e => e.type === 'password'", timeout=_MS):
            return None
        got = loc.evaluate_all(_VALUE, bool(_POSTAL.search(field.label)))
    except (PlaywrightError, FieldGone):
        return None
    if got is None:
        return None
    return PRIVATE_NOW if got.get("private") else got["value"]


def _squash(s):
    return " ".join(str(s).split())


def _link(s):
    return re.sub(r"^(https?://)?(www\.)?", "", s.strip(), flags=re.I).rstrip("/")


def _same_phone(want, got, has_code_control):
    w, g = re.sub(r"\D", "", want), re.sub(r"\D", "", got)
    if w == g:
        return bool(w)
    extra = len(w) - len(g)
    coded = want.strip().startswith("+") or (extra == 1 and w.startswith("1"))
    return has_code_control and coded and 1 <= extra <= 3 and len(g) >= 7 and w.endswith(g)


def _matches(loc, field, now, others, intended) -> bool:
    got = now.current_value or ""
    if field.kind == "checkbox":
        want = checked_wanted(intended)
        return want is not None and (got == "checked") == want
    if field.kind in ("select", "radio", "combobox"):
        if field.kind == "combobox" and loc.evaluate(_UNCHOSEN, timeout=_MS):
            return False
        return bool(got) and resolve_option(str(intended), [got]) == got
    input_type, placeholder = loc.evaluate(
        "e => [e.localName === 'input' ? e.type : '', e.getAttribute('placeholder') || '']", timeout=_MS)
    if field.kind == "date":
        shown = date_order(input_type, field, placeholder)
        if shown is None:
            return False
        want, have = date_parts(intended, shown[0]), date_parts(got, shown[0])
        return bool(want and have) and all(k in want and want[k] == have.get(k) for k in shown[0])
    want, label = str(intended), field.label.lower()
    tokens = field.autocomplete.lower().split()
    if input_type == "tel" or "tel" in tokens or "tel-national" in tokens or re.search(r"\b(phone|mobile)\b", label):
        code = any("tel-country-code" in f.autocomplete
                   or re.search(r"\b(country|dial(l?ing)?|phone|calling) code\b", f.label, re.I) for f in others)
        return _same_phone(want, got, code)
    if input_type == "email" or "email" in tokens or re.search(r"\be-?mail\b", label):
        return _squash(want).casefold() == _squash(got).casefold()
    if input_type == "url" or re.search(r"linked ?in|git ?hub|website|portfolio|\burl\b", label):
        return _link(want) == _link(got)
    return _squash(want) == _squash(got)


_MONTH_NAMES = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def _date_numbers(text):
    text = re.sub(r"[a-z]+", lambda m: f" {_MONTH_NAMES.index(m[0][:3]) + 1} " if m[0][:3] in _MONTH_NAMES else " ",
                  text.lower())
    return {int(n) for n in re.findall(r"\d+", text)}


def _shown_same(field, want, shown) -> bool:
    """Is this answer what a review page shows? Sites reformat, so this is looser than a field check."""
    w, s = (" ".join(re.sub(r"[\W_]+", " ", t).casefold().split()) for t in (want, shown))
    if w and f" {w} " in f" {s} " or _link(want).casefold() == _link(shown).casefold():
        return True
    if field.kind == "date" or re.fullmatch(r"\d{4}-\d{2}(-\d{2})?", want):
        have = _date_numbers(shown)  # the site may leave out the day
        return bool(have) and max(have) > 31 and have <= _date_numbers(want)
    if re.search(r"\b(phone|mobile|tel\w*)\b", f"{field.label} {field.autocomplete}", re.I):
        return _same_phone(want, shown, False)
    return resolve_option(want, [shown]) is not None


def review_differences(page, answers) -> list[tuple]:
    """(answer, what the review page shows) for each answer shown differently. answers: dicts with
    label, value and field. An answer the page does not show is left out."""
    lines = []
    for frame in page.frames:
        try:
            text = frame.locator("body").inner_text(timeout=_MS)
        except PlaywrightError:
            continue
        lines += [t for t in map(_squash, re.split(r"[\n\t]+", text)) if t and t.lower() not in ("edit", "change")]

    def name(text):
        return _squash(text).rstrip(" *:").casefold()

    labels, shown = {name(a["label"]) for a in answers}, {}
    for i, line in enumerate(lines):
        head, _, tail = line.partition(":")
        label = next((x for x in (name(line), name(head)) if x in labels), None)
        if label is None:
            continue
        value = tail.strip()
        if not value and i + 1 < len(lines) and name(lines[i + 1].partition(":")[0]) not in labels:
            value = lines[i + 1]
        shown.setdefault(label, []).append(value)
    everything = _squash(" ".join(lines))
    out = []
    for a in answers:
        seen, want = shown.get(name(a["label"])), str(a["value"])
        if a["field"].kind == "file":
            want = os.path.basename(want)
        if seen and not any(_shown_same(a["field"], want, s) for s in seen) and not (
                len(want) > 40 and _squash(want) in everything):  # a long answer runs over several lines
            out.append((a, seen[0]))
    return out


def _frame(page, field):
    frame = page.main_frame
    for i in field.frame_path:
        frame = frame.child_frames[i]
    return frame


def _lines_naming(text, name):
    rx = re.compile(rf"(?<![\w./\\-]){re.escape(name)}(?![\w-])")
    return [line for line in text.splitlines() if name and rx.search(line)]


def file_lines(page, field, path) -> list[str]:
    """Lines that name this file before it is uploaded, so they prove nothing afterwards."""
    try:
        return _lines_naming(_frame(page, field).locator("body").inner_text(timeout=_MS), os.path.basename(str(path)))
    except (PlaywrightError, IndexError):
        return []


def verify_field(page, field, intended, *, timeout=None, attempts=1, answered_by=None,
                 should_stop=lambda: False, already=()) -> Result:
    """already: for a file, what file_lines gave before the upload."""
    def result(status, *evidence):
        return Result(field_id=field.field_id, status=status, evidence=list(evidence),
                      attempts=attempts, answered_by=answered_by)

    if field.sensitivity == Sensitivity.USER_ENTERS or should_stop():
        return result("could_not_confirm")
    try:
        if field.kind == "file":
            return _verify_upload(page, field, str(intended), timeout or 30.0, should_stop, result, already)
        end = time.monotonic() + (timeout or 5.0)
        find(page, field).evaluate_all("els => { if (els[0]) { els[0].focus(); els[0].blur(); } }")
        # a script can clear a value without touching the DOM, so give it the 500 ms first
        page.wait_for_timeout(500)
        if not wait_settled(page, max(end - time.monotonic(), 0), should_stop):
            return result("could_not_confirm", "page_not_settled")
        if should_stop():
            return result("could_not_confirm")
        fields, _ = read_fields(page, field.page_id)
        # digits are left out: a label may hold a character counter
        who = lambda f: (f.frame_path, f.locator, f.kind, re.sub(r"\d+", "", f.label))
        same = [f for f in fields if who(f) == who(field)]
        if len(same) != 1 or same[0].sensitivity == Sensitivity.USER_ENTERS:
            return result("could_not_confirm", "control_gone")
        loc = find(page, same[0])
        matched = _matches(loc.first, field, same[0], fields, intended)
        _, error = loc.evaluate_all(_STATE)
    except (PlaywrightError, FieldGone, IndexError):
        return result("could_not_confirm", "control_gone")
    if not matched:
        return result("failed", "value_mismatch")
    if error:
        return result("failed", "value_read_back", "error_present")
    return result("verified", "value_read_back", "no_error_present")


def _verify_upload(page, field, path, limit, should_stop, result, already):
    """Only what the page shows counts; the input's own file list proves nothing."""
    name = os.path.basename(path)
    end = time.monotonic() + limit
    while time.monotonic() < end and not should_stop():
        if not wait_settled(page, max(end - time.monotonic(), 0), should_stop):
            break
        frame = _frame(page, field)
        text = frame.locator("body").inner_text(timeout=_MS)
        loc = frame.locator(field.locator)
        near = loc.evaluate_all(_NEAR)
        lines = list((Counter(_lines_naming(text, name)) - Counter(already)).elements())
        if _BAD.search(near.replace(name, "")) or any(_BAD.search(l.replace(name, "")) for l in lines):
            return result("failed", "upload_error_shown")
        if not any(_PENDING.search(l.replace(name, "")) for l in lines + near.splitlines()):
            shown = "file_name_shown" if lines else "success_message_shown" if _SUCCESS.search(near) else None
            if shown:
                if loc.count() == 1 and loc.evaluate_all(_STATE)[1]:
                    return result("failed", shown, "error_present")
                return result("verified", shown, "no_error_present")
        page.wait_for_timeout(200)
    return result("could_not_confirm", "upload_not_confirmed")


# ---- pages ----

def _errors(info):
    return set(info.page_errors) | {(f.label, f.error_text) for f in info.fields if f.error_text}


def verify_advance(page, before, page_id, *, timeout=30.0,
                   should_stop=lambda: False) -> tuple[Result, PageInfo]:
    end, quiet_since, now = time.monotonic() + timeout, None, before

    def result(status, *evidence):
        return Result(field_id=before.page_id, status=status, evidence=list(evidence)), now

    try:
        while True:
            settled = wait_settled(page, max(end - time.monotonic(), 0), should_stop)
            now = read_page(page, page_id)
            if not settled:
                return result("could_not_confirm")
            if _errors(now) - _errors(before):
                return result("failed", "errors_shown")
            quiet_since = quiet_since or time.monotonic()
            waited = time.monotonic() - quiet_since >= _NOTHING_HAPPENED
            # a page read in mid-navigation comes back empty, and a bare heading may be a loading page
            if (now.fields or now.controls or now.heading and waited) and page_changed(before, now):
                return result("verified", "new_step")
            if waited:
                # errors left over from an earlier try count only once nothing else happens
                return result("failed", "errors_shown") if _errors(now) else result("could_not_confirm")
            page.wait_for_timeout(200)
    except PlaywrightError:
        return result("could_not_confirm")


def verify_submission(page, before, page_id, *, timeout=30.0,
                      should_stop=lambda: False) -> tuple[Result, PageInfo, str, str]:
    """Only the page's own confirmation counts, never the click."""
    end, now = time.monotonic() + timeout, before

    def result(status, *evidence, text="", number=""):
        return Result(field_id=before.page_id, status=status, evidence=list(evidence)), now, text, number

    try:
        while True:
            settled = wait_settled(page, max(end - time.monotonic(), 0), should_stop)
            # a confirmation is a clear signal even on a page that never stops moving
            confirmed, text, number = confirmation_info(page)
            now = read_page(page, page_id)
            if confirmed:
                return result("verified", "confirmation_text", *["confirmation_number"] * bool(number),
                              text=text, number=number)
            if _errors(now) - _errors(before):
                return result("failed", "errors_shown")
            if not settled:
                return result("could_not_confirm")
            # "new_step" lets the caller treat the press as an advance, so a bare thank-you
            # or sign-in page must not count
            is_step = now.page_type != "sign_in" and (
                now.fields or any(c.role in ("next", "submit") for c in now.controls))
            if is_step and page_changed(before, now):
                return result("could_not_confirm", "new_step")
            page.wait_for_timeout(200)
    except PlaywrightError:
        return result("could_not_confirm")
