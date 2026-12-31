"""The interruptions table of the spec, as pieces the runner calls.

Playwright's sync API only delivers events (dialogs, tabs, close) during a browser call, and a
dialog handler cannot wait for the user, so an unapproved dialog is dismissed at once.
All text from the page is untrusted: it is shortened, spoken after a fixed lead-in, and never
used as an answer.
"""

import re
from contextlib import contextmanager
from typing import NamedTuple
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError

from app import announcer as messages
from app import reader
from app.filler import PressError, press_plain
from app.prompts import Question, ask_yes_no

_LEAVE = "Leave the banner"
_TAB_WAIT_MS = 500

# Where the visible forms of one frame send their data, as absolute URLs.
_ACTIONS = """() => {
const out = [], elements = Object.getOwnPropertyDescriptor(HTMLFormElement.prototype, "elements").get;
const seen = e => e.checkVisibility({visibilityProperty: true, opacityProperty: true})
  && e.getBoundingClientRect().width > 1;
(function walk(root) {
  for (const el of root.querySelectorAll("*")) {
    if (el.shadowRoot) walk(el.shadowRoot);
    if (el.localName !== "form") continue;
    // form.elements leaves out image buttons, linked by nesting or by the form attribute
    const images = [...el.getRootNode().querySelectorAll("input[type=image]")].filter(i => i.form === el);
    const shown = [...elements.call(el), ...images].filter(seen);
    if (!shown.length) continue;
    for (const a of [el, ...shown].map((e, i) => e.getAttribute(i ? "formaction" : "action"))) {
      try { if (a) out.push(new URL(a, document.baseURI).href); } catch (e) {}
    }
  }
})(document);
return out;
}"""

_BLOCKED = re.compile(
    r"access (to this (page|site) (has been )?)?denied|unusual traffic|(verify|confirm) (that )?you( a|['’])re (a )?human"
    r"|are you a robot|you (have been|are) blocked|request (was )?blocked|403 forbidden|pardon our interruption"
    r"|automated (queries|requests|access|traffic)", re.I)
# A confirm() the user's Submit yes covers: about sending the application, and nothing else to agree to.
_SENDING = re.compile(
    r"\b(submit|send|finish|finali[sz]e|complete)(ting|ing)?( (your|the|this|my))?( job)?( application| form)?( now)?"
    r"( for [^?.!]{1,60})?\s*[?.!]|\bapplication\b[^?.!]*\b(submit|submitted|send|sent)\b"
    r"|^\s*are you sure( you (want|wish|would like) to (continue|proceed))?\s*\??\s*$", re.I)
_MORE = re.compile(
    r"shar|partner|third.?part|market|newsletter|subscri|alerts?\b|offers|promot|e-?mails? (me|you)|\bsms\b|text message"
    r"|terms|conditions|polic|agree|consent|authori[sz]|allow|waive|background|talent|\bjoin\b|account|also"
    r"|\bfees?\b|charg|\bpay|[$£€]|credit|sell|delet|remov|discard|eras|withdraw|cancel|leav|without|quit", re.I)
# Buttons on a block page that lead nowhere new. Pressing them would be a retry or leaving.
_NO_WAY = re.compile(r"^(back|go back|go home|home|retry|try again|reload|refresh|help|contact|learn more|close)\b", re.I)


class Event(NamedTuple):
    kind: str  # alert, confirm, prompt, beforeunload, tab_followed, tab_left
    text: str = ""  # untrusted, shortened
    accepted: bool = False


def _short(text):
    return " ".join(str(text).split())[:200]


def _says(text):
    return f" The page says: {_short(text)}" if _short(text) else ""


def _host(url):
    """The exact host that receives data, or None when the URL sends nothing anywhere."""
    u = urlsplit(url)
    if u.scheme == "blob":  # blob:https://host/id belongs to that host
        return _host(u.path)
    if u.scheme in ("http", "https"):
        return u.hostname
    return None if u.scheme in ("", "about", "javascript", "data", "chrome-error") else u.scheme + ":"


