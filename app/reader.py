"""Reads form fields from a Playwright page: main frame, iframes and open shadow DOM.

Privacy order: the first in-page pass returns metadata only (no values, no error text).
Python classifies each field with app.policy.classify. Only then does a second pass
fetch current_value and error_text, and never for user_enters fields.
No page.content(), aria_snapshot() or accessibility-tree dumps are used.

shortcut: a single browser call cannot be cancelled from Python (sync Playwright), so
the 800 ms bound relies on the in-page scripts being cheap; upgrade to a worker if a
page script can hang the renderer.
shortcut: iframe fields come right after their parent frame's fields, not at the
iframe's position; mutation tracking covers the document, not shadow roots.
"""

import time

from playwright.sync_api import Error as PlaywrightError

from app.policy import classify
from app.schemas import Field, Sensitivity

class FieldGone(Exception):
    """The control is missing or ambiguous. The message never holds page values."""


# Records hosts whose attachShadow is called with mode closed. Behaviour is unchanged:
# the original runs first and its result or error passes straight through.
# Also starts the mutation clock used by wait_settled.
_MUTATION = r"""
if (!window.__jafM) {
  Object.defineProperty(window, "__jafM", {value: {t: performance.now()}, enumerable: false});
  new MutationObserver(() => { window.__jafM.t = performance.now(); })
    .observe(document, {childList: true, attributes: true, characterData: true, subtree: true});
}
"""
_INIT = r"""
(() => {
  const hosts = [];
  Element.prototype.attachShadow = new Proxy(Element.prototype.attachShadow, {
    apply(target, self, args) {
      const result = Reflect.apply(target, self, args);
      if (args[0] && args[0].mode === "closed") hosts.push(new WeakRef(self));
      return result;
    }
  });
  Object.defineProperty(window, "__jafClosed", {enumerable: false, value: () =>
    hosts.map(w => w.deref()).filter(h => h && h.isConnected)
      .map(h => h.localName + (h.id ? "#" + h.id : ""))});
})();
""" + "(() => {" + _MUTATION + "})();"


def install(context):
    context.add_init_script(_INIT)


