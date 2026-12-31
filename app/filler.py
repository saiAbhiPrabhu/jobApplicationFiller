"""Enters one value into one field, one handler per kind, and presses one control.
Never claims success: verifier.py decides.

Nothing here presses Enter, and fill never presses Next or Submit: only press does, with the
user's approval token. Exceptions carry a reason code (and the field id) only.
"""

import os
import re
import time
from datetime import date

from playwright.sync_api import Error as PlaywrightError

from app.guard import Guard
from app.matcher import resolve_option
from app.policy import PolicyError, classify_control
from app.reader import FieldGone, find, find_control, find_option
from app.schemas import Sensitivity

_MS = 800  # no single browser call may block longer
_OPTIONS_LIMIT = 5.0
_HOLD_MS = 300  # how long the submit guard stays on after the last action
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]+")  # typed, \r \n and \t are Enter and Tab keys


class FillError(Exception):
    def __init__(self, reason: str, field_id: str):
        super().__init__(f"{reason}: {field_id}")
        self.reason, self.field_id = reason, field_id


class PressError(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# The prototype setter bypasses React's value tracker, so React sees the input event.
_SET = """(el, v) => {
  const p = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype
    : el instanceof HTMLInputElement ? HTMLInputElement.prototype : null;
  if (!p || el.disabled || el.readOnly) return false;
  Object.getOwnPropertyDescriptor(p, "value").set.call(el, v);
  for (const t of ["input", "change", "focusin", "focusout"]) el.dispatchEvent(new Event(t, {bubbles: true}));
  return true;
}"""


def fill(page, field, value, *, gate, token, fingerprint, second_try=False, should_stop=lambda: False):
    if token is None:
        raise PolicyError("approval is missing")
    gate.consume(token, "fill", field.field_id, fingerprint)
    fid = field.field_id
    if field.sensitivity == Sensitivity.USER_ENTERS or field.disabled or field.kind not in _HANDLERS:
        raise FillError("ask_user", fid)

    def act(fn):
        """Every page action goes through here: stop check first, no Playwright text let out."""
        if should_stop():
            raise FillError("stopped", fid)
        try:
            return fn()
        except (PlaywrightError, FieldGone):
            raise FillError("gone", fid) from None

    guard = Guard()
    try:
        act(lambda: guard.arm(page.frames))
        _HANDLERS[field.kind](page, field, value, act, second_try)
    finally:
        guard.release(page, _HOLD_MS)
        if guard.blocked:  # outranks whatever else went wrong: the user has to be asked
            raise FillError("tried_to_submit", fid) from None


_ACTION = {"next": "advance", "submit": "submit", "uncertain": "submit", "start": "submit"}
_DISABLED = "e => e.matches(':disabled') || e.getAttribute('aria-disabled') === 'true'"


def _ready(page, control, should_stop):
    """The same, enabled control that was read, or PressError."""
    try:
        loc = find_control(page, control)
        disabled = loc.evaluate(_DISABLED, timeout=_MS)
    except (PlaywrightError, FieldGone):
        raise PressError("gone") from None
    if disabled:
        raise PressError("disabled")
    if should_stop():
        raise PressError("stopped")
    return loc


def _click_once(loc):
    try:
        loc.click(timeout=_MS)
    except PlaywrightError:  # the click may have landed, so it is never repeated
        raise PressError("click_unclear") from None


def press(page, control, *, gate, token, fingerprint, answers=None, before_click=None,
          should_stop=lambda: False) -> None:
    """One approved click on a forward control. before_click runs after the token is used up;
    if it raises, nothing is clicked."""
    action = _ACTION.get(control.role)
    if action is None:
        raise PressError("not_forward")
    if token is None:
        raise PolicyError("approval is missing")
    loc = _ready(page, control, should_stop)
    gate.consume(token, action, control.control_id, fingerprint, answers)
    if before_click:
        before_click()
    _click_once(loc)


# Would a click on el send a form: itself, a button or label around it, or a button inside it.
_SENDS = """el => {
  const sends = n => (n.localName === "button" || n.localName === "input")
    && (n.type === "submit" || n.type === "image") && !!n.form;
  for (let n = el; n; n = n.assignedSlot || n.parentElement || n.getRootNode().host)
    if (sends(n) || (n.localName === "label" && n.control && sends(n.control))) return true;
  const inside = r => [...r.children].some(c => sends(c) || inside(c) || !!c.shadowRoot && inside(c.shadowRoot));
  return inside(el) || !!el.shadowRoot && inside(el.shadowRoot);
}"""


def press_plain(page, control, *, should_stop=lambda: False) -> None:
    """One click on a control that moves no form forward, such as Add another job."""
    # "uncertain" is classify_control's answer when neither text holds a Submit or Next word
    words = classify_control(control.visible_text, control.accessible_name, page_type="step")
    if control.role != "other" or words != "uncertain":
        raise PressError("not_forward")
    loc = _ready(page, control, should_stop)
    guard = Guard()
    try:
        if loc.evaluate(_SENDS, timeout=_MS):
            raise PressError("would_submit")
        guard.arm(page.frames)
        _click_once(loc)
    except PlaywrightError:
        raise PressError("gone") from None
    finally:
        guard.release(page, _HOLD_MS)
        if guard.blocked:
            raise PressError("tried_to_submit") from None


def _type_text(loc, value, act, second_try, fid):
    if second_try:
        act(lambda: loc.fill(value, timeout=_MS))
        act(lambda: loc.blur(timeout=_MS))
    elif not act(lambda: loc.evaluate(_SET, value, timeout=_MS)):
        raise FillError("ask_user", fid)


def _text(page, field, value, act, second_try):
    if not isinstance(value, str):
        raise FillError("ask_user", field.field_id)
    if field.max_length and len(value) > field.max_length:
        raise FillError("too_long", field.field_id)
    _type_text(act(lambda: find(page, field)), value, act, second_try, field.field_id)


def _option(field, value):
    if not field.options:
        raise FillError("no_options", field.field_id)
    option = resolve_option(str(value), field.options)
    if option is None:
        raise FillError("not_offered", field.field_id)
    return option


def _select(page, field, value, act, second_try):
    option = _option(field, value)
    loc = act(lambda: find(page, field))
    if not second_try:
        act(lambda: loc.select_option(label=option, timeout=_MS))
        return
    act(lambda: loc.evaluate("""(el, label) => {
      const i = [...el.options].findIndex(o => (o.label || o.text).replace(/\\s+/g, " ").trim() === label);
      if (i < 0) return;
      el.selectedIndex = i;
      for (const t of ["input", "change", "focusout"]) el.dispatchEvent(new Event(t, {bubbles: true}));
    }""", option, timeout=_MS))


def _set_checked(loc, want, act, second_try):
    if second_try:
        if act(lambda: loc.is_checked(timeout=_MS)) != want:
            act(lambda: loc.evaluate("e => e.click()", timeout=_MS))
    elif act(loc.is_visible):
        act(lambda: loc.set_checked(want, timeout=_MS))
    elif act(lambda: loc.is_checked(timeout=_MS)) != want:
        label = act(lambda: loc.evaluate_handle(
            "e => [...(e.labels || [])].find(l => l.getClientRects().length) || e", timeout=_MS)).as_element()
        act(lambda: label.click(timeout=_MS))


def _radio(page, field, value, act, second_try):
    option = _option(field, value)
    _set_checked(act(lambda: find_option(page, field, option)), True, act, second_try)


def checked_wanted(value) -> bool | None:
    return {"yes": True, "true": True, "checked": True, "no": False, "false": False,
            "unchecked": False}.get(str(value).strip().lower())


def _checkbox(page, field, value, act, second_try):
    want = checked_wanted(value)
    if want is None:
        raise FillError("ask_user", field.field_id)
    _set_checked(act(lambda: find(page, field)), want, act, second_try)


def _combobox(page, field, value, act, second_try):
    fid, value = field.field_id, _CONTROL_CHARS.sub(" ", str(value)).strip()
    loc = act(lambda: find(page, field))
    if act(lambda: loc.get_attribute("list", timeout=_MS)):  # datalist options cannot be clicked
        _type_text(loc, _option(field, value), act, True, fid)
        return
    frame = act(lambda: loc.element_handle(timeout=_MS)).owner_frame()
    typable = act(lambda: loc.evaluate("e => e.matches('input,textarea')", timeout=_MS))
    act(lambda: loc.focus(timeout=_MS))
    if not typable:
        act(lambda: loc.click(timeout=_MS))
    elif second_try:
        act(lambda: loc.fill(value, timeout=_MS))
    else:
        act(lambda: loc.fill("", timeout=_MS))
        act(lambda: loc.press_sequentially(value, timeout=_MS))
    end, seen = time.monotonic() + _OPTIONS_LIMIT, False
    while time.monotonic() < end:
        owned = act(lambda: loc.get_attribute("aria-controls", timeout=_MS)
                    or loc.get_attribute("aria-owns", timeout=_MS))
        scope = f'[id="{owned.split()[0]}"] ' if owned and owned.strip() else ""
        options = frame.locator(scope + "[role=option]:visible")
        texts = act(options.all_inner_texts)
        seen = seen or bool(texts)
        match = resolve_option(value, texts)
        if match is not None:
            act(lambda: options.nth(texts.index(match)).click(timeout=_MS))
            act(lambda: loc.blur(timeout=_MS))
            return
        act(lambda: page.wait_for_timeout(100))
    if typable:  # typed text left behind could pass for a choice
        act(lambda: loc.fill("", timeout=_MS))
    act(lambda: loc.blur(timeout=_MS))
    raise FillError("not_offered" if seen else "no_options", fid)


# ---- dates ----

_SHOWN = re.compile(r"\b(?:(MM)([/.-])(DD)\2(YYYY)|(DD)([/.-])(MM)\6(YYYY)|(YYYY)([/.-])(MM)\10(DD)|(MM)([/.-])(YYYY))\b", re.I)


def date_order(input_type, field, placeholder):
    """("ymd"-style order, separator) as the page shows it, or None if it does not say which is which."""
    if input_type in ("date", "month"):
        return ("ymd" if input_type == "date" else "ym"), "-"
    if input_type not in ("text", ""):
        return None
    found = set()
    for m in _SHOWN.finditer(" ".join([placeholder, field.help_text, field.label])):
        parts = [g for g in m.groups() if g]
        found.add(("".join(p[0].lower() for p in (parts[0], parts[2], *parts[3:])), parts[1]))
    return found.pop() if len(found) == 1 else None


def date_parts(text, order):
    """{"y", "m", "d"?} from an ISO value, or from text written in the page's own order."""
    text = str(text).strip()
    if iso := re.fullmatch(r"(\d{4})-(\d{1,2})(?:-(\d{1,2}))?", text):
        parts = {k: int(v) for k, v in zip("ymd", iso.groups()) if v}
    else:
        bits = re.split(r"[/.-]", text)
        if len(bits) != len(order) or not all(b.isdigit() for b in bits) or len(bits[order.index("y")]) != 4:
            return None
        parts = {k: int(v) for k, v in zip(order, bits)}
    try:
        date(parts["y"], parts["m"], parts.get("d", 1))
    except ValueError:
        return None
    return parts


# One step per call: open the picker, move one month, or pick the day. Only type=button
# controls are clicked, and month arrows only inside the grid, so no form is moved on.
_CALENDAR = r"""(el, [y, m, d, mayOpen]) => {
  const MONTHS = "january february march april may june july august september october november december".split(" ");
  const TITLE = new RegExp("\\b(" + MONTHS.join("|") + ")\\s+(\\d{4})\\b", "i");
  const buttons = n => [...n.querySelectorAll("button,[role=button],[role=gridcell]")]
    .filter(b => (b.localName !== "button" || b.type === "button") && !b.disabled
      && b.getAttribute("aria-disabled") !== "true" && b.getClientRects().length);
  const name = b => (b.getAttribute("aria-label") || b.textContent || b.title || "").trim();
  let box = el.parentElement;
  for (let i = 0; box && i < 3 && !/^(form|body)$/i.test(box.localName); i++, box = box.parentElement) {
    const grid = [...box.querySelectorAll("*")].reverse().find(n => n.getClientRects().length
      && TITLE.test(n.textContent) && buttons(n).filter(b => /^\d{1,2}$/.test(b.textContent.trim())).length >= 28);
    if (grid) {
      const t = TITLE.exec(grid.textContent);
      const diff = (y - t[2]) * 12 + (m - 1 - MONTHS.indexOf(t[1].toLowerCase()));
      const hits = buttons(grid).filter(diff === 0 ? b => b.textContent.trim() === String(d)
        : b => (diff < 0 ? /^[<‹«]$|prev/i : /^[>›»]$|next/i).test(name(b)));
      if (hits.length !== 1) return "fail";
      hits[0].click();
      return diff === 0 ? "done" : "moved";
    }
    const opener = buttons(box).find(b => /calendar|date ?picker|choose (a )?date/i.test(name(b)));
    if (opener) { if (mayOpen) opener.click(); return mayOpen ? "opened" : "wait"; }
  }
  return "none";
}"""


def _calendar(page, loc, parts, act) -> bool:
    # shortcut: finds pickers next to the input with an English month title; ones drawn
    # elsewhere in the page fall through to asking the user.
    opened, waits = False, 0
    for _ in range(240):
        step = act(lambda: loc.evaluate(
            _CALENDAR, [parts["y"], parts["m"], parts["d"], not opened], timeout=_MS))
        if step == "done":
            return True
        if step in ("fail", "none") or waits > 20:
            return False
        opened = opened or step == "opened"
        waits += step == "wait"
        act(lambda: page.wait_for_timeout(50))
    return False


def _date(page, field, value, act, second_try):
    fid = field.field_id
    loc = act(lambda: find(page, field))
    input_type, placeholder = act(lambda: loc.evaluate(
        "e => [e.localName === 'input' ? e.type : '', e.getAttribute('placeholder') || '']", timeout=_MS))
    shown = date_order(input_type, field, placeholder)
    if shown is None:
        raise FillError("ask_user", fid)
    order, sep = shown
    parts = date_parts(value, order)
    if parts is None or not set(order) <= set(parts):  # a missing day is never made up
        raise FillError("ask_user", fid)
    text = sep.join(f"{parts[k]:0{4 if k == 'y' else 2}d}" for k in order)
    if input_type in ("date", "month"):
        if second_try:
            _type_text(loc, text, act, False, fid)
        else:
            act(lambda: loc.fill(text, timeout=_MS))
        return
    pickable = "d" in order
    if second_try and pickable and _calendar(page, loc, parts, act):
        return
    editable = act(lambda: loc.is_editable(timeout=_MS))
    if editable:
        _type_text(loc, text, act, second_try, fid)
        if act(lambda: loc.input_value(timeout=_MS)) == text:
            return
    if not (pickable and _calendar(page, loc, parts, act)):
        raise FillError("ask_user", fid)


def _file(page, field, value, act, second_try):
    path = str(value)
    if not os.path.isfile(path):
        raise FillError("file_missing", field.field_id)
    loc = act(lambda: find(page, field))
    if act(lambda: loc.evaluate("e => e.matches('input[type=file]')", timeout=_MS)):
        if second_try:  # clear first, so choosing the same file fires change again
            act(lambda: loc.set_input_files([], timeout=_MS))
        act(lambda: loc.set_input_files(path, timeout=_MS))
        return
    if act(lambda: loc.evaluate("e => e.localName === 'button' && e.type === 'submit'", timeout=_MS)):
        raise FillError("ask_user", field.field_id)

    def choose():
        with page.expect_file_chooser(timeout=_MS) as chooser:
            loc.click(timeout=_MS)
        chooser.value.set_files(path, timeout=_MS)

    act(choose)


_HANDLERS = {
    "text": _text, "long_text": _text, "select": _select, "combobox": _combobox,
    "radio": _radio, "checkbox": _checkbox, "date": _date, "file": _file,
}
