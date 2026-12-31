"""Blocks form submission, and Enter in single-line fields, while the app fills or presses,
or while the user types a private value.

Two layers. INIT is added by app.reader.install, so its window listeners come before any the
site registers; they stay idle, and look at nothing, until switched on. Guard.arm switches
them on and adds what only lasts as long as the guard: listeners inside open shadow roots and
swapped-out submit()/requestSubmit(). There are no globals, attributes or patches while idle.

shortcut: a site that wraps dispatchEvent before a guard could learn the random switch names;
such a site can already read the field as it is typed.
"""

import secrets

from playwright.sync_api import Error as PlaywrightError

_ON, _OFF = (f"x{secrets.token_hex(16)}" for _ in range(2))

# The only thing looked at is whether a key is Enter; nothing is kept.
_COMMON = """
  const block = e => { e.preventDefault(); e.stopImmediatePropagation(); };
  const enter = e => {
    if (e.key !== "Enter") return;
    const t = e.composedPath()[0];
    if (t.localName === "input" && !["button", "submit", "reset", "image", "file"].includes(t.type)) block(e);
  };
  const keys = ["keydown", "keypress", "keyup"];
"""

INIT = f"""(() => {{{_COMMON}
  let on = false, blocked = false;
  keys.forEach(k => addEventListener(k, e => {{ if (on) enter(e); }}, true));
  addEventListener("submit", e => {{ if (on) {{ blocked = true; block(e); }} }}, true);
  addEventListener("{_ON}", e => {{ on = true; blocked = false; block(e); }}, true);
  addEventListener("{_OFF}", e => {{  // a cancelled switch-off says something was blocked
    if (blocked) e.preventDefault();
    e.stopImmediatePropagation();
    on = blocked = false;
  }}, true);
}})();"""

_ARM = f"""() => {{{_COMMON}
  const send = name => !window.dispatchEvent(new Event(name, {{cancelable: true}}));
  const early = send("{_ON}");  // cancelled only if the init-script listener is there
  let blocked = false;
  const submit = e => {{ blocked = true; block(e); }};
  const roots = [window];
  (function walk(n) {{
    for (const e of n.querySelectorAll("*")) if (e.shadowRoot) {{ roots.push(e.shadowRoot); walk(e.shadowRoot); }}
  }})(document);
  keys.forEach(k => window.addEventListener(k, enter, true));
  roots.forEach(r => r.addEventListener("submit", submit, true));
  // form.submit() fires no event, so the methods themselves are swapped out
  const proto = HTMLFormElement.prototype, off = () => {{ blocked = true; }};
  const saved = ["submit", "requestSubmit"].map(n => [n, proto[n]]);
  saved.forEach(([n]) => proto[n] = off);
  return {{
    early,
    blur: () => {{  // fires a pending change handler while the guard is still on
      let a = document.activeElement;
      while (a && a.shadowRoot && a.shadowRoot.activeElement) a = a.shadowRoot.activeElement;
      if (a && a.blur) a.blur();
    }},
    off: () => {{
      keys.forEach(k => window.removeEventListener(k, enter, true));
      roots.forEach(r => r.removeEventListener("submit", submit, true));
      saved.forEach(([n, f]) => {{ if (proto[n] === off) proto[n] = f; }});
      return send("{_OFF}") || blocked;
    }},
  }};
}}"""


class Guard:
    def __init__(self):
        self._handles = []
        self.early = set()  # frames where the init-script layer answered
        self.blocked = False  # set by release: something tried to submit

    def arm(self, frames):
        for frame in frames:
            try:
                handle = frame.evaluate_handle(_ARM)
                self._handles.append(handle)
                if handle.evaluate("g => g.early"):
                    self.early.add(frame)
            except PlaywrightError:
                if not frame.is_detached():
                    raise

    def release(self, page=None, hold_ms=0):
        """With hold_ms: take focus away, then stay on that long, for handlers that submit late."""
        if hold_ms:
            try:
                for handle in self._handles:
                    handle.evaluate("g => g.blur()")
                page.wait_for_timeout(hold_ms)
            except PlaywrightError:
                pass  # that document is gone; the guards still have to come off
        for handle in self._handles:
            try:
                self.blocked = handle.evaluate("g => g.off()") or self.blocked
                handle.dispose()
            except PlaywrightError:
                pass  # that document is gone, and the guard with it
        self._handles = []
