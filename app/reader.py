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

import re
import time
from typing import Literal

from playwright.sync_api import Error as PlaywrightError

from app import guard
from app.policy import classify, classify_control, page_fingerprint
from app.schemas import Field, PageType, Sensitivity, Strict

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
    context.add_init_script(guard.INIT)


# Helpers shared by every in-page script. No values are read here.
_LIB = r"""
const C = s => (s || "").replace(/\s+/g, " ").trim();
// privacy barrier: a number shaped like an SSN never leaves the page. Both separators or none,
// so a ZIP+4 or a 10-digit phone number does not match.
const flat = s => String(s || "").normalize("NFKC").replace(/[\p{Cf}\u034f\ufe00-\ufe0f]/gu, "");
const SSN = /(?<!\d)\d{3}\s*[-.\s\u2010-\u2015\u2212]\s*\d{2}\s*[-.\s\u2010-\u2015\u2212]\s*\d{4}(?!\d)|\b\d{9}\b/g;
const isSSN = (s, postal) => (flat(s).match(SSN) || []).some(m => !(postal && /^\d{9}$/.test(m)));
const T = s => {
  const c = C(s);
  if (!isSSN(c)) return c;
  // nine bare digits right after "confirmation number" stay: the user needs that number
  return flat(c).replace(SSN, (m, at, all) => /^\d+$/.test(m)
    && /(confirmation|reference)(\s*(number|code|id|no\.|#))?(\s+is)?\s*[:#]?\s*$/i.test(all.slice(0, at))
    ? m : "[number hidden]");
};
const esc = s => s.replace(/["\\]/g, "\\$&");
// a list's "Select..." line: no answer. "Select Medical" is one.
const PH = s => {
  const c = C(s), bare = c.replace(/^[\s\-–—_.…:*<\[(]+|[\s\-–—_.…:*>\])]+$/g, "");
  return !bare || /^(please )?((select|choose)|(select|choose|pick) (one|option|here|below|from( the)? list|(an?|one|your|the) .{0,30}))$/i.test(bare)
    || /^please (select|choose)\b/i.test(bare) || bare !== c && /^(select|choose)\b/i.test(bare);
};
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
      else if (c.nodeType === 1 && c.localName === "img") s += " " + c.alt + " ";
      else if (c.nodeType === 1 && !SKIP.test(c.localName) && !isEditable(c) && !isErr(c)) { rec(c); s += " "; }
    }
  })(n);
  return raw ? T(s) : T(s).replace(/\s*\*+$/, "");
}
function clippedAway(n, s) {  // a clip or clip-path that leaves nothing to see
  if (/absolute|fixed/.test(s.position) && s.clip.startsWith("rect(")) {
    const [t, r, b, l] = s.clip.slice(5, -1).split(/[ ,]+/).map(parseFloat);
    if (r <= l || b <= t) return true;
  }
  const m = /^(inset|circle|ellipse|polygon)\((.*)\)/.exec(s.clipPath);
  if (!m) return false;
  const box = n.getBoundingClientRect(), W = box.width, H = box.height;
  const px = (v, size) => v.endsWith("%") ? parseFloat(v) / 100 * size : /^-?[\d.]+(px)?$/.test(v) ? parseFloat(v) : NaN;
  if (m[1] === "circle") return /^0(px|%)?(\s|$)/.test(m[2]);
  if (m[1] === "ellipse") return /^(0(px|%)?\s|\S+\s+0(px|%)?(\s|$))/.test(m[2]);
  if (m[1] === "inset") {
    const v = m[2].split(" round ")[0].trim().split(/\s+/);
    const t = v[0], r = v[1] || t, b = v[2] || t, l = v[3] || r;
    return (t.endsWith("%") && parseFloat(t) >= 50) || px(t, H) + px(b, H) >= H || px(l, W) + px(r, W) >= W;
  }
  const pts = m[2].replace(/^\s*(nonzero|evenodd)\s*,/, "").split(",")
    .map(p => p.trim().split(/\s+/)).map(([x, y]) => [px(x, W), px(y || "", H)]);
  return Math.abs(pts.reduce((a, [x, y], i) => {
    const [u, v] = pts[(i + 1) % pts.length]; return a + x * v - u * y; }, 0)) < 1;
}
// right of the first screen: parked there, unless the user can reach it by scrolling an inner area
// or the page's own wide, normally flowing content
function parked(el, r) {
  const sideways = r.left + scrollX >= innerWidth, below = r.top >= innerHeight;
  if (!sideways && !below) return false;
  let positioned = false;
  for (let n = el; n && !/^(html|body)$/.test(n.localName); n = parentOf(n)) {
    const s = getComputedStyle(n);
    if (s.position === "fixed") return true;  // never scrolls into view
    if (n !== el && /auto|scroll/.test(s.overflowX + s.overflowY)) return false;
    if (s.position === "absolute") positioned = true;
  }
  const cut = [document.documentElement, document.body].some(n => n && /hidden|clip/.test(getComputedStyle(n).overflowX));
  return sideways && (positioned || cut);
}
function hidden(el) {  // true when a user could not see or use it; document coordinates only
  const r = el.getBoundingClientRect();
  if (r.width <= 1 || r.height <= 1) return true;
  if (r.right + scrollX <= 0 || r.bottom + scrollY <= 0) return true;
  if (r.left + scrollX >= innerWidth + 2000) return true;  // pushed far right, where nobody scrolls
  const cs = getComputedStyle(el);
  if (cs.visibility !== "visible") return true;
  if (parked(el, r)) return true;
  for (let n = el; n; n = parentOf(n)) {
    const s = getComputedStyle(n);
    if (s.display === "none" || parseFloat(s.opacity) < 0.01) return true;
    if (/opacity\(\s*0(\.0*)?%?\s*\)/.test(s.filter) || clippedAway(n, s)) return true;
    // shortcut: any negative z-index counts as behind the page; check what paints over it if a site needs one
    if (s.position !== "static" && +s.zIndex < 0) return true;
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

# Visible text and accessible name are collected separately; they can disagree.
_NAMES = r"""
const seen = new Map();
const gone = e => { if (!seen.has(e)) seen.set(e, hidden(e)); return seen.get(e); };
const isInputButton = e => e.localName === "input";
function pseudo(e, which) {  // CSS generated text
  const cs = getComputedStyle(e, which), c = cs.content;
  if (cs.display === "none" || cs.visibility !== "visible" || !c || c === "none" || c === "normal") return "";
  const t = [...c.matchAll(/"((?:[^"\\]|\\.)*)"|attr\(\s*([\w-]+)[^)]*\)/g)]
    .map(m => m[2] ? e.getAttribute(m[2]) || "" : m[1].replace(/\\(.)/g, "$1")).join("").replace(/\p{Co}/gu, "");
  return t ? " " + t + " " : "";
}
const labelsOf = el => [...(el.labels || [])].map(l => textOf(l)).join(" ");
function shown(el) {
  if (isInputButton(el)) return T((el.type === "image" ? el.alt : el.value) + " " + labelsOf(el));
  let s = "";
  (function rec(x) {
    const own = x.nodeType === 1;
    if (own) s += pseudo(x, "::before");
    for (const c of x.childNodes) {
      if (c.nodeType === 3) { if (!gone(own ? x : x.host)) s += c.data; }
      else if (c.nodeType === 1 && c.localName === "img") { if (!gone(c)) s += " " + c.alt + " "; }
      else if (c.nodeType === 1 && !/^(script|style)$/.test(c.localName)) { rec(c); s += " "; }
    }
    if (x.shadowRoot) rec(x.shadowRoot);
    if (own) s += pseudo(x, "::after");
  })(el);
  return T(s + " " + (el.localName === "button" ? labelsOf(el) : ""));
}
function content(el) {  // name from content, as a screen reader would say it
  let s = "";
  (function rec(x) {
    const own = x.nodeType === 1;
    if (own) s += pseudo(x, "::before");
    for (const c of x.childNodes) {
      if (c.nodeType === 3) s += c.data;
      else if (c.nodeType === 1 && !/^(script|style)$/.test(c.localName)) {
        if (c.localName === "title") { s += " " + c.textContent + " "; continue; }  // svg
        const cs = getComputedStyle(c);
        if (cs.display === "none" || cs.visibility !== "visible" || c.getAttribute("aria-hidden") === "true") continue;
        s += " " + (c.getAttribute("aria-label") || "") + " ";
        if (c.localName === "img") s += c.alt + " "; else { rec(c); s += " "; }
      }
    }
    if (x.shadowRoot) rec(x.shadowRoot);
    if (own) s += pseudo(x, "::after");
  })(el);
  return T(s);
}
function accName(el) {
  const R = el.getRootNode();
  const by = (el.getAttribute("aria-labelledby") || "").split(/\s+/).filter(Boolean)
    .map(i => R.getElementById(i)).filter(Boolean)
    .map(e => content(e) || T(e.getAttribute("aria-label"))).join(" ").trim();
  if (by) return T(by);
  const al = T(el.getAttribute("aria-label"));
  if (al) return al;
  if (isInputButton(el)) return shown(el);
  return T(content(el) + " " + labelsOf(el)) || T(el.getAttribute("title"));
}
"""

# Unique CSS for an element; needs `roots`, the document and every open shadow root.
_LOCATORS = r"""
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
  if (el.id) { const s = '[id="' + esc(el.id) + '"]', m = matches(R, s); if (m.length === 1 && m[0] === el && !isSSN(s)) return s; }
  const nm = el.getAttribute("name");
  if (nm) {
    const ty = el.getAttribute("type");
    const s = el.localName + '[name="' + esc(nm) + '"]' + (ty ? '[type="' + esc(ty) + '"]' : "");
    const m = matches(R, s);
    if (m.length === 1 && m[0] === el && !isSSN(s)) return s;
  }
  return structural(el);
}
function full(el, last) {
  let R = el.getRootNode();
  const segs = [last(R)];
  while (R instanceof ShadowRoot) { const h = R.host; R = h.getRootNode(); segs.unshift(local(h, R)); }
  return segs.join(" >> ");
}
"""

# Pass 1: metadata only. Returns {items, closed}.
_WALK = (
    "() => {" + _LIB + _NAMES + r"""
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

