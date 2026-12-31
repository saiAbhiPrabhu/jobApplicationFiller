"""The page loop: read, match, ask, fill, verify, then a yes before every Next and before Submit.

Everything runs on the thread that owns `page`; only `Commands` is touched from other threads.
"""

import os
import re
import signal
import threading
import time
import uuid
from datetime import date
from decimal import Decimal
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError

from app import announcer as messages
from app.drafter import draft_answer, job_text, label_control
from app.filler import FillError, PressError, fill, press, press_plain
from app.handoff import ALT_TAB, FakeSwitch, private_entry
from app.interrupts import Interruptions
from app.matcher import match_page, resolve_option
from app.policy import PolicyError, PolicyGate, raise_sensitivity
from app.prompts import Question, ask_valid, ask_yes_no, parse_yes_no
from app.reader import FieldGone, find, install, read_page, wait_settled
from app.receipt import Receipt
from app.schemas import Result, RunState, Sensitivity, State
from app.storage import StorageError
from app.user_profile import (InputError, SavedAnswer, can_save_answer, check_resume, clean_email,
                              clean_job_url, clean_month, clean_phone, clean_required, get_value,
                              reject_forbidden)
from app.verifier import (PRIVATE_NOW, file_lines, received_lines, review_differences, user_enters_state,
                          value_now, verify_advance, verify_field, verify_submission)

NORMAL, ENTERS = Sensitivity.NORMAL, Sensitivity.USER_ENTERS

S = State
_MOVES = {
    S.CONFIRMING_JOB: {S.READING},
    S.READING: {S.FILLING, S.REVIEWING, S.USER_CONTROL, S.SUBMITTED},
    S.FILLING: {S.VERIFYING, S.WAITING_FOR_USER},
    # not ADVANCING: every Next needs a summary and a yes first (R30)
    S.VERIFYING: {S.FILLING, S.REVIEWING, S.WAITING_FOR_USER},
    S.WAITING_FOR_USER: {S.READING, S.ADVANCING},
    S.USER_CONTROL: {S.READING},
    # unclear: a Next that turned out to send
    S.ADVANCING: {S.READING, S.WAITING_FOR_USER, S.SUBMIT_UNCLEAR},
    S.REVIEWING: {S.SUBMITTING, S.READING},
    S.SUBMITTING: {S.SUBMITTED, S.SUBMIT_UNCLEAR, S.READING},
    S.SUBMIT_UNCLEAR: {S.SUBMITTED, S.SUBMITTING},
    S.PAUSED: {S.READING},
    S.SUBMITTED: set(),
    S.STOPPED: {S.CONFIRMING_JOB},
}
for _state, _to in _MOVES.items():  # any active state can pause or stop
    if _state not in (S.SUBMITTED, S.STOPPED):
        _to |= {S.STOPPED} | ({S.PAUSED} - {_state})

START_NOTICE = ("This site may receive your uploads and partial answers before the final Submit. "
                "Do you want to continue?")
_GROUP_NAMES = {"contact": "contact details", "work": "work history", "education": "education",
                "links": "links", "files": "files", "saved_answers": "saved answers",
                "eligibility": "work eligibility"}
_GOOD = ("verified", "confirmed_by_user")
# an error worded like this may mean the application did go out
_MAYBE_SENT = re.compile(r"submitted|received|\bsent\b|confirmation", re.I)
CHANGE, BROWSER, STOP = "Change an answer", "I'll do it in the browser", "Stop"
KEEP = "Change nothing"
EARLIER = "Answers on earlier pages must be changed with the site's own Back button."
# profile list, the word for one entry, what its "Add" button says
_REPEATS = (("work", "job", r"\b(job|work|position|employ\w*|experience)\b"),
            ("education", "school", r"\b(education|school|degree)\b"))


class Commands:
    """What the window calls from its own thread. Everything returns at once: whatever needs
    the browser is only flagged here and done by the runner after its current step."""

    def __init__(self):
        self._lock = threading.Lock()
        self.paused = self.stopped = self.locked = False
        self.pauses = 0  # lets the runner notice a Pause and Resume that both happened between checks
        self.announcer = self.voice = self.switcher = None  # the runner fills these in
        self.detail = ""  # what Details reads out
        self.started = threading.Event()
        self.running = False  # set by the runner
        self.change = self.skipping = self.goto = self._in_browser = False
        # for Stop: kill closes the browser when a page script holds the runner (see kill_switch)
        self.kill = None
        self.told_stop = False
        self.runs, self.grace = 0, 0.0  # grace: how long a pressed Submit may still be checked

    def _tell(self, text):
        if self.announcer:
            self.announcer.say(text)

    def start(self):
        # a run in progress keeps its Stop: Start must not revive it
        if not self.running and not self.locked:
            self.paused = self.stopped = False
            self.change = self.skipping = self.goto = False
            self.started.set()

    def repeat(self):
        if self.announcer:
            self.announcer.repeat()

    def details(self):
        self._tell(self.detail or "There are no more details.")

    def change_answer(self):
        self.change = True
        self._tell("I will ask which answer to change after this step.")

    def skip(self):
        self.skipping = True
        self._tell("I will skip the next field if it can be skipped.")

    def go_to_field(self):
        self.goto = True
        self._tell("I will go to the field after this step.")

    def talk(self):
        if self.voice:  # closing the microphone runs recognition, which is slow
            threading.Thread(target=self.voice.press_talk, daemon=True).start()

    def done(self):
        self._tell("Nothing is waiting for Done.")

    def switch(self):
        # to_app is a plain Win32 call; reaching the browser needs the runner's thread
        if self._in_browser and self.switcher:
            self.switcher.to_app()
            self._in_browser = False
        else:
            self._in_browser = True
            self.go_to_field()

    def toggle_pause(self):
        with self._lock:
            if self.locked:
                return
            self.paused = not self.paused
            self.pauses += self.paused

    def stop(self):
        first = self.running and not self.stopped
        self.stopped = True
        if not first:
            return
        self.told_stop = True
        if self.announcer:
            self.announcer.stop_speech()
            self.announcer.say("Stopped. Submit was already pressed, so I am still checking the result."
                               if self.grace else "Stopped.", urgent=True)
        timer = threading.Timer(3 + self.grace, self._force, (self.runs,))
        timer.daemon = True
        timer.start()

    def _force(self, run):
        """A page script that never yields blocks every browser call; only killing the browser ends it."""
        if self.running and self.runs == run and self.kill:
            self.kill()

    def lock(self):
        with self._lock:
            self.locked = self.paused = True
            self.pauses += 1

    def unlock(self):
        self.locked = False  # still paused: the user presses Resume

    def should_stop(self) -> bool:
        return self.paused or self.stopped


class _Stop(Exception):
    pass


class _Reread(Exception):
    pass


def _words(label):
    """A label without digits, so a character counter in it changes nothing."""
    return re.sub(r"\d+", "", label)


def _spoken(record):
    """An answer as it is read out. Only a file is cut to its name: dates and links have slashes too."""
    value = str(record["value"])
    return os.path.basename(value) if record["field"].kind == "file" else value