class Interruptions:
    def __init__(self, page, *, prompt, say, confirmed_domains, should_stop):
        """confirmed_domains is the run's own list; a yes is appended to it."""
        self.current_page = page
        self.prompt, self.say, self.should_stop = prompt, say, should_stop
        self.confirmed_domains = confirmed_domains
        self.stopped = False  # the user answered a question here with Stop
        self._closed = self._own_click = False
        self._expected = None
        self._events, self._refused, self._left_banners, self._pages = [], set(), set(), []
        self._context = page.context
        self._context_listeners = [("dialog", self._on_dialog), ("page", self._on_page), ("close", self._on_close)]
        for name, fn in self._context_listeners:
            self._context.on(name, fn)
        self._watch(page)

    def close(self):
        for name, fn in self._context_listeners:
            self._context.remove_listener(name, fn)
        for page in self._pages:
            page.remove_listener("close", self._on_close)
            page.remove_listener("crash", self._on_close)
        self._context_listeners, self._pages = [], []

    @property
    def closed(self) -> bool:
        return self._closed or self.current_page.is_closed()

    def take_events(self) -> list[Event]:
        events, self._events = self._events, []
        return events

    # ----- listeners

    def _watch(self, page):
        self._pages.append(page)
        page.on("close", self._on_close)
        page.on("crash", self._on_close)

    def _on_close(self, what):
        # a tab we left alone, or the one we moved away from, may close freely
        if what is self._context or what is self.current_page:
            self._closed = True

    def _on_dialog(self, dialog):
        kind, text = dialog.type, _short(dialog.message)
        message = str(dialog.message)  # the whole text: a second request may sit past the shortened part
        accept = (kind == self._expected and dialog.page is self.current_page
                  and (kind != "confirm" or bool(_SENDING.search(message)) and not _MORE.search(message)))
        try:
            if accept:
                self._expected = None
                dialog.accept()
            else:
                dialog.dismiss()
        except PlaywrightError:
            accept = False  # the page went away with its dialog
        self._events.append(Event(kind, text, accept))
        if accept:
            lead = "I accepted the pop-up you approved."
        elif kind == "beforeunload":
            lead = "The page warned about leaving it. I stayed on the page."
        else:
            lead = "A pop-up appeared and I dismissed it."
        self.say(lead + _says(text))

    def _on_page(self, page):
        try:
            follow = self._own_click and page.opener() is self.current_page
        except PlaywrightError:
            follow = False
        if follow:
            self._own_click = False  # one click, one tab
            self.current_page = page
            self._watch(page)
            self._events.append(Event("tab_followed"))
            self.say("The button opened a new tab. I am continuing there.")
        else:
            self._events.append(Event("tab_left"))
            self.say("The site opened a new tab that I did not ask for. I am staying on this page.")

    @contextmanager
    def expect_dialog(self, kind):
        """Accept one dialog of this type, a confirm only if it asks about sending the application.
        Use only around a press the user approved."""
        self._expected = kind
        try:
            yield
        finally:
            self._expected = None

    @contextmanager
    def own_click(self):
        """Wrap the app's own click; a tab it opens becomes current_page."""
        self._own_click = True
        try:
            yield
            # shortcut: a tab that takes longer than this to appear is left, not followed
            try:
                self.current_page.wait_for_timeout(_TAB_WAIT_MS)
            except PlaywrightError:
                pass  # the click closed the page; `closed` reports it
        finally:
            self._own_click = False

    # ----- questions

    def _ask(self, question):
        self.say(messages.question(question.text, question.options))
        while (answer := self.prompt.ask(question)).action in ("repeat", "details"):
            pass
        if answer.action == "stop":
            self.stopped = True
        return answer

    # ----- cookie banner

    def cookie_banner(self, info) -> bool:
        """True when a button was pressed, so the page should be read again."""
        if info.dialog != "cookie banner" or self.should_stop():
            return False
        page = self.current_page
        control = reader.cookie_choice(page)
        if control is None:
            control = self._ask_banner(page)
        if control is None or self.should_stop():
            return False
        try:
            press_plain(page, control, should_stop=self.should_stop)
        except PressError:
            self.say("I did not press the cookie button. You can press it in the browser.")
            return False
        self.say("I pressed this cookie button." + _says(control.visible_text or control.accessible_name))
        return True

    def _ask_banner(self, page):
        raw = [(path, c) for path, d in reader._scan(page) for c in d["controls"]
               if c["banner"] and not c["link"] and not c["disabled"] and reader._words(c)]
        labels = [_short(reader._words(c)[0]) for _, c in raw]
        key = (_host(page.url), tuple(labels))
        if not raw or key in self._left_banners:
            return None
        answer = self._ask(Question(
            text="A cookie banner has no reject or necessary-only button. The choices are the page's "
                 "own button names. Which should I press?",
            kind="choice", options=[*labels, _LEAVE], can_skip=True, default_focus=_LEAVE))
        if answer.action == "answer" and answer.value in labels:
            i = labels.index(answer.value)
            return reader._controls(raw, ["other"] * len(raw), "p0")[i]
        self._left_banners.add(key)
        return None

    # ----- domains

    def form_targets(self, page) -> set[str]:
        """Other hosts that visible forms, or frames with fields, send to."""
        urls = []
        for frame, path, items in reader._meta(page)[0]:
            if path and items:
                urls.append(frame.url)
            try:
                urls += frame.evaluate(_ACTIONS)
            except PlaywrightError:
                continue  # navigating; the next check sees it
        return {h for u in urls if (h := _host(u))} - {_host(page.url)}

    def check_domain(self) -> bool:
        """The page's host and every form target are confirmed, asking once for each. False: stop."""
        page = self.current_page
        own = _host(page.url)
        wanted = [(own, f"This page is on a different domain, {own}. Continue there?")] if own else []
        wanted += [(h, f"A form on this page sends data to {h}. Is that all right?")
                   for h in sorted(self.form_targets(page))]
        for host, text in wanted:
            if host in self.confirmed_domains:
                continue
            if host in self._refused or self.should_stop():
                return False
            self.say(text)
            yes = ask_yes_no(self.prompt, text)
            if self.should_stop():  # a yes given around a Pause does not count
                return False
            if not yes:
                self._refused.add(host)
                return False
            self.confirmed_domains.append(host)
        return True

    # ----- sign-in, CAPTCHA, blocking

    def hand_over(self, info) -> str:
        """For a sign_in page: "done" or "stopped". Reads and fills nothing there."""
        if self.should_stop():
            return "stopped"
        if info.dialog == "captcha":
            need = "This page has a check that you are a person."
        elif re.search(r"expired|timed out", info.heading, re.I):
            need = "Your session has expired and the site wants you to sign in again."
        else:
            need = "This page needs you to sign in."
        # the page's words go last: the runner cuts everything after them once a private value was entered
        answer = self._ask(Question(
            text=f"{need} Do it yourself in the browser, then press Done.{_says(info.heading)}", kind="handoff"))
        return "done" if answer.action == "done" and not self.should_stop() else "stopped"

    def blocked_by_site(self, page) -> bool:
        """A refusal page with nothing to fill, solve or press. Call before hand_over."""
        data = reader._scan(page)
        if any(items for _, _, items in reader._meta(page)[0]) or any(d["captcha"] or d["password"] for _, d in data):
            return False
        for _, d in data:
            for c in d["controls"]:
                words = reader._words(c)
                if c["banner"] or c["disabled"] or (words and all(_NO_WAY.search(w) for w in words)):
                    continue
                if not c["link"] or any(reader._LINK_FORWARD.search(w) for w in words):
                    return False
        try:
            title = page.title()
        except PlaywrightError:
            title = ""
        return any(_BLOCKED.search(t) for t in [title] + [line for _, d in data for line in d["lines"]])