""" + _LOCATORS + r"""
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

// an SSN split over three boxes: no single value has the shape
const typed = entries.map(g => {
  const el = g.els[0];
  if (!["text", "long_text", "combobox", "unknown", "select"].includes(g.k)) return "";
  return flat("value" in el && el.localName !== "div" ? el.value : el.textContent).replace(/[-.\s\u2010-\u2015]/g, "");
});
typed.forEach((v, i) => {
  if (/^\d{3}$/.test(v) && /^\d{2}$/.test(typed[i + 1]) && /^\d{4}$/.test(typed[i + 2]))
    [0, 1, 2].forEach(k => entries[i + k].private = true);
});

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
  if (el.localName === "select") return el.value === "" || [...el.selectedOptions].every(o => PH(o.label || o.text));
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
  if (g.k === "select")
    options = [...el.options].slice(0, 500).map(o => T(o.label || o.text)).filter(o => o && !PH(o));
  else if (isG) options = g.els.map(r => labelInfo(r, "").label || T(r.value));
  else if (g.k === "combobox") options = comboOptions(el);
  const locator = isG
    ? full(el, R => {
        const s = 'input[type="radio"][name="' + esc(el.name) + '"]';
        const m = matches(R, s);
        return !isSSN(s) && m.length === g.els.length && g.els.every(e => m.includes(e))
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
  // everything that names the field, for classification only; the strictest one wins
  const R = el.getRootNode();
  const refs = ids => (el.getAttribute(ids) || "").split(/\s+/).filter(Boolean)
    .map(i => R.getElementById(i)).filter(Boolean);
  const also = [...refs("aria-labelledby"), ...(isG ? [] : el.labels || [])].flatMap(l => [textOf(l), T(pseudo(l, "::before") + pseudo(l, "::after"))])
    .concat(["aria-label", "title", "placeholder", "aria-placeholder"].map(a => T(el.getAttribute(a))))
    .filter(Boolean);
  // an invalid field's description may repeat what was typed: skip error boxes, drop the value and digits
  const errorIds = refs("aria-errormessage");
  let explain = refs("aria-describedby").filter(e => !e.matches(ERR) && !errorIds.includes(e)).map(e => textOf(e));
  if (el.getAttribute("aria-invalid") === "true")
    explain = explain.map(t => (el.value ? t.split(C(el.value)).join(" ") : t).replace(/\d+/g, " "));
  return {
    also, explain: explain.concat(help).filter(Boolean),
    private: !!g.private,
    label: L.label, label_source: L.source, kind: showsDate ? "date" : g.k, options, locator, nearby: nb,
    name: T(el.getAttribute("name")), type: el.localName === "input" ? el.type : "",
    autocomplete: T(el.getAttribute("autocomplete")), pattern: el.getAttribute("pattern") || "",
    required: g.els.some(e => e.required || e.getAttribute("aria-required") === "true")
      || markedRequired(isG ? (el.closest(GROUP) || el) : el),
    disabled: g.els.every(disabledOf), max_length: ml > 0 ? ml : null,
    accept: el.type === "file" ? T(el.getAttribute("accept")) : "",
    is_empty: emptyOf(g), help_text: help.filter(Boolean).join(" "),
    section: g.sec, section_index: g.secIdx,
  };
});
return {items: result, closed: window.__jafClosed ? window.__jafClosed() : []};
}"""
)

# Pass 2: value and error text, run on the located elements. Never run for user_enters.
_VALUE = (
    "(els, postal) => {" + _LIB + r"""