# Helpers shared by every in-page script. No values are read here.
_LIB = r"""
const C = s => (s || "").replace(/\s+/g, " ").trim();
// second privacy barrier: a number shaped like an SSN never leaves the page as page text
const T = s => C(s).replace(/\b\d{3}[- ]?\d{2}[- ]?\d{4}\b/g, "[number hidden]");
const esc = s => s.replace(/["\\]/g, "\\$&");
const parentOf = n => n.parentNode instanceof ShadowRoot ? n.parentNode.host : n.parentElement;
const SKIP = /^(input|select|textarea|button|script|style)$/i;
const ERR = ".error,.err,.field-error,.invalid-feedback,[role=alert],[class*=error]";
const CTRL = "input:not([type=hidden]),select,textarea,[contenteditable],[role=textbox],[role=combobox]";
const ERRSET = new Set();  // elements an invalid control links to as its error
for (const c of document.querySelectorAll("[aria-invalid=true],[aria-errormessage]")) {
  const ids = (c.getAttribute("aria-errormessage") || "") + " "
    + (c.getAttribute("aria-invalid") === "true" ? c.getAttribute("aria-describedby") || "" : "");
  ids.split(/\s+/).filter(Boolean).forEach(i => { const e = c.getRootNode().getElementById(i); if (e) ERRSET.add(e); });
}
const isErr = e => e.matches(ERR) || ERRSET.has(e);
const isEditable = e => ["", "true", "plaintext-only"].includes(e.getAttribute("contenteditable"))
  || ["textbox", "combobox", "searchbox"].includes(e.getAttribute("role"));
function textOf(n, raw) {  // no controls, editable content or error text, so no typed value leaks
  let s = "";
  (function rec(x) {
    for (const c of x.childNodes) {
      if (c.nodeType === 3) s += c.data;
      else if (c.nodeType === 1 && !SKIP.test(c.localName) && !isEditable(c) && !isErr(c)) { rec(c); s += " "; }
    }
  })(n);
  return raw ? T(s) : T(s).replace(/\s*\*+$/, "");
}
function hidden(el) {  // true when a user could not see or use it; document coordinates only
  const r = el.getBoundingClientRect();
  if (r.width <= 1 || r.height <= 1) return true;
  if (r.right + scrollX <= 0 || r.bottom + scrollY <= 0) return true;
  if (r.left + scrollX >= innerWidth + 2000) return true;  // pushed far right, where nobody scrolls
  const cs = getComputedStyle(el);
  if (cs.visibility !== "visible") return true;
  if (/^rect\(0(px)?,? 0(px)?,? 0(px)?,? 0(px)?\)$/.test(cs.clip)) return true;
  for (let n = el; n; n = parentOf(n)) {
    const s = getComputedStyle(n);
    if (s.display === "none" || parseFloat(s.opacity) < 0.01) return true;
    const ins = /^inset\(\s*([\d.]+)%/.exec(s.clipPath);
    if ((ins && +ins[1] >= 50) || /^circle\(\s*0(px|%)?[\s)]/.test(s.clipPath)) return true;
    if (n.getAttribute("aria-hidden") === "true") return true;
    if (n !== el && /hidden|clip/.test(s.overflowX + s.overflowY)) {
      const b = n.getBoundingClientRect();
      if (b.width <= 0 || b.height <= 0 || r.right <= b.left || r.left >= b.right
          || r.bottom <= b.top || r.top >= b.bottom) return true;
    }
  }
  return false;
}
function labelInfo(el, nb) {  // accessible-name order; placeholder is last and weak
  const R = el.getRootNode();
  const by = (el.getAttribute("aria-labelledby") || "").split(/\s+/).filter(Boolean)
    .map(i => R.getElementById(i)).filter(Boolean).map(textOf).join(" ").trim();
  if (by) return {label: by, source: "aria_labelledby"};
  const al = T(el.getAttribute("aria-label"));
  if (al) return {label: al, source: "aria_label"};
  const ls = [...(el.labels || [])].map(textOf).filter(Boolean).join(" ");
  if (ls) return {label: ls, source: "label_element"};
  const ti = T(el.getAttribute("title"));
  if (ti) return {label: ti, source: "title"};
  if (nb) return {label: nb, source: "nearby_text"};
  const ph = T(el.getAttribute("placeholder") || el.getAttribute("aria-placeholder"));
  if (ph) return {label: ph, source: "placeholder"};
  return {label: "", source: "none"};
}
function described(el) {
  const R = el.getRootNode();
  return (el.getAttribute("aria-describedby") || "").split(/\s+/).filter(Boolean)
    .map(i => R.getElementById(i)).filter(Boolean);
}
function errorEls(els) {
  const el = els[0], R = el.getRootNode(), out = new Set();
  (el.getAttribute("aria-errormessage") || "").split(/\s+/).filter(Boolean)
    .forEach(i => { const e = R.getElementById(i); if (e) out.add(e); });
  if (el.getAttribute("aria-invalid") === "true") described(el).forEach(e => out.add(e));
  for (const n of [el, parentOf(el), el.closest("fieldset")]) {
    const s = n && n.nextElementSibling;
    if (s && s.matches(ERR)) out.add(s);
  }
  // largest ancestor (up to 4 levels, below form/body) holding no other field's controls
  let box = null, n = el;
  for (let i = 0; i < 4; i++) {
    const p = parentOf(n);
    if (!p || /^(form|body|html|main)$/i.test(p.localName) || [...p.querySelectorAll(CTRL)].some(x => !els.includes(x))) break;
    box = n = p;
  }
  if (box) box.querySelectorAll(ERR).forEach(e => out.add(e));
  return [...out].filter(e => !hidden(e) && !e.querySelector(CTRL));
}
function rawLabels(el) {  // label texts that keep a trailing * for the required test
  const R = el.getRootNode();
  const lg = el.localName === "fieldset" ? el.querySelector(":scope > legend") : null;
  return [...(el.getAttribute("aria-labelledby") || "").split(/\s+/).filter(Boolean)
    .map(i => R.getElementById(i)).filter(Boolean), ...(el.labels || []), ...(lg ? [lg] : [])]
    .map(e => textOf(e, true)).concat(el.getAttribute("aria-label") || "");
}
function customValue(el) {  // value of a control that is not input, select or textarea
  const role = el.getAttribute("role");
  if (["radio", "checkbox", "switch"].includes(role)) return el.getAttribute("aria-checked") === "true" ? "checked" : "";
  if (["slider", "spinbutton"].includes(role)) return el.getAttribute("aria-valuenow") || "";
  const t = C(el.textContent);
  return role === "combobox" && /^((please )?(select|choose)\b.*|-+)$/i.test(t) ? "" : t;  // "Select..." is no answer
}
const markedRequired = el => rawLabels(el).some(t => /\*$/.test(t) || /\(required\)/i.test(t));
"""