def _key(page_no, f):
    return f"{page_no} {f.frame_path} {f.locator} {f.kind} {_words(f.label)}"


def _shape(info):
    return info.step_text, info.heading, [_words(f.label) for f in info.fields]


def kill_switch(browser):
    """For Commands.kill: ends this Chromium's process. Made on the browser's thread, safe to call
    from any other. None when the process can't be found."""
    try:
        session = browser.new_browser_cdp_session()
        processes = session.send("SystemInfo.getProcessInfo")["processInfo"]
        session.detach()
        pid = next(p["id"] for p in processes if p["type"] == "browser")
    except (PlaywrightError, KeyError, StopIteration):
        return None

    def kill():
        try:
            os.kill(pid, signal.SIGTERM)  # TerminateProcess on Windows
        except OSError:
            pass  # already gone

    return kill


class Runner:
    def __init__(self, page, *, url, profile, config, prompt, announcer, log, adapter=None,
                 commands, test_mode=False, switch=None, voice=None, receipts=None):
        self.lost = False  # the browser closed or crashed: the application starts over
        self.page, self.profile, self.config = page, profile, config
        self.prompt, self.announcer, self.log, self.adapter = prompt, announcer, log, adapter
        self.commands, self.test_mode = commands, test_mode
        self.switch, self.voice = switch or FakeSwitch(ok=False), voice
        commands.announcer, commands.voice, commands.switcher = announcer, voice, self.switch
        self.receipts = receipts  # folder for proof, or None
        self._receipt, self._receipt_failed = None, False
        self._it = None
        self.private_entered = False  # a private value may have been in a page during this run
        self.signed_in_on = None  # host of the page after a finished sign-in hand-over
        self._signing_in = False  # a password page has been in the user's hands
        self._unsafe = set()  # pages whose screenshot could show a repeated private value
        self._redo = {}  # key -> the record a changed answer replaces
        self._current = None  # the field last worked on
        self._banners = {}  # page number -> cookie buttons pressed
        self._job_text = None  # read once, before the first fill
        self._labels = {}  # key -> the guess the user confirmed, or None
        self._added = {}  # (page number, profile list) -> sections added, or None once declined
        self.state = RunState(run_id=str(uuid.uuid4()), url=url)
        self.gate = PolicyGate(self.state.run_id)
        self._pauses = commands.pauses
        self._n = 1  # page number
        self._done = {}    # key -> what became of the field
        self._wanted = {}  # key -> (value, answered_by) the user settled on
        self._match = {}   # key -> (profile key or None, raised sensitivity)
        self._errors = {}  # key -> the site's message, so the field is asked, not refilled
        self._rechecks = {}
        self._planned = set()
        self._tries = 0
        self._settled = False  # the verifier has just waited for the page
        self._spent = Decimal(0)

    # ----- state, speech, questions

    def _move(self, state):
        if state not in _MOVES[self.state.state]:
            raise ValueError(f"illegal transition: {self.state.state} to {state}")
        self.state.resume_state = self.state.state if state == S.PAUSED else None
        self.state.wait_reason = "answer" if state == S.WAITING_FOR_USER else None
        self.state.state = state

    def _say(self, text, urgent=False):
        self.announcer.say(text, urgent)

    def _from_page(self, text):
        """Interruption messages. A site can put the private value in a pop-up."""
        hush = self.private_entered or self._signing_in
        self._say(text.split(" The page says: ")[0] if hush else text)

    def _to_reading(self):
        if self.state.state in (S.FILLING, S.VERIFYING):
            self._move(S.WAITING_FOR_USER)
        if self.state.state in (S.WAITING_FOR_USER, S.ADVANCING, S.USER_CONTROL, S.SUBMITTING, S.REVIEWING):
            self._move(S.READING)

    def _user_control(self):
        self._to_reading()
        self._move(S.USER_CONTROL)

    def _check(self):
        """Raises after a Stop, and after a Pause once it is over so the page is read again."""
        c = self.commands
        if not c.stopped and (c.paused or c.pauses != self._pauses):
            self.gate.cancel_submit_tokens()
            # the start questions are asked again instead: paused only leads to reading
            active = self.state.state != S.CONFIRMING_JOB
            if active:
                self._move(S.PAUSED)
            while c.paused and not c.stopped:
                self.page.wait_for_timeout(50)
            self._pauses = c.pauses
            if not c.stopped:
                if active:
                    self._move(S.READING)
                raise _Reread
        if c.stopped:
            raise _Stop

    def _waiting(self):
        if self.state.state == S.READING:
            self._move(S.FILLING)
        if self.state.state in (S.FILLING, S.VERIFYING):
            self._move(S.WAITING_FOR_USER)

    def _filling(self):
        if self.state.state in (S.WAITING_FOR_USER, S.ADVANCING):
            self._move(S.READING)
        if self.state.state != S.FILLING:
            self._move(S.FILLING)

    def _ask(self, question, check=lambda v: v, error=""):
        """The caller records the answer, then calls _check()."""
        self._check()
        self._waiting()
        if error:
            self._say(error)
        self._say(messages.question(question.text, question.options if len(question.options) <= 20 else ()))
        if error:  # ask_valid starts with no error, so show the first one through the prompt
            question = question.model_copy(update={"text": f"{error} {question.text}"})
        answer = ask_valid(self.prompt, question, check, self._say)
        if answer.action == "stop" or self.commands.stopped:
            raise _Stop
        return answer

    def _yes(self, text, **kw):
        self._check()
        if self.state.state != S.REVIEWING:
            self._waiting()
        self._say(text)
        yes = ask_yes_no(self.prompt, text, **kw)
        self._check()  # a yes given around a Pause no longer counts
        return yes

    def _choose(self, text, options):
        chosen = self._ask(Question(text=text, kind="choice", options=options),
                           lambda v: self._option(v, options)).value
        self._check()
        return chosen

    def _handoff(self, text, before):
        """before: the page as last read. A different page afterwards gets new records."""
        private = [f for f in before.fields if f.sensitivity == ENTERS]
        if private:  # no pop-up text, page text or picture from here on
            self.private_entered = True
            self._unsafe.add(self._n)
        self._ask(Question(text=text, kind="handoff"))
        self._check()
        for f in private:
            key = _key(self._n, f)
            try:
                filled, error = user_enters_state(self.page, f)
            except FieldGone:
                continue
            if filled and not error:
                self._record(f, "confirmed_by_user", "user", None)
            elif not filled and self._done.get(key, {}).get("status") != "skipped":
                self._done.pop(key, None)
        self._new_page_if_changed(before)
        if private:
            self._unsafe.add(self._n)

    def _new_page_if_changed(self, before):
        if _shape(self._read()) != _shape(before):
            self._n += 1
            self._tries = 0

    # ----- private fields

    def _boxes(self, f, info):
        """f, or every box of one split number."""
        # shortcut: a split number is short-maxlength boxes of one section and rule; boxes
        # without maxlength are handed over one at a time
        def short(x):
            return x.sensitivity == ENTERS and not x.disabled and x.max_length and x.max_length <= 4

        if not short(f):
            return [f]
        same = lambda x: (x.frame_path, x.section, x.section_index, x.sensitivity_reason)
        return [x for x in info.fields if short(x) and same(x) == same(f)]

    def _sensitive_entry(self, f, info):
        boxes = [x for x in self._boxes(f, info) if _key(self._n, x) not in self._done]
        self._user_control()
        self.private_entered = True
        frame = self.page.main_frame
        for i in f.frame_path:
            frame = frame.child_frames[i]
        outcome = private_entry(self.page, boxes, domain=urlsplit(frame.url).hostname, prompt=self.prompt,
                                say=self._say, voice=self.voice, switch=self.switch,
                                should_stop=self.commands.should_stop)
        if outcome not in ("entered", "skipped"):
            self._unsafe.add(self._n)
        if outcome == "submitted_by_user":  # before _check: a Stop must not lose this
            self._user_submitted(info)
            return
        self._check()
        if outcome == "stopped":
            raise _Stop
        for x in boxes:
            status = {"entered": "confirmed_by_user", "skipped": "skipped"}.get(outcome, "failed")
            if status == "skipped":
                key = _key(self._n, x)
                try:
                    filled = user_enters_state(self.page, x)[0]
                except FieldGone:
                    filled = True
                if filled:  # skipping does not empty the box, so it must not be called blank
                    if key in self._redo:
                        self._done[key] = self._redo.pop(key)
                        continue
                    self._say(f"{x.label} is not empty, so it is not skipped.")
                    status = "failed"
            self._record(x, status, "user", None)

    def _user_submitted(self, info):
        """The user sent the form. Look for the confirmation; never press anything."""
        self._say("The form was submitted by you, not by me. I will not press Submit.", urgent=True)
        self._to_reading()
        self._move(S.REVIEWING)
        self._move(S.SUBMITTING)
        self.state.submit_pressed = True  # first, so that any failure below reads as unclear
        self.log.mark_pressed(self.state.url, self.state.company, self.state.job_title)
        self.announcer.start_working()
        result, after, text, number = verify_submission(
            self.page, info, info.page_id, timeout=self.config.time_limits.submit_confirm_s)
        self.announcer.stop_working()
        if result.status == "verified":
            self._succeeded(after, text, number)
        else:
            self._move(S.SUBMIT_UNCLEAR)
            self._say("I can't confirm that your submission went through. I won't press Submit.", urgent=True)

    # ----- interruptions

    def _interruptions(self, info):
        it = self._it
        if it.closed:
            raise PlaywrightError("closed")
        if self._banners.get(self._n, 0) < 2:  # a banner that stays up must not loop
            pressed = it.cookie_banner(info)
            self._check()
            if it.stopped:
                raise _Stop
            if pressed:
                self._banners[self._n] = self._banners.get(self._n, 0) + 1
                raise _Reread
        allowed = it.check_domain()
        self._check()
        if not allowed:
            self._say("I am not continuing there, so I am stopping.")
            raise _Stop
        if not info.fields and info.page_type != "confirmation" and it.blocked_by_site(self.page):
            self._say("This site is blocking automated access. I am stopping and will not try again.")
            raise _Stop
        if info.page_type == "sign_in":
            self._user_control()
            self._signing_in = True
            done = it.hand_over(info) == "done"
            self._check()
            if not done:
                raise _Stop
            if info.dialog != "captcha":
                self.signed_in_on = urlsplit(self.page.url).hostname
            self._new_page_if_changed(info)
            raise _Reread

    def _press(self, click):
        """The app's own click: a tab it opens becomes the page."""
        try:
            with self._it.own_click():
                click()
        finally:
            self.page = self._it.current_page

    # ----- drafting and repeated sections

    def _model_on(self):
        return self.config.drafting and self.adapter is not None

    def _draft_answer(self, f):
        """(value, answered_by) from an approved draft, (None, _) for Skip, or None: ask as usual."""
        if not self._model_on():
            return None
        self._check()
        self._waiting()
        # shortcut: nothing in the app reads text out of the resume file yet, so none is sent
        out = draft_answer(f, profile=self.profile, job_text=self._job_text or "", adapter=self.adapter,
                           prompt=self.prompt, say=self._say, spent=self._spent, cap=self.config.spending_cap,
                           retries=self.config.time_limits.model_retries)
        self._spent += out.cost
        self._check()
        if out.action == "stop":
            raise _Stop
        if out.action == "own":
            return None
        return out.text, "draft_approved" if out.action == "use" else "user"

    def _guess_label(self, item, key):
        """A confirmed name for a control that has none. May raise the field's class."""
        if key not in self._labels:
            self._check()
            self._waiting()
            out = label_control(self.page, item, adapter=self.adapter, prompt=self.prompt, say=self._say,
                                spent=self._spent, cap=self.config.spending_cap)
            self._spent += out.cost
            self._labels[key] = out.label
            self._check()
            if key in self._match and out.sensitivity != item.sensitivity:
                self._match[key] = (None, out.sensitivity)
                raise _Reread
        return self._labels[key]

    def _repeated_sections(self, info):
        """Add another job or school while the profile has more than the page shows."""
        adds = [(c, f"{c.visible_text} {c.accessible_name}".lower()) for c in info.controls
                if c.role == "other" and not c.disabled]
        adds = [(c, words) for c, words in adds if re.search(r"\badd\b", words)]
        keys = [self._match[_key(self._n, f)][0] or "" for f in info.fields]
        for name, word, rx in _REPEATS:
            have = len(getattr(self.profile, name))
            shown = {k.split("]")[0] for k in keys if k.startswith(f"{name}[")}
            added = self._added.get((self._n, name), 0)
            control = next((c for c, words in adds if re.search(rx, words)), None)
            if control is None or not shown or added is None:
                continue
            count = max(len(shown), added + 1)  # an entry with nothing to fill still counts
            if have <= count:
                continue
            if not self._yes(f"Your profile has {have} {word}s and this page shows {count}. Add another {word}?"):
                self._added[self._n, name] = None
                continue
            try:
                self._press(lambda: press_plain(self.page, control, should_stop=self.commands.should_stop))
            except PressError as e:
                self._check()
                self._say("The Add button tried to send the form, which I blocked."
                          if e.reason == "tried_to_submit"
                          else "I couldn't press the Add button. You can add it in the browser.")
                self._added[self._n, name] = None
                continue
            end = time.monotonic() + 5
            while len(self._read().fields) <= len(info.fields):
                if time.monotonic() > end:
                    self._say("No new section appeared.")
                    self._added[self._n, name] = None
                    break
                self.page.wait_for_timeout(200)
            else:
                self._added[self._n, name] = count
            raise _Reread

    # ----- proof

    def _keep_receipt(self, act) -> bool:
        """A receipt problem is said once and changes nothing else."""
        if self._receipt is None:
            return False
        try:
            act(self._receipt)
            return True
        except Exception:  # its text could hold page values
            self._receipt_problem()
            return False

    def _receipt_problem(self):
        if not self._receipt_failed:
            self._receipt_failed = True
            self._say("I couldn't save the receipt, so there may be no proof of this run.")

    def _open_receipt(self):
        if self.receipts is None:
            return
        try:
            self._receipt = Receipt(self.receipts, self.state.run_id, self.state.company,
                                    self.state.job_title, self.state.url)
        except Exception:
            self._receipt_problem()

    def _prove(self, info):
        """Masked screenshot. receipt.py decides what it may show."""
        self._keep_receipt(lambda r: r.capture_page(
            self.page, info.page_id, info.fields, page_type=info.page_type, blocked=self._n in self._unsafe))

    def _note(self, f, key, status, by, value):
        if f.sensitivity == ENTERS:
            value = None
        elif f.kind == "file" and value:
            value = os.path.basename(str(value))  # the folder names the Windows user
        # field_id moves when fields appear, so the receipt row is keyed like the record
        row = f.model_copy(update={"field_id": key, "label": f.label or "Unlabeled field"})
        result = Result(field_id=key, status=status, answered_by=by)
        self._keep_receipt(lambda r: r.add_result(f"p{self._n}", row, result, value))

    def _save_receipt(self) -> bool:
        outcome = ("submitted" if self.state.state == S.SUBMITTED
                   else "unclear" if self.state.submit_pressed else "stopped")

        def save(r):
            r.set_outcome(outcome)
            r.save()

        return self._keep_receipt(save)

    def _succeeded(self, after, text, number):
        self.log.mark_submitted(self.state.url)
        self._move(S.SUBMITTED)
        self._keep_receipt(lambda r: r.capture_page(self.page, "confirmation", [], page_type="confirmation"))
        self._keep_receipt(lambda r: r.set_confirmation(text, number))
        self._say(messages.success(number, receipt_saved=self._save_receipt()), urgent=True)

    # ----- start

    def run(self) -> RunState:
        self.commands.runs += 1
        self.commands.told_stop, self.commands.grace = False, 0.0
        self.commands.running = True
        try:
            self._start()
            # confirmed_domains is assigned by now, and a yes is appended to that same list
            self._it = Interruptions(self.page, prompt=self.prompt, say=self._from_page,
                                     confirmed_domains=self.state.confirmed_domains,
                                     should_stop=self.commands.should_stop)
            self._open_receipt()
            while self.state.state not in (S.SUBMITTED, S.SUBMIT_UNCLEAR, S.STOPPED):
                try:
                    self._step()
                except _Reread:
                    continue
        except _Stop:
            self._end("Stopped.")
        except StorageError as e:
            self._end(f"{e} I am stopping.")
        except PlaywrightError:  # its text can hold page values, so it is dropped
            # only once the user has been asked something, so a restart can't loop on its own
            self.lost = not self.commands.stopped and bool(self.state.company)
            self._end("Stopped." if self.commands.stopped else "The browser closed or stopped responding.")
        except Exception as e:  # only the type is said: the text could hold a value
            self._end(f"Something went wrong inside the app ({type(e).__name__}). I am stopping.")
        finally:
            if self._it:
                self._it.close()
            self._save_receipt()
            self.commands.running = False
        return self.state

    def _end(self, message):
        self.gate.cancel_submit_tokens()
        self.announcer.stop_working()
        if self.state.state == S.SUBMITTING and self.state.submit_pressed:
            self._move(S.SUBMIT_UNCLEAR)
            self._say(messages.unclear())
            return
        if self.state.state not in (S.STOPPED, S.SUBMITTED, S.SUBMIT_UNCLEAR):
            self._move(S.STOPPED)
        if not (message == "Stopped." and self.commands.told_stop):  # Stop has said it already
            self._say(message)

    def _start(self):
        try:
            url = clean_job_url(self.state.url, allow_test_hosts=self.test_mode)
        except InputError as e:
            self._say(str(e))
            raise _Stop from None
        install(self.page.context)
        opened = False
        while True:
            try:
                self._check()
                if not opened:
                    # shortcut: one navigation may block for up to 30 s; Stop is seen right after it
                    try:
                        self.page.goto(url, wait_until="commit", timeout=30000)
                        # a redirect can leave https
                        clean_job_url(self.page.url, allow_test_hosts=self.test_mode)
                    except (PlaywrightError, InputError):
                        self._say("I can’t open that as a secure job link.")
                        raise _Stop from None
                    opened = True
                wait_settled(self.page, 30, self.commands.should_stop)
                self._check()
                info = read_page(self.page, "p0")
                domain = urlsplit(self.page.url).hostname
                heading = info.job_heading or self.page.title() or "This job"
                title, _, company = heading.partition(" at ")
                self.state.company, self.state.job_title = company or domain, title
                if not self._yes(messages.start(title, self.state.company, domain)):
                    raise _Stop
                if not self._yes(START_NOTICE):
                    raise _Stop
                earlier = self.log.find(url)
                if earlier:
                    what = ("You already submitted this job" if earlier["status"] == "submitted"
                            else "An earlier submission of this job is unclear")
                    if not self._yes(f"{what}. Do you want to apply again?"):
                        raise _Stop
                break
            except _Reread:
                continue
        self.state.confirmed_domains = [domain]
        self._move(S.READING)

    # ----- one look at the page, one thing done

    def _step(self):
        self._check()
        self._to_reading()
        if self._n > self.config.time_limits.max_pages:
            self._say(f"This run reached {self.config.time_limits.max_pages} pages, so I am stopping.")
            raise _Stop
        info = self._read()
        self._interruptions(info)
        if self._job_text is None and self._model_on():
            self._job_text = job_text(self.page)
        if info.page_type == "confirmation":
            self.log.mark_pressed(self.state.url, self.state.company, self.state.job_title)
            self.state.submit_pressed = True
            self._say("The page shows that the application was received.")
            self._succeeded(info, "The page showed that the application was received.", "")
            return
        if info.fields:
            self._move(S.FILLING)
        self._plan(info)
        self._drop_changed(info)
        if self.commands.change:
            self._change(info)
            return
        pending = [f for f in info.fields if not f.disabled and _key(self._n, f) not in self._done]
        if self.commands.goto:
            self._go_to_field(info, self._current or (pending[0] if pending else None))
            return
        if pending:
            # the resume first, private fields last
            order = lambda f: (f.sensitivity == ENTERS, self._match[_key(self._n, f)][0] != "files.resume")
            self._field(min(pending, key=order), info)
            return
        if self.state.state == S.FILLING:
            self._move(S.VERIFYING)
        self._repeated_sections(info)
        self._forward(info)

    def _go_to_field(self, info, f):
        self.commands.goto = False
        if f is None:
            self._say("There is no field to go to on this page.")
            return
        f = next((x for x in info.fields if _key(self._n, x) == _key(self._n, f)), f)
        if f.sensitivity == ENTERS:  # only the guarded hand-over may put the user in a private box
            for x in self._boxes(f, info):
                key = _key(self._n, x)
                if key in self._done:
                    self._redo[key] = self._done.pop(key)
            self._sensitive_entry(f, info)
            return
        switched = self.switch.to_browser()
        try:
            find(self.page, f).first.focus(timeout=800)
        except (FieldGone, PlaywrightError):
            self._say("I can't find that field now.")
            return
        if not switched:
            self._say(ALT_TAB)
        # the app changes nothing while the user is in the browser
        self._user_control()
        self._handoff("You are at the field in the browser. Press Done when you are back.", info)
        self.switch.to_app()

    def _read(self):
        if not self._settled:
            wait_settled(self.page, 10, self.commands.should_stop)
        self._settled = False
        self._check()
        info = read_page(self.page, f"p{self._n}")
        self.state.page_index = self._n
        return self._blank(info)

    def _blank(self, info):
        """Applies a class the model raised, which the reader does not know about."""
        for i, f in enumerate(info.fields):
            key = _key(self._n, f)
            raised = self._match.get(key, (None, None))[1]
            if raised:
                update = {"sensitivity": raise_sensitivity(f.sensitivity, raised)}
                if update["sensitivity"] == ENTERS:
                    update |= {"current_value": None, "error_text": None}
                info.fields[i] = f.model_copy(update=update)
                if update["sensitivity"] == ENTERS:
                    info.page_errors = []
            if info.fields[i].sensitivity == ENTERS:
                self._forget(key, info.fields[i])
        return info

    def _forget(self, key, f):
        """A field became private after the app had a value for it: every stored copy goes."""
        rec = self._done.get(key)
        held = [store.pop(key, None) for store in (self._wanted, self._errors, self._redo)]
        if rec and not rec.get("typed"):
            del self._done[key]  # it is pending again, so the user is handed the field
            self.private_entered = True
            self.profile = self.profile.model_copy(update={"saved_answers": [
                a for a in self.profile.saved_answers if a.question != f.label]})
        if rec and not rec.get("typed") or any(held):
            self._note(f, key, "could_not_confirm", None, None)

    def _plan(self, info):
        new = [f for f in info.fields if _key(self._n, f) not in self._match]
        if not new:
            return
        cap = self.config.spending_cap if self.adapter else Decimal(0)  # no model: fixed rules only
        out = match_page(new, self.profile, self.adapter, confidence=self.config.confidence,
                         spent=self._spent, cap=cap, retries=self.config.time_limits.model_retries)
        self._spent += out.cost
        for f in new:
            m = out.matches.get(f.field_id)
            self._match[_key(self._n, f)] = (m.profile_key if m else None, out.raised.get(f.field_id))
        if self._n not in self._planned:
            self._planned.add(self._n)
            if self._n == 1 and (not self.adapter or out.error or out.rules_only):
                self._say("The model is not available, so I am using fixed rules only.")
            usable = sum(not f.disabled for f in info.fields)
            heading = "" if self._n in self._unsafe else info.heading  # it may repeat a private value
            self._say(messages.page_plan(info.step or self._n, info.total, heading, usable,
                                         len(out.matches), usable - len(out.matches)))
            for region in info.closed_regions:
                self._say(f"Part of this page cannot be read: {region}.")

    def _drop_changed(self, info):
        """A site can overwrite late. A changed field is looked at again."""
        for f in info.fields:
            key = _key(self._n, f)
            rec = self._done.get(key)
            if rec and f.sensitivity != ENTERS and f.current_value != rec["seen"]:
                self._rechecks[key] = self._rechecks.get(key, 0) + 1
                if self._rechecks[key] > 3:
                    rec.update(seen=f.current_value, status="could_not_confirm")
                    self._note(f, key, rec["status"], rec["by"], rec["value"])
                    self._say(f"The site keeps changing {f.label}.")
                else:
                    del self._done[key]

    def _changed(self, before):
        info = self._read()
        return info.fingerprint != before.fingerprint or any(
            (rec := self._done.get(_key(self._n, f))) is None and not f.disabled
            or rec and f.sensitivity != ENTERS and f.current_value != rec["seen"]
            for f in info.fields)

    # ----- one field

    def _field(self, f, info):
        key = _key(self._n, f)
        self._current = f
        self.commands.detail = " ".join(filter(None, [
            f"{f.label or 'Unlabeled field'}.", f.section and f"Section: {f.section}.",
            "Required." if f.required else "Optional.", f.help_text,
            f.options and f"Options: {', '.join(f.options)}."]))
        if self.commands.skipping:
            self.commands.skipping = False
            if f.required or not f.is_empty:
                self._say(f"You can't skip {f.label or 'this field'}.")
            elif f.sensitivity != ENTERS:  # a private field has its own Skip button
                return self._record(f, "skipped", "user", None)
        if f.sensitivity == ENTERS:
            return self._sensitive_entry(f, info)
        redo = key in self._redo
        profile_key = self._match[key][0]
        value, by = self._wanted.get(key) or (
            (get_value(self.profile, profile_key), "profile") if profile_key else (None, None))
        error = self._errors.pop(key, "")
        if redo:  # the user asked to change it, so they are asked, whatever is there
            value = by = None
        if f.sensitivity != NORMAL and value is not None and key not in self._wanted:
            if self._yes(f"{f.label}: your profile says {value}. Should I use it?", sensitive=True):
                self._wanted[key] = (value, by)
            else:
                value = by = None
        if not f.is_empty and not error and not redo:
            if value is None:
                if f.sensitivity == NORMAL:
                    return self._keep(f, f.current_value, "site_prefill")
                keep = self._yes(f"{f.label}: the page already has {f.current_value}. Is that right?",
                                 sensitive=True)
                if keep:
                    return self._keep(f, f.current_value, "site_prefill")
            else:
                seen = verify_field(self.page, f, value, timeout=self._limit(f),
                                    should_stop=self.commands.should_stop)
                self._check()
                if seen.status == "verified":
                    self._settled = True
                    return self._record(f, seen.status, by, value)
                if "value_read_back" in seen.evidence:
                    error = "The site shows an error for this answer."
                elif f.kind != "file" and f.current_value != value:
                    options = [f.current_value, value]
                    chosen = self._ask(
                        Question(text=f"{f.label}: the site shows {f.current_value}, and you have {value}. "
                                      "Which one should I keep?", kind="choice", options=options,
                                 sensitive=f.sensitivity != NORMAL),
                        lambda v: self._option(v, options)).value
                    if chosen == f.current_value:
                        self._wanted[key] = (chosen, "site_prefill")
                        self._check()
                        return self._keep(f, chosen, "site_prefill")
                    value = chosen
                    self._wanted[key] = (value, by)
                    self._check()
        asked = value is None or bool(error)
        for again in (False, True):
            if asked:
                value, by = self._answer(f, error)
                if value is None:
                    self._check()
                    if redo:
                        self._done[key] = self._redo.pop(key)
                        self._say(f"I left {f.label} as it was.")
                        return
                    if self._now(f).is_empty:
                        return self._record(f, "skipped", "user", None)
                    # skipping does not empty the box, so it must not be called blank
                    self._say(f"{f.label} is not empty, so it is not skipped.")
                    return self._record(f, "failed", "site_prefill", self._now(f).current_value)
                self._wanted[key] = (value, by)
                self._check()
            result = self._enter(f, value, by, info)
            if result == "verified":
                self._settled = True
                self._record(f, result, by, value)
                if asked and by == "user" and profile_key is None:
                    self._offer_save(f, value)
                return
            if result == "private":
                return self._record(f, "failed", by, value)  # records nothing: the user is handed it
            error = {"not_offered": "That isn’t one of the options.",
                     "too_long": "That answer is too long for this field.",
                     "file_missing": "I can’t find that file.",
                     "file_type": "This site doesn’t accept that file type."}.get(result)
            if again or not error:
                break
            asked = True
        right = self._yes(f"I couldn't confirm {f.label}. Check it in the browser. Is it right?")
        self._record(f, "confirmed_by_user" if right else "failed", by, value)

    def _limit(self, f):
        limits = self.config.time_limits
        return limits.upload_s if f.kind == "file" else limits.field_fill_s

    def _enter(self, f, value, by, info):
        """Fill and verify, once more if needed. Returns "verified" or why not."""
        reason, already = "failed", []
        if f.kind == "file":
            try:
                check_resume(value, f.accept.split(","))
            except InputError:
                return "file_type" if os.path.isfile(str(value)) else "file_missing"
            already = file_lines(self.page, f, value)
        for attempt in (1, 2):
            self._check()
            self._filling()
            token = self.gate.issue_fill(f, info.fingerprint, user_approved=_key(self._n, f) in self._wanted)
            try:
                fill(self.page, f, value, gate=self.gate, token=token, fingerprint=info.fingerprint,
                     second_try=attempt == 2, should_stop=self.commands.should_stop)
            except FillError as e:
                self._check()
                reason = e.reason
                if reason == "tried_to_submit":
                    self._say(f"The site tried to send the form while I was filling {f.label or 'a field'}, "
                              "which I blocked.", urgent=True)
                if reason != "gone":
                    break
                continue
            self._move(S.VERIFYING)
            result = verify_field(self.page, f, value, timeout=self._limit(f),
                                  attempts=attempt, answered_by=by, should_stop=self.commands.should_stop,
                                  already=already)
            self._check()
            if result.status == "verified":
                return result.status
            if self._now(f).sensitivity == ENTERS:  # never filled again
                return "private"
            reason = result.status
        return reason

    def _keep(self, f, value, by):
        """A value already on the page. Only the verifier says whether it holds up."""
        result = verify_field(self.page, f, value, timeout=self._limit(f),
                              should_stop=self.commands.should_stop)
        self._check()
        status = result.status
        if status != "verified" and self._yes(
                f"I couldn't confirm {f.label}. Check it in the browser. Is it right?"):
            status = "confirmed_by_user"
        self._record(f, status, by, value)

    def _now(self, f):
        key = _key(self._n, f)
        return next((x for x in read_page(self.page, f.page_id).fields if _key(self._n, x) == key), f)

    def _record(self, f, status, by, value):
        self.gate.cancel_submit_tokens()
        key = _key(self._n, f)
        now = None if f.sensitivity == ENTERS else self._now(f)  # a private field is never re-read
        if now and now.sensitivity == ENTERS:  # became private: the user is handed it instead
            self.private_entered = True
            self._wanted.pop(key, None)
            return
        seen = now and now.current_value
        self._redo.pop(key, None)
        self._done[key] = {"page": self._n, "label": f.label or "Unlabeled field", "status": status,
                           "by": by, "value": value, "seen": seen, "required": f.required,
                           "private": f.sensitivity != NORMAL, "source": self._match.get(key, (None,))[0],
                           "typed": f.sensitivity == ENTERS, "field": f}
        self._note(f, key, status, by, value)

    @staticmethod
    def _option(value, options):
        option = resolve_option(str(value), options)
        if option is None:
            raise InputError("That isn’t one of the options.")
        return option

    def _answer(self, f, error):
        """(the user's checked answer or None for Skip, answered_by)."""
        if f.kind == "long_text" and not error and (draft := self._draft_answer(f)):
            return draft
        text = f.label or "What should go in the field with no label?"
        if not f.label and self._model_on():
            text = self._guess_label(f, _key(self._n, f)) or text
        extra = dict(text=text, can_skip=True, sensitive=f.sensitivity != NORMAL,
                     default_focus="" if f.required else "skip")

        def typed(v):
            v = str(v or "")
            if not f.required and not v.strip():
                return ""
            v = clean_required(v)
            tokens, label = f.autocomplete.lower().split(), f.label.lower()
            if "email" in tokens or re.search(r"\be-?mail\b", label):
                return clean_email(v)
            if "tel" in tokens or re.search(r"\b(phone|mobile)\b", label):
                return clean_phone(v)
            if f.kind == "date":
                if re.fullmatch(r"\d{4}-\d\d?-\d\d?", v):
                    try:
                        date(*map(int, v.split("-")))
                    except ValueError:
                        raise InputError("That date isn’t valid.") from None
                elif not re.fullmatch(r"[\d/.]+|\d\d?-\d\d?-\d{4}", v):
                    return clean_month(v)
            return v

        def yes_no(v):
            parsed = parse_yes_no(v)
            if parsed is None:
                raise InputError("That isn’t one of the options.")
            return "yes" if parsed else "no"

        if f.kind == "file":
            question, check = Question(kind="file", voice_allowed=False, **extra), lambda v: str(
                check_resume(v, f.accept.split(",")))
        elif f.kind == "checkbox":
            question, check = Question(kind="yes_no", **{**extra, "default_focus": "no"}), yes_no
        elif f.options:
            question = Question(kind="choice", options=f.options, **extra)
            check = lambda v: self._option(v, f.options)
        else:
            question, check = Question(**extra), typed
        answer = self._ask(question, check, error)
        return (None if answer.action != "answer" or answer.value == "" else answer.value), "user"

    def _offer_save(self, f, value):
        if f.sensitivity != NORMAL or f.kind in ("file", "checkbox") or not f.label or not can_save_answer(f.label):
            return
        try:
            reject_forbidden(value)
        except InputError:
            return
        if self._yes("Save this answer for next time?"):
            kept = [a for a in self.profile.saved_answers if a.question != f.label]
            self.profile = self.profile.model_copy(
                update={"saved_answers": kept + [SavedAnswer(question=f.label, answer=value)]})

    # ----- changing an answer

    def _change(self, info):
        """True when an answer on this page was opened again."""
        self.commands.change = False
        here = {}
        for f in info.fields:
            if not f.disabled and _key(self._n, f) in self._done:
                base = name = f.label or "Unlabeled field"
                count = 1
                while name in here:
                    count += 1
                    name = f"{base} ({count})"
                here[name] = f
        if not here:
            self._say(f"There is no answer on this page to change. {EARLIER}")
            return False
        chosen = self._choose(f"Which answer do you want to change? {EARLIER}", [*here, KEEP])
        if chosen == KEEP:
            return False
        self.gate.cancel_submit_tokens()
        for f in self._boxes(here[chosen], info):
            key = _key(self._n, f)
            if key in self._done:
                self._redo[key] = self._done.pop(key)
                self._wanted.pop(key, None)
        return True

    def _what_next(self, info, lead, submitting=False):
        """After a No. Nothing has been sent."""
        while True:
            chosen = self._choose(f"{lead} What next?", [CHANGE, BROWSER, STOP])
            if chosen == STOP:
                raise _Stop
            if chosen == BROWSER:
                break
            if self._change(info):
                return
        self._user_control()
        self._handoff("Do what you need in the browser, then press Done.", info)
        if (submitting and self._read().page_type != "confirmation"
                and self._yes("Did you press Submit yourself?")):
            self._user_submitted(info)

    # ----- leaving the page

    def _forward(self, info):
        here = [r for r in self._done.items() if r[1]["page"] == self._n]
        for key, rec in here:
            if rec["required"] and rec["status"] not in _GOOD:
                if not self._yes(f"{rec['label']} is required, so the page can't continue. Try it again now?"):
                    raise _Stop
                del self._done[key]
                self._wanted.pop(key, None)
                return
        controls = [c for c in info.controls if not c.disabled]
        control = next((c for role in ("submit", "next", "uncertain", "start")
                        for c in controls if c.role == role), None)
        onward = next((c for c in controls if c.role == "next"), None)
        if control and control.role == "submit" and onward:
            named = {f"{kind} button, {c.visible_text or c.accessible_name}": c
                     for kind, c in (("Next", onward), ("Submit", control))}
            chosen = self._choose("This page has both a Next and a Submit button. Which should I use?",
                                  [*named, BROWSER, STOP])
            if chosen == STOP:
                raise _Stop
            control = named.get(chosen)
        if control is None:
            self._user_control()
            self._handoff("Do the next step in the browser, then press Done." if onward
                          else "I can't find a Next or Submit button. Do that step in the browser, "
                               "then press Done.", info)
        elif control.role == "next":
            self._next(info, control, [r for _, r in here])
        else:
            self._submit(info, control)

    def _summary(self, info, records):
        filled = [r for r in records if r["by"] == "profile" and r["status"] in _GOOD]
        groups = dict.fromkeys(_GROUP_NAMES[re.split(r"[.\[]", r["source"])[0]] for r in filled if r["source"])
        answers = [(r["label"], None if r["private"] else _spoken(r))
                   for r in records if r["by"] != "profile" and r["status"] in _GOOD]
        blanks = [r["label"] for r in records if r["status"] == "skipped"]
        unsure = [f"{r['label']} is not confirmed." for r in records if r["status"] not in (*_GOOD, "skipped")]
        return " ".join(unsure + [messages.page_result(list(groups), len(filled), answers, blanks,
                                                       info.step + 1 if info.step else None)])

    def _next(self, info, control, records):
        self._prove(info)
        self._waiting()
        summary = self.commands.detail = self._summary(info, records)
        yes = self._yes(summary)
        if self.commands.change:  # asked for while the question was open, so the yes does not count
            return
        if not yes:
            self._what_next(info, "I did not press Next.")
            return
        if self._changed(info):
            self._say("The page changed after you said yes, so I did not press Next.")
            return
        self._move(S.ADVANCING)
        token = self.gate.issue_advance(control.control_id, info.fingerprint, user_said_yes=True)

        def before_click():
            if self.commands.change:
                raise PressError("not_approved")

        try:
            self._press(lambda: press(self.page, control, gate=self.gate, token=token,
                                      fingerprint=info.fingerprint, before_click=before_click,
                                      should_stop=self.commands.should_stop))
        except PressError as e:
            self._check()
            if e.reason == "not_approved":
                self._move(S.READING)
                self._say("I did not press Next.")
                return
            if e.reason != "click_unclear":
                self._handoff("I couldn't press Next. Do that step in the browser, then press Done.", info)
                return
        self.announcer.start_working()
        result, after = verify_advance(self.page, info, info.page_id,
                                       timeout=self.config.time_limits.advance_s,
                                       should_stop=lambda: self.commands.stopped)
        self.announcer.stop_working()
        after = self._blank(after)
        if (not after.fields and not after.step_text and after.page_type not in ("sign_in", "confirmation")
                and all(c.role == "other" for c in after.controls)):
            self.log.mark_pressed(self.state.url, self.state.company, self.state.job_title)
            self.state.submit_pressed = True
            self._move(S.SUBMIT_UNCLEAR)
            self._say("I pressed Next, and the page that came back has nothing to fill in or press. Your "
                      "application may already have been sent. I can't confirm it, so I won't press anything "
                      "again.", urgent=True)
            return
        if result.status == "verified":
            if after.page_type == "sign_in":  # thrown out, not moved on
                self._n += 1
            else:
                self._advanced()
            return
        self._check()
        self._tries += 1
        errors = list(after.page_errors)
        private = []
        for f in after.fields:
            key = _key(self._n, f)
            if f.error_text:
                errors.append(f.error_text)
                self._errors[key] = f.error_text
                self._done.pop(key, None)
                self._wanted.pop(key, None)
            if f.sensitivity == ENTERS and key in self._done and self._done[key]["status"] != "skipped":
                try:
                    if user_enters_state(self.page, f)[1]:
                        private.append(f.label)
                except FieldGone:
                    pass
        self._move(S.WAITING_FOR_USER)
        if private:
            # the site may only re-check on Next, so its error stays up and the guarded
            # hand-over could not tell a corrected box from a wrong one
            self._unsafe.add(self._n)
            self._tries = 0
            self._say(f"The page didn't move on. There is a problem with {', '.join(private)}.", urgent=True)
            self._user_control()
            self._handoff("Correct it in the browser. The page may repeat the number on screen. "
                          "Then press Done.", info)
            return
        self._say(self._page_error(errors) if errors else "I couldn't confirm that the page moved on.")
        if self._tries >= 2:
            self._tries = 0
            self._handoff("The page still didn't move on. Fix it in the browser, then press Done.", info)

    def _page_error(self, errors):
        if self._n in self._unsafe:  # the text may repeat a private value
            return "The page shows an error. Check it in the browser."
        return messages.page_error(" ".join(dict.fromkeys(errors)))

    def _changed_earlier(self):
        """(key, record, value) for answers on earlier steps still in the page that no longer
        hold what was approved. Private fields are never read."""
        last = {}
        for key, r in self._done.items():
            last[tuple(r["field"].frame_path), r["field"].locator] = key, r
        out = []
        for key, r in last.values():
            if r["page"] == self._n or r["typed"]:
                continue
            got = value_now(self.page, r["field"])
            if got is not None and got not in (r["seen"], r["value"]):
                out.append((key, r, got))
        return out

    def _resolve_changed(self, info, changed):
        """Nothing is pressed. What the user leaves in the browser needs a new yes."""
        for _, r, got in changed:
            now = "" if r["private"] or r["field"].kind == "file" else f" It now says {got or 'nothing'}."
            self._say(f"{r['label']} on an earlier page changed after you approved it.{now}", urgent=True)
        self._what_next(info, "I did not press Submit.", submitting=True)
        if self.state.state == S.SUBMITTED or self.state.submit_pressed:
            return
        for key, r, _ in changed:
            got = value_now(self.page, r["field"])
            if key in self._done and got is not None and got not in (r["seen"], r["value"]):
                r.update(value=None if got == PRIVATE_NOW else got, seen=got,
                         status="confirmed_by_user", by="user")
                self._note(r["field"], key, r["status"], r["by"], r["value"])

    def _still_filled(self, before, after):
        """True when what was about to be sent is still in the form. A reset form proves nothing."""
        held = {_key(self._n, f): f for f in after.fields}
        checked = False
        for f in before.fields:
            key = _key(self._n, f)
            if f.sensitivity == ENTERS:
                if self._done.get(key, {}).get("status") in (None, "skipped"):
                    continue
                try:
                    if not user_enters_state(self.page, f)[0]:
                        return False
                except FieldGone:
                    return False
            elif f.is_empty:
                continue
            elif key not in held or held[key].current_value != f.current_value:
                return False
            checked = True
        return checked

    def _advanced(self):
        self.state.verified_pages = self.state.verified_pages + [self._n]
        self._n += 1
        self._tries = 0

    def _answers(self, info):
        """What the submit approval is bound to. Fields the user enters are left out."""
        answers = {k: r["value"] for k, r in self._done.items()}
        answers |= {_key(self._n, f): f.current_value for f in info.fields if f.sensitivity != ENTERS}
        return answers

    def _review(self):
        for r in self._done.values():
            value = _spoken(r) if r["value"] else "blank"
            if r["value"] is None and r["status"] == "confirmed_by_user":
                value = "entered by you"
            self._say(f"{r['label']}: {value}.")

    def _approve_submit(self, info, control):
        company = self.state.company
        for r in self._done.values():  # flagged items are read without being asked
            if r["status"] == "confirmed_by_user":
                self._say(f"Please note: {r['label']} was confirmed by you. I could not check it.")
            elif r["status"] != "verified" and r["status"] != "skipped":
                self._say(f"Please note: {r['label']} is not confirmed.")
        if control.role != "submit":
            name = control.visible_text or control.accessible_name
            if not name and self._model_on():
                name = self._guess_label(control, f"{self._n} {control.locator}")
            what = f"a button named {name}" if name else "a button with no label"
            return self._yes(f"There is {what}. It may send your application to {company}. Press it?")
        text = messages.before_submit(sum(r["by"] == "user" for r in self._done.values()), company)
        confirm = getattr(self.prompt, "confirm_submit", None)
        if confirm:
            self._say(text)
            yes = confirm(company, review=self._review)
            self._check()
            return yes
        if self._done and self._yes("Do you want to hear every answer first?"):
            self._review()
        return self._yes(text, default_focus="review")

    def _compare_review(self):
        answers = [r for r in self._done.values() if r["value"] is not None and r["status"] in _GOOD
                   and not r["typed"] and r["field"].kind != "checkbox"]
        for r, shown in review_differences(self.page, answers):
            if r["private"] or self.private_entered:
                self._say(f"The review page shows a different answer for {r['label']}. Check it in the browser.")
            else:
                self._say(f"The review page shows {shown or 'nothing'} for {r['label']}. "
                          "That is not the answer I have.")

    def _submit(self, info, control):
        self._prove(info)
        self._to_reading()  # an earlier question on this page leaves the state waiting
        self._move(S.REVIEWING)
        answers = self._answers(info)  # what the user is about to approve
        onward = re.search(r"\b(next|continue|proceed|review)\b", control.visible_text, re.I)
        # may only open a step (R30); what is not confirmed is read by _approve_submit
        if control.role != "submit" or onward or info.step and info.total and info.step < info.total:
            self._say(self._summary(info, [r for r in self._done.values()
                                           if r["page"] == self._n and r["status"] in (*_GOOD, "skipped")]))
        if info.page_type == "review":
            self._compare_review()
        yes = self._approve_submit(info, control)
        if self.commands.change or not yes:
            self._move(S.READING)
            if not self.commands.change:
                self._what_next(info, "I did not press Submit.", submitting=True)
            return
        now = self._read()
        known = len(self.state.confirmed_domains)
        if not self._it.check_domain():  # the target may have moved while the question was open
            self._say("I am not sending it there, so I am stopping.")
            raise _Stop
        self._check()
        if len(self.state.confirmed_domains) != known:
            self._move(S.READING)
            self._say("Where this form sends data changed after your yes, so I did not press Submit.")
            return
        if changed := self._changed_earlier():
            self._move(S.READING)
            self._resolve_changed(info, changed)
            return
        seen = received_lines(self.page)
        token = self.gate.issue_submit(control.control_id, info.fingerprint, answers, user_said_yes=True)
        self._move(S.SUBMITTING)
        earlier = None

        def before_click():
            if self.commands.should_stop() or self.commands.pauses != self._pauses:
                raise PressError("stopped")
            if (self.commands.change or self._changed_earlier()
                    or self._it.form_targets(self.page) - set(self.state.confirmed_domains)):
                raise PressError("not_approved")
            nonlocal earlier
            earlier = self.log.mark_pressed(self.state.url, self.state.company, self.state.job_title)
            self.state.submit_pressed = True
            self.commands.grace = self.config.time_limits.submit_confirm_s

        try:
            with self._it.expect_dialog("confirm"):  # the user has just approved this press
                self._press(lambda: press(
                    self.page, control, gate=self.gate, token=token, fingerprint=now.fingerprint,
                    answers=self._answers(now), before_click=before_click, should_stop=self.commands.should_stop))
        except PolicyError:
            self.gate.cancel_submit_tokens()
            self._say("The page changed after you said yes, so I did not press Submit.")
            return
        except PressError as e:
            if e.reason == "not_approved":
                self._move(S.READING)
                self._check()
                self._say("I did not press Submit.")
                return
            if e.reason != "click_unclear":
                self._move(S.READING)
                self._check()
                self._handoff("I couldn't press the button. Check the page, then press Done.", now)
                return
        self.announcer.start_working()
        # never cut short: the click has happened, and reading the answer changes nothing
        result, after, text, number = verify_submission(
            self.page, now, now.page_id, timeout=self.config.time_limits.submit_confirm_s)
        self.announcer.stop_working()
        after = self._blank(after)
        self.commands.grace = 0.0
        if result.status == "verified":
            self._succeeded(after, text, number)
            return
        received = received_lines(self.page) - seen
        # a subscribe or search box on the page that came back is no step of the application
        side_box = len(after.fields) <= 2 and any(
            re.search(r"search|keyword|newsletter|subscri|job alert", t, re.I)
            for t in [f.label for f in after.fields] + [c.visible_text for c in after.controls])
        if any(f.sensitivity == ENTERS for f in now.fields):
            self._unsafe.add(self._n)
        # a page-wide alert can mean "sent but unconfirmed", so only field errors reopen the form
        errors = {f.error_text for f in after.fields if f.error_text} - {f.error_text for f in now.fields}
        if (errors and not received and not any(_MAYBE_SENT.search(e) for e in errors)
                and self._still_filled(now, after)):
            self.log.undo_press(self.state.url, earlier)
            self.state.submit_pressed = False
            for f in after.fields:
                if f.error_text in errors:
                    key = _key(self._n, f)
                    self._errors[key] = f.error_text
                    self._done.pop(key, None)
                    self._wanted.pop(key, None)
            self._say(self._page_error(errors))
        elif "new_step" in result.evidence and (control.role == "start" or not (received or side_box)):
            self.log.undo_press(self.state.url, earlier)
            self.state.submit_pressed = False
            self._advanced()
        else:
            self._move(S.SUBMIT_UNCLEAR)
            self._say(messages.unclear())