if (!els.length) return null;
const el = els[0];
let value;
if (el.type === "radio") { const c = els.find(e => e.checked); value = c ? (labelInfo(c, "").label || c.value) : ""; }
else if (el.type === "checkbox") value = el.checked ? "checked" : "unchecked";
else if (el.localName === "select") value = [...el.selectedOptions].map(o => C(o.label || o.text)).filter(o => !PH(o)).join(", ");
else if (el.type === "file") value = [...el.files].map(f => f.name).join(", ");
else if ("value" in el) value = el.value;
else value = customValue(el);
const chosen = el.type === "radio" ? els.filter(e => e.checked).map(e => e.value) : [];
if ([value, ...chosen].some(v => isSSN(v, postal))) return {private: true};
return {value: el.localName === "select" ? C(value) : value, error: errorEls(els).map(textOf).filter(Boolean).join(" ")};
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


# nine bare digits in a postal code box are a ZIP+4, which the spec says not to treat as an SSN
_POSTAL = re.compile(r"postal|\bzip|zip.?code", re.I)


def read_fields(page, page_id):
    found, closed = _meta(page)
    fields = []
    for frame, path, items in found:
        for it in items:
            cls, reason = classify(
                it["label"], name=it["name"], autocomplete=it["autocomplete"],
                input_type=it["type"], pattern=it["pattern"], nearby=it["nearby"],
                options=it["options"], also=it["also"], help_texts=it["explain"],
            )
            value, private = None, it["private"]
            if cls != Sensitivity.USER_ENTERS and not private:
                postal = bool(_POSTAL.search(f"{it['label']} {it['name']} {it['autocomplete']}"))
                try:
                    value = frame.locator(it["locator"]).evaluate_all(_VALUE, postal)
                except PlaywrightError:
                    pass
                private = bool(value and value.get("private"))
            if private:
                cls, reason, value = Sensitivity.USER_ENTERS, "value:ssn_shape", None
            fields.append(Field(
                field_id=f"{page_id}_f{len(fields) + 1:02d}", page_id=page_id, frame_path=path,
                autocomplete=it["autocomplete"], section=it["section"], section_index=it["section_index"],
                label=it["label"], label_source=it["label_source"], kind=it["kind"],
                options=it["options"], required=it["required"], disabled=it["disabled"],
                max_length=it["max_length"], accept=it["accept"], is_empty=it["is_empty"], help_text=it["help_text"],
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


# ---------- page-level reading ----------


class Control(Strict):
    control_id: str
    page_id: str
    frame_path: list[int] = []
    visible_text: str = ""
    accessible_name: str = ""
    locator: str = ""
    disabled: bool = False
    role: Literal["next", "submit", "start", "uncertain", "other"] = "other"


class PageInfo(Strict):
    page_id: str
    page_type: PageType
    heading: str = ""
    step_text: str = ""
    step: int | None = None
    total: int | None = None
    job_heading: str = ""
    fields: list[Field] = []
    controls: list[Control] = []
    closed_regions: list[str] = []
    page_errors: list[str] = []
    dialog: str = ""
    fingerprint: str


# Page text, headings, alerts and controls of one frame. No field values are read.
_PAGE = (
    "() => {" + _LIB + _NAMES + r"""
const roots = [document], all = [];
(function walk(n) {
  for (const c of n.children) {
    if (/^(script|style|template|noscript)$/.test(c.localName)) continue;
    all.push(c);
    if (c.shadowRoot) { roots.push(c.shadowRoot); walk(c.shadowRoot); }
    walk(c);
  }
})(document);
""" + _LOCATORS + r"""
const up = (el, test) => { for (let n = el; n; n = parentOf(n)) if (test(n)) return n; return null; };
const vis = sel => all.filter(e => e.matches(sel) && !gone(e));
const DIALOG = "[role=dialog],[role=alertdialog],dialog[open],[aria-modal=true]";
const TYPED = "input:not([type=hidden]):not([type=checkbox]):not([type=radio]):not([type=button]):not([type=submit]),select,textarea";
const banners = vis(DIALOG + ",[id*=cookie i],[class*=cookie i],[id*=consent i],[class*=consent i]")
  .filter(e => !/^(html|body|form|main)$/.test(e.localName) && !e.querySelector(TYPED) && /cookie/i.test(e.textContent));
const inBanner = el => !!up(el, n => banners.includes(n));

const blocks = new Map();
for (const e of all) {
  if (SKIP.test(e.localName) && e.localName !== "button") continue;
  if (up(e, n => isEditable(n) || n.matches("select,textarea,[class*=error i]"))) continue;
  const own = [...e.childNodes].filter(c => c.nodeType === 3).map(c => c.data).join("");
  if (!C(own) || gone(e)) continue;
  const block = up(e, n => !/^(inline|contents)/.test(getComputedStyle(n).display)) || e;
  blocks.set(block, (blocks.get(block) || "") + " " + own);
}
// whole blocks in document order, so "Step <b>2</b> of 5" reads as one line
const lines = [...blocks.keys()].map(b => T(shown(b))).filter(Boolean);
for (let i = 0; i + 2 < lines.length; i++)  // an SSN split over three blocks
  if ([3, 2, 4].every((n, k) => new RegExp("^[-. ]*\\d{" + n + "}[-. ]*$").test(lines[i + k])))
    lines.splice(i, 3, "[number hidden]");

const heads = vis("h1,h2,h3,h4,h5,h6,[role=heading]").filter(h => !inBanner(h));
const h1 = heads.find(h => h.localName === "h1");
const sub = heads.find(h => h.localName !== "h1");
const indicators = vis("progress[value],[role=progressbar][aria-valuenow],[aria-current=step]");
const progress = indicators[0];
const bars = indicators.map(e => {  // [done, total]
  if (e.localName === "progress") return [e.value, e.max];
  if (e.hasAttribute("aria-valuenow"))
    return [+e.getAttribute("aria-valuenow"), +(e.getAttribute("aria-valuemax") || 100)];
  const item = e.closest("li") || e;
  const all = [...item.parentElement.children].filter(c => c.localName === item.localName);
  return all.length > 1 ? [all.indexOf(item) + 1, all.length] : [0, 1];
});
const valueTexts = indicators.map(e => T(e.getAttribute("aria-valuetext"))).filter(Boolean);

const forms = [];
const controls = vis("button,input[type=button],input[type=submit],input[type=reset],input[type=image],[role=button],a[href]")
  .map(el => {
    const form = el.closest("form");
    if (form && !forms.includes(form)) forms.push(form);
    return {
      text: shown(el), name: accName(el), locator: full(el, R => local(el, R)),
      disabled: el.matches(":disabled") || el.getAttribute("aria-disabled") === "true",
      link: el.localName === "a" && el.getAttribute("role") !== "button",
      nav: !!up(el, n => n.matches("nav,header,footer,[role=navigation]")),
      reset: el.type === "reset", banner: inBanner(el), form: forms.indexOf(form),
    };
  });

const alerts = vis("[role=alert],[aria-live=assertive],.alert-danger,.alert-error,.error-summary,.form-error")
  .filter(e => !ERRSET.has(e) && !e.querySelector(CTRL)
    && !(e.id && all.some(c => c.matches(CTRL) && (c.getAttribute("aria-describedby") || "").split(/\s+/).includes(e.id))))
  .map(e => T(shown(e))).filter(Boolean);
const modal = vis(DIALOG).find(d => d.matches("dialog:modal,[aria-modal=true],[role=alertdialog]"));
// error boxes are left out of `lines`, but they deny a confirmation
const problems = vis("[class*=error i]").filter(e => !/^(html|body|main|form)$/.test(e.localName) && !e.querySelector(CTRL))
  .map(e => T(shown(e))).filter(Boolean);
return {
  lines, controls, alerts, problems,
  h1: h1 ? textOf(h1) : "", heading: sub ? textOf(sub) : "",
  progress: progress ? T(shown(progress)) || "progress " + (progress.getAttribute("aria-valuenow") || progress.getAttribute("value") || "") : "",
  bars, valueTexts,
  password: vis("input[type=password]").length > 0,
  captcha: vis("iframe[src*=captcha i],.g-recaptcha,.h-captcha,.cf-turnstile")
    .some(e => !up(e, n => n.matches(".grecaptcha-badge"))),
  answers: vis("dl,table").length > 0,
  banner: banners.length > 0,
  modal: modal ? "dialog: " + T(shown(modal)).slice(0, 80) : "",
};
}"""
)

_NAME_OF = "el => {" + _LIB + _NAMES + "return [shown(el), accName(el)];}"

_CAPTCHA_TEXT = re.compile(r"not a robot|(confirm|verify) (that )?you( a|['’])re (a )?human|\bcaptcha\b", re.I)
_DONE = r"(?:successfully )?(?:received|submitted|sent)(?: successfully)?\b"
# each one says that THIS application arrived
_CONFIRMED = re.compile(
    r"(?:^|[:!–—-] *|\b(?:your|this|the) )(?:job )?application(?: (?:for|to) [^.!?]{1,80}?)?"
    r"(?: has been| was| has)? " + _DONE +
    r"|\bwe(?:['’]ve| have)? (?:successfully )?received your (?:job )?application\b"
    r"|\byou(?:['’]ve| have)? successfully (?:applied\b|submitted your application\b)"
    r"|\bthank(?:s| you)(?:, [\w'’-]+,?)? for (?:applying\b|(?:submitting )?your (?:job )?application\b(?! (?:interest|process)))"
    r"|\bapplication status ?: ?(?:submitted|received)\b"
    r"|\bconfirmation (?:number|code|id|no\.|#)\s*(?:is\b)?\s*[:#]?\s*(?=[A-Z0-9-]*\d)[A-Z0-9][A-Z0-9-]{2,}", re.I)
# before or inside the claim: a promise or a condition. After it: only a denial.
_NOT_CONFIRMED = re.compile(r"\b(no|not|never|unable|fail\w*|error|will|once|after|when|before|until|if)\b|n['’]t\b", re.I)
_DENIED = re.compile(r"\b(not|unable|fail\w*|error)\b|n['’]t\b", re.I)
# the page reports that the send did not work
_FAILED = re.compile(
    r"^error\b|\berror [45]\d\d\b|\bnothing (was|has been) (saved|submitted|sent)\b|\bsomething went wrong\b"
    r"|\bsubmission (has )?failed\b|^not submitted\b"
    r"|\b(application|form|submission|it) (was|has|is|could)( not|n['’]t)( be| been)? (saved|submitted|sent|received)\b", re.I)
_ALERT_FAILED = re.compile(
    r"\berrors?\b|\bfail\w*|\bwent wrong\b|\btry again\b|\bunable\b|(\bnot|n['’]t)( be| been)? (saved|submitted|sent|received)\b", re.I)
# a box that is no part of an application
_SIDE_BOX = re.compile(r"\bsearch\b|\bkeywords?\b|newsletter|subscribe|job alerts?|mailing list|talent (community|network)", re.I)
_SIGN_UP = re.compile(r"subscribe|sign ?up|notify|newsletter|alerts?\b", re.I)
# a button or link that leads to other jobs, not onward in this application
_ELSEWHERE = re.compile(r"\b(another|other|more|similar|jobs|careers|home|website|site|search)\b", re.I)
_NUMBER = re.compile(
    r"(?:confirmation|reference)\s*(?:number|code|id|no\.|#)?\s*(?:is\b)?\s*[:#]?\s*((?=[A-Z0-9-]*\d)[A-Z0-9][A-Z0-9-]{2,})", re.I)
_STEP = re.compile(r"\bstep\s+(\d+)\s+of\s+(\d+)\b", re.I)
# a line that is nothing but a step indicator, with an optional short title
_INDICATOR = re.compile(r"^\W{0,2}step\s+\d+\s+of\s+\d+\s*(\)|[:|–—-]\s*[^.!?]{0,60})?\.?$", re.I)
# Buttons that are plainly not a forward step. Next and Submit words are checked first.
_OTHER = re.compile(
    r"^(back|previous|prev|go back|cancel|clear|reset|close|dismiss|help|menu|search|show|hide"
    r"|choose|select|attach|upload|browse|add|edit|remove|delete|sign ?in|log ?in)\b"
    r"|calendar|date picker|save (as )?draft|save for later|^[\d<>«»‹›←→×x+\-]{1,3}$", re.I)
_LINK_FORWARD = re.compile(r"^(apply|next|continue|submit|start)\b", re.I)
_REJECT = re.compile(
    r"\b(reject|decline)\b|\b(necessary|essential)( cookies)? only\b|\bonly (strictly )?(necessary|essential)\b", re.I)


def _scan(page):
    """[(frame path, page data)] for every visible frame."""
    out = []
    for frame, path in _frames(page):
        try:
            out.append((path, frame.evaluate(_PAGE)))
        except PlaywrightError:
            continue  # frame detached or navigating
    return out


def _confirmation(lines):
    sentences = [s for line in lines for s in re.split(r"(?<=[.!?])\s+", line)]
    hits = [s for s in sentences if not s.rstrip().endswith("?") and (m := _CONFIRMED.search(s))
            and not _NOT_CONFIRMED.search(s[:m.end()]) and not _DENIED.search(s[m.end():])]
    if not hits:
        return False, "", ""
    number = _NUMBER.search("\n".join(s for s in sentences if not _NOT_CONFIRMED.search(s)))
    return True, " ".join(hits)[:200], number[1] if number else ""


def confirmation_info(page):
    """(clear confirmation shown, short text, confirmation number or "")."""
    no = False, "", ""
    data = _scan(page)
    found = _confirmation([line for _, d in data for line in d["lines"]])
    if not found[0] or any(
            d["password"] or d["captcha"]
            or any(_FAILED.search(t) for t in d["lines"] + d["problems"])
            or any(_ALERT_FAILED.search(t) for t in d["alerts"]) for _, d in data):
        return no
    raw = [(path, c) for path, d in data for c in d["controls"]]
    signs_up = any(_SIGN_UP.search(t) for _, c in raw for t in _words(c))
    for _, _, items in _meta(page)[0]:  # any other box means a form is still open
        for it in items:
            about = f"{it['label']} {it['section']} {it['nearby']} {it['help_text']}"
            if not (it["type"] == "search" or _SIDE_BOX.search(about)
                    or (signs_up and re.search(r"e-?mail", it["label"], re.I))):
                return no
    for (_, c), role in zip(raw, _roles(raw, page_type="step", has_fields=False)):
        if role in ("next", "submit", "start") and not c["disabled"] \
                and not any(_ELSEWHERE.search(t) for t in _words(c)):
            return no
    return found


def _words(c):
    return [t for t in (c["text"], c["name"]) if t]


def _roles(raw, **context):
    """One role per raw control. `raw` is [(frame path, control dict)]."""
    roles, candidates, last = [], [], {}
    for i, (path, c) in enumerate(raw):
        role = classify_control(c["text"], c["name"], **context)
        plain = c["reset"] or (_words(c) and all(_OTHER.search(t) for t in _words(c)))
        if c["banner"] or (c["link"] and (c["nav"] or not any(_LINK_FORWARD.search(t) for t in _words(c)))):
            role = "other"
        elif role == "uncertain":
            if plain or c["link"]:
                role = "other"
            else:
                candidates.append(i)
        if not (c["link"] or c["banner"] or plain):
            last[(tuple(path), c["form"])] = i
        roles.append(role)
    for i in candidates:
        if i not in last.values():
            roles[i] = "other"
    return roles


def _controls(raw, roles, page_id):
    return [Control(control_id=f"{page_id}_c{n:02d}", page_id=page_id, frame_path=path,
                    visible_text=c["text"], accessible_name=c["name"], locator=c["locator"],
                    disabled=c["disabled"], role=role)
            for n, ((path, c), role) in enumerate(zip(raw, roles), 1)]


def read_page(page, page_id):
    fields, closed = read_fields(page, page_id)
    data = _scan(page)
    lines = [line for _, d in data for line in d["lines"]]
    raw = [(path, c) for path, d in data for c in d["controls"]]
    job = next((d["h1"] for _, d in data if d["h1"]), "")
    heading = next((d["heading"] for _, d in data if d["heading"]), job)
    # every "step N of M" may make things stricter; only an indicator may make a page a step
    values = [t for _, d in data for t in d["valueTexts"]]
    pairs = [(int(m[1]), int(m[2])) for line in lines + values for m in _STEP.finditer(line)]
    marks = [m for line in [x for x in lines if _INDICATOR.match(x)] + values for m in _STEP.finditer(line)]
    is_last = any(n >= m for n, m in pairs) or any(n >= m > 0 for _, d in data for n, m in d["bars"])
    conflict = not is_last and len(set(pairs)) > 1
    match = next((m for m in marks if int(m[1]) >= int(m[2])), marks[0] if marks else None)
    progress = next((d["progress"] for _, d in data if d["progress"]), "")
    step_text = match[0] if match else progress
    step, total = (int(match[1]), int(match[2])) if match else (None, None)

    early = _roles(raw, page_type="step", has_fields=bool(fields))
    has_next = "next" in early
    has_submit = "submit" in early or "uncertain" in early
    # a sentence about robot checks counts only when there is nothing else to do on the page
    captcha = any(d["captcha"] for _, d in data) or any(_CAPTCHA_TEXT.search(f.label) for f in fields) or (
        not any(not f.disabled for f in fields) and not {"next", "submit", "start"} & set(early)
        and not _confirmation(lines)[0] and any(_CAPTCHA_TEXT.search(t) for t in lines))
    if captcha or any(d["password"] for _, d in data):
        page_type = "sign_in"
    elif _confirmation(lines)[0] and confirmation_info(page)[0]:
        page_type = "confirmation"
    elif re.search(r"\breview\b", f"{heading} {step_text}", re.I) or (
            not fields and has_submit and any(d["answers"] for _, d in data)):
        page_type = "review"
    elif step_text:
        page_type = "step"
    elif fields and (has_next or has_submit):
        page_type = "single"  # no sign of steps, so a Next word here sends the form
    elif has_next:
        page_type = "step"
    else:
        page_type = "unknown"

    roles = _roles(raw, page_type=page_type, has_fields=bool(fields), is_last_step=is_last)
    if conflict:  # the page disagrees with itself about where we are
        roles = ["uncertain" if r == "next" else r for r in roles]
    dialog = "captcha" if captcha else "cookie banner" if any(d["banner"] for _, d in data) else next(
        (d["modal"] for _, d in data if d["modal"]), "")
    # an error on a page with a user_enters field may repeat what the user typed
    private = any(f.sensitivity == Sensitivity.USER_ENTERS for f in fields)
    return PageInfo(
        page_id=page_id, page_type=page_type, heading=heading, step_text=step_text, step=step,
        total=total, job_heading=job, fields=fields, controls=_controls(raw, roles, page_id),
        closed_regions=closed, dialog=dialog,
        page_errors=[] if private else [a for _, d in data for a in d["alerts"]],
        fingerprint=page_fingerprint(step_text, heading, [f.label for f in fields]),
    )


def find_control(page, control):
    """Locate the control again. Raises FieldGone unless exactly one element matches and
    its visible text and accessible name are unchanged."""
    try:
        frame = page.main_frame
        for i in control.frame_path:
            frame = frame.child_frames[i]
        loc = frame.locator(control.locator)
        same = loc.count() == 1 and loc.evaluate(_NAME_OF) == [control.visible_text, control.accessible_name]
    except (IndexError, PlaywrightError):
        raise FieldGone(f"control {control.control_id} not found") from None
    if not same:
        raise FieldGone(f"control {control.control_id} not found or changed")
    return loc


def cookie_choice(page):
    """The Reject or Necessary-only button of a cookie banner, or None."""
    raw = [(path, c) for path, d in _scan(page) for c in d["controls"]]
    for control, (_, c) in zip(_controls(raw, ["other"] * len(raw), "p0"), raw):
        if c["banner"] and not c["disabled"] and any(_REJECT.search(t) for t in _words(c)):
            return control
    return None


def page_changed(before, after):
    """True when step text, heading or field labels differ and no new error appeared.
    The URL is deliberately not compared."""
    def errors(info):
        return set(info.page_errors) | {(f.label, f.error_text) for f in info.fields if f.error_text}
    return before.fingerprint != after.fingerprint and not errors(after) - errors(before)