# Pass 1: metadata only. Returns {items, closed}.
_WALK = (
    "() => {" + _LIB + r"""
const roots = [document], items = [];
let sec = "", counts = {}, secIdx = 0;
const TYPES = {checkbox: "checkbox", radio: "radio", file: "file", textarea: "long_text",
  date: "date", "datetime-local": "date", month: "date", week: "date", time: "date",
  range: "unknown", color: "unknown"};
function kindOf(el) {
  const tag = el.localName, role = el.getAttribute("role");
  if (tag === "input") {
    const t = el.type;
    if (["hidden", "submit", "button", "reset", "image"].includes(t)) return null;
    if (TYPES[t]) return TYPES[t];
    if (role === "combobox" || el.hasAttribute("list") || el.hasAttribute("aria-autocomplete")) return "combobox";
    return "text";
  }
  if (tag === "textarea") return "long_text";
  if (tag === "select") return "select";
  if (role === "combobox") return el.querySelector("input,textarea,select") ? null : "combobox";
  const ce = el.getAttribute("contenteditable");
  if (ce === "" || ce === "true" || ce === "plaintext-only") return "unknown";
  if (["textbox", "searchbox", "listbox", "radio", "checkbox", "switch", "slider", "spinbutton"].includes(role)
      && el.hasAttribute("tabindex") && el.tabIndex >= 0) return "unknown";
  return null;
}
function labelVisible(el) {
  return [...(el.labels || [])].some(l => !hidden(l));
}
function walk(n) {
  if (n.nodeType === 1) {
    const tag = n.localName;
    if (tag === "script" || tag === "style" || tag === "template") return;
    const isLegend = tag === "legend" && !(n.parentElement && n.parentElement.querySelector("input[type=radio]"));
    if (/^h[1-6]$/.test(tag) || n.getAttribute("role") === "heading" || isLegend) {
      const t = textOf(n);
      if (t && !hidden(n)) { sec = t; secIdx = counts[t] = (counts[t] ?? -1) + 1; }
    }
    try {
      const k = kindOf(n);
      if (k) {
        let vis = !hidden(n);
        if (!vis && k === "file") vis = !hidden(parentOf(n));  // custom button over a hidden input
        if (!vis && (k === "radio" || k === "checkbox") && tag === "input") vis = labelVisible(n);
        if (vis) items.push({el: n, k, sec, secIdx});
      }
    } catch (e) {}
    if (n.shadowRoot) { roots.push(n.shadowRoot); walk(n.shadowRoot); }
  }
  for (const c of n.children) walk(c);
}
walk(document);

const nested = (r, R) => { for (let x = r; x; x = x.host ? x.host.getRootNode() : null) if (x === R) return true; return false; };
function matches(R, s) {  // Playwright CSS pierces open shadow roots, so count them too
  try { return roots.filter(r => nested(r, R)).flatMap(r => [...r.querySelectorAll(s)]); } catch (e) { return []; }
}
function structural(el) {
  const parts = [];
  for (let n = el; n && n.nodeType === 1; n = n.parentNode.nodeType === 1 ? n.parentNode : null)
    parts.unshift(n.localName + ":nth-child(" + ([...n.parentNode.children].indexOf(n) + 1) + ")");
  return parts.join(" > ");
}
function local(el, R) {  // unique id, then name plus type, then structural path
  if (el.id) { const s = '[id="' + esc(el.id) + '"]', m = matches(R, s); if (m.length === 1 && m[0] === el) return s; }
  const nm = el.getAttribute("name");
  if (nm) {
    const ty = el.getAttribute("type");
    const s = el.localName + '[name="' + esc(nm) + '"]' + (ty ? '[type="' + esc(ty) + '"]' : "");
    const m = matches(R, s);
    if (m.length === 1 && m[0] === el) return s;
  }
  return structural(el);
}
function full(el, last) {
  let R = el.getRootNode();
  const segs = [last(R)];
  while (R instanceof ShadowRoot) { const h = R.host; R = h.getRootNode(); segs.unshift(local(h, R)); }
  return segs.join(" >> ");
}
function nearby(el) {
  // previous siblings only; stop at a heading or anything holding a control; climb only
  // while the parent holds no other control
  const cnt = x => (x.matches(CTRL) ? 1 : 0) + x.querySelectorAll(CTRL).length;
  let n = el;
  for (let d = 0; d < 3 && n; d++) {
    for (let p = n.previousSibling; p; p = p.previousSibling) {
      if (p.nodeType === 3) { const t = T(p.data); if (t) return t.slice(0, 100); continue; }
      if (p.nodeType !== 1 || SKIP.test(p.localName) && !p.matches(CTRL)) continue;
      if (/^h[1-6]$/.test(p.localName) || p.getAttribute("role") === "heading" || cnt(p)) return "";
      if (isEditable(p) || isErr(p) || hidden(p)) continue;
      const t = textOf(p);
      if (t) return t.slice(0, 100);
    }
    const par = parentOf(n);
    if (!par || /^(body|html|form)$/i.test(par.localName) || cnt(par) !== cnt(n)) break;
    n = par;
  }
  return "";
}

// merge radios of one group (same root, form and name) into one entry
const groups = new Map(), forms = new Map(), entries = [];
for (const it of items) {
  const el = it.el;
  if (it.k === "radio" && el.localName === "input" && el.name) {
    if (el.form && !forms.has(el.form)) forms.set(el.form, forms.size);
    const key = roots.indexOf(el.getRootNode()) + "|" + (el.form ? forms.get(el.form) : "-") + "|" + el.name;
    if (groups.has(key)) { groups.get(key).els.push(el); continue; }
    it.els = [el]; groups.set(key, it);
  } else it.els = [el];
  entries.push(it);
}

function containerLabel(c) {
  const R = c.getRootNode();
  const by = (c.getAttribute("aria-labelledby") || "").split(/\s+/).filter(Boolean)
    .map(i => R.getElementById(i)).filter(Boolean).map(textOf).join(" ").trim();
  if (by) return {label: by, source: "aria_labelledby"};
  const al = T(c.getAttribute("aria-label"));
  if (al) return {label: al, source: "aria_label"};
  const lg = c.localName === "fieldset" && c.querySelector(":scope > legend");
  if (lg && textOf(lg)) return {label: textOf(lg), source: "label_element"};
  const ti = T(c.getAttribute("title"));
  return ti ? {label: ti, source: "title"} : null;
}
const GROUP = "fieldset,[role=radiogroup],[role=group]";
function groupLabel(els, nb) {
  const c = els[0].closest(GROUP);
  return (c && containerLabel(c)) || (nb ? {label: nb, source: "nearby_text"} : {label: "", source: "none"});
}
function comboOptions(el) {
  const R = el.getRootNode();
  const dl = el.getAttribute("list") && R.getElementById(el.getAttribute("list"));
  if (dl) return [...dl.options].slice(0, 100).map(o => T(o.label || o.value));
  const id = (el.getAttribute("aria-controls") || el.getAttribute("aria-owns") || "").split(/\s+/)[0];
  const lb = id && R.getElementById(id);
  return lb ? [...lb.querySelectorAll("[role=option]")].slice(0, 100).map(o => textOf(o)).filter(Boolean) : [];
}
function emptyOf(g) {
  const el = g.els[0];
  if (g.k === "radio") return !g.els.some(e => e.checked);
  if (g.k === "checkbox" && el.localName === "input") return !el.checked;
  if (g.k === "file") return !(el.files && el.files.length);
  if ("value" in el && el.localName !== "div") return el.value === "";
  return customValue(el) === "";
}
const disabledOf = e => e.matches(":disabled") || e.getAttribute("aria-disabled") === "true";

const result = entries.map(g => {
  const el = g.els[0], isG = g.k === "radio";
  const nb0 = nearby(isG ? (el.closest("label") || el) : el);
  const gc = !isG && el.closest(GROUP), gl = gc && containerLabel(gc);
  const nb = gl ? gl.label + " " + nb0 : nb0;  // legend text helps classify split boxes
  const L = isG ? groupLabel(g.els, nb) : labelInfo(el, nb);
  let options = [];
  if (g.k === "select") options = [...el.options].slice(0, 500).map(o => T(o.label || o.text)).filter(Boolean);
  else if (isG) options = g.els.map(r => labelInfo(r, "").label || r.value || "");
  else if (g.k === "combobox") options = comboOptions(el);
  const locator = isG
    ? full(el, R => {
        const s = 'input[type="radio"][name="' + esc(el.name) + '"]';
        const m = matches(R, s);
        return m.length === g.els.length && g.els.every(e => m.includes(e))
          ? s : ":is(" + g.els.map(structural).join(",") + ")";
      })
    : full(el, R => local(el, R));
  const showsDate = g.k === "text"
    && /\b(MM?|DD?|YYYY)[\/.-](MM?|DD?|YYYY)\b/i.test([L.label, nb, el.getAttribute("placeholder")].join(" "));
  const ml = parseInt(el.getAttribute("maxlength"), 10);
  const help = [];
  if (el.getAttribute("aria-invalid") !== "true")
    described(el).filter(e => !isErr(e) && !hidden(e)).forEach(e => help.push(textOf(e)));
  const hs = el.nextElementSibling;
  if (hs && hs.matches(".hint,.help,.help-text,.form-text,small") && !isErr(hs) && !hidden(hs)) help.push(textOf(hs));
  return {
    label: L.label, label_source: L.source, kind: showsDate ? "date" : g.k, options, locator, nearby: nb,
    name: el.getAttribute("name") || "", type: el.localName === "input" ? el.type : "",
    autocomplete: el.getAttribute("autocomplete") || "", pattern: el.getAttribute("pattern") || "",
    required: g.els.some(e => e.required || e.getAttribute("aria-required") === "true")
      || markedRequired(isG ? (el.closest(GROUP) || el) : el),
    disabled: g.els.every(disabledOf), max_length: ml > 0 ? ml : null,
    is_empty: emptyOf(g), help_text: help.filter(Boolean).join(" "),
    section: g.sec, section_index: g.secIdx,
  };
});
return {items: result, closed: window.__jafClosed ? window.__jafClosed() : []};
}"""
)

# Pass 2: value and error text, run on the located elements. Never run for user_enters.
_VALUE = (
    "els => {" + _LIB + r"""
if (!els.length) return null;
const el = els[0];
let value;
if (el.type === "radio") { const c = els.find(e => e.checked); value = c ? (labelInfo(c, "").label || c.value) : ""; }
else if (el.type === "checkbox") value = el.checked ? "checked" : "unchecked";
else if (el.localName === "select") value = [...el.selectedOptions].map(o => T(o.label || o.text)).join(", ");
else if (el.type === "file") value = [...el.files].map(f => f.name).join(", ");
else if ("value" in el) value = el.value;
else value = customValue(el);
return {value, error: errorEls(els).map(textOf).filter(Boolean).join(" ")};
}"""
)

_HIDDEN = "el => {" + _LIB + "return hidden(el);}"

# Busy indicators and time since the last DOM mutation, for wait_settled.
_STATE = (
    "() => {" + _LIB + _MUTATION + r"""
const busy = [...document.querySelectorAll("[aria-busy=true],[role=progressbar]")].some(e =>
  (e.getAttribute("aria-busy") === "true"
    || (e.getAttribute("role") === "progressbar" && e.getAttribute("aria-valuenow") === null))
  && !hidden(e));
return {since: performance.now() - window.__jafM.t, busy};
}"""
)


def _frame_hidden(frame):
    try:
        return frame.parent_frame.evaluate(_HIDDEN, frame.frame_element())
    except PlaywrightError:
        return False


def _frames(page):
    """Yield (frame, child index path) depth-first from the main frame."""
    def rec(frame, path):
        yield frame, path
        for i, child in enumerate(frame.child_frames):
            if not _frame_hidden(child):  # fields in a hidden iframe are traps, nested ones too
                yield from rec(child, path + [i])
    yield from rec(page.main_frame, [])


def _meta(page):
    """Pass 1 over every frame: [(frame, path, items)], closed-region descriptions."""
    found, closed = [], []
    for frame, path in _frames(page):
        try:
            r = frame.evaluate(_WALK)
        except PlaywrightError:
            continue  # frame detached or navigating; the next scan sees it
        found.append((frame, path, r["items"]))
        closed += [f"closed shadow DOM in <{h}> (frame {path}); its fields cannot be read" for h in r["closed"]]
    return found, closed


def read_fields(page, page_id):
    found, closed = _meta(page)
    fields = []
    for frame, path, items in found:
        for it in items:
            cls, reason = classify(
                it["label"], name=it["name"], autocomplete=it["autocomplete"],
                input_type=it["type"], pattern=it["pattern"], nearby=it["nearby"],
                options=it["options"],
            )
            value = None
            if cls != Sensitivity.USER_ENTERS:
                try:
                    value = frame.locator(it["locator"]).evaluate_all(_VALUE)
                except PlaywrightError:
                    pass
            fields.append(Field(
                field_id=f"{page_id}_f{len(fields) + 1:02d}", page_id=page_id, frame_path=path,
                autocomplete=it["autocomplete"], section=it["section"], section_index=it["section_index"],
                label=it["label"], label_source=it["label_source"], kind=it["kind"],
                options=it["options"], required=it["required"], disabled=it["disabled"],
                max_length=it["max_length"], is_empty=it["is_empty"], help_text=it["help_text"],
                current_value=value["value"] if value else None,
                error_text=(value["error"] or None) if value else None,
                locator=it["locator"], sensitivity=cls, sensitivity_reason=reason,
            ))
    return fields, closed


def find(page, field):
    """Locate the control again. Raises FieldGone unless exactly one element matches
    (a radio group matches one element per option)."""
    try:
        frame = page.main_frame
        for i in field.frame_path:
            frame = frame.child_frames[i]
        loc = frame.locator(field.locator)
        n = loc.count()
    except (IndexError, PlaywrightError):
        raise FieldGone(f"field {field.field_id} not found") from None
    if n != (len(field.options) if field.kind == "radio" else 1):
        raise FieldGone(f"field {field.field_id} not found or ambiguous")
    return loc


def find_option(page, field, option):
    """The one radio button of a group whose label is `option`."""
    if field.options.count(option) != 1:
        raise FieldGone(f"field {field.field_id} has no single such option")
    return find(page, field).nth(field.options.index(option))


def _signature(page):
    found, _ = _meta(page)
    return [[path, [{k: v for k, v in it.items() if k != "is_empty"} for it in items]]
            for _, path, items in found]


def wait_settled(page, timeout=5.0, should_stop=lambda: False):
    """True once the DOM was quiet 500 ms, nothing is busy and two field lists
    250 ms apart match. False on timeout or when should_stop() is true."""
    end = time.monotonic() + timeout
    prev, prev_at = None, 0.0
    while time.monotonic() < end:
        if should_stop():
            return False
        try:
            states = [f.evaluate(_STATE) for f, _ in _frames(page)]
            if all(s["since"] >= 500 and not s["busy"] for s in states):
                sig = _signature(page)
                if sig == prev:
                    if time.monotonic() - prev_at >= 0.25:
                        return True
                else:
                    prev, prev_at = sig, time.monotonic()
            else:
                prev = None
        except PlaywrightError:
            prev = None
        page.wait_for_timeout(50)
    return False
