"""The page loop: read, match, ask, fill, verify, then a yes before every Next and before Submit.

Everything runs on the thread that owns `page`; only `Commands` is touched from other threads.
"""

import os
import re
import threading
import uuid
from datetime import date
from decimal import Decimal
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError

from app import announcer as messages
from app.filler import FillError, PressError, fill, press
from app.matcher import match_page, resolve_option
from app.policy import PolicyError, PolicyGate, raise_sensitivity
from app.prompts import Question, ask_valid, ask_yes_no, parse_yes_no
from app.reader import install, read_page, wait_settled
from app.schemas import RunState, Sensitivity, State
from app.storage import StorageError
from app.user_profile import (InputError, SavedAnswer, can_save_answer, check_resume, clean_email,
                              clean_job_url, clean_month, clean_phone, clean_required, get_value,
                              reject_forbidden)
from app.verifier import verify_advance, verify_field, verify_submission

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
    S.ADVANCING: {S.READING, S.WAITING_FOR_USER},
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


class Commands:
    """Flags the window sets from its own thread."""

    def __init__(self):
        self._lock = threading.Lock()
        self.paused = self.stopped = self.locked = False
        self.pauses = 0  # lets the runner notice a Pause and Resume that both happened between checks

    def toggle_pause(self):
        with self._lock:
            if self.locked:
                return
            self.paused = not self.paused
            self.pauses += self.paused

    def stop(self):
        self.stopped = True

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


def _key(page_no, f):
    return f"{page_no} {f.frame_path} {f.locator} {f.label}"


class Runner:
    def __init__(self, page, *, url, profile, config, prompt, announcer, log, adapter=None,
                 commands, test_mode=False):
        self.page, self.profile, self.config = page, profile, config
        self.prompt, self.announcer, self.log, self.adapter = prompt, announcer, log, adapter
        self.commands, self.test_mode = commands, test_mode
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

    def _say(self, text):
        self.announcer.say(text)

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

    def _handoff(self, text):
        self._ask(Question(text=text, kind="handoff"))
        self._check()

    # ----- call points for the tasks that follow

    def _sensitive_entry(self, field):
        self._say(f"{field.label or 'A field'} must be typed by you, and I can't hand that over yet. "
                  "I am stopping without entering it.")
        raise _Stop

    def _interruptions(self, info):
        """Cookie banner, new domain, new tab and dialogs. Until then: never work on another domain."""
        if urlsplit(self.page.url).hostname not in self.state.confirmed_domains:
            self._say(f"The page moved to {urlsplit(self.page.url).hostname}, which you have not confirmed. "
                      "I am stopping.")
            raise _Stop

    def _draft_answer(self, field):
        """Long-answer drafting."""

    def _repeated_sections(self, info):
        """Add another job or school."""

    def _prove(self, info):
        """Masked screenshot and receipt entry."""

    # ----- start

    def run(self) -> RunState:
        try:
            self._start()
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
            self._end("The browser closed or stopped responding.")
        except Exception as e:  # only the type is said: the text could hold a value
            self._end(f"Something went wrong inside the app ({type(e).__name__}). I am stopping.")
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
                    self.page.goto(url, wait_until="commit", timeout=30000)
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
        if self.state.state in (S.WAITING_FOR_USER, S.ADVANCING, S.USER_CONTROL, S.SUBMITTING):
            self._move(S.READING)
        if self._n > self.config.time_limits.max_pages:
            self._say(f"This run reached {self.config.time_limits.max_pages} pages, so I am stopping.")
            raise _Stop
        info = self._read()
        self._interruptions(info)
        if self.state.state == S.READING:
            if info.page_type == "confirmation":
                self.log.mark_pressed(self.state.url, self.state.company, self.state.job_title)
                self.log.mark_submitted(self.state.url)
                self._move(S.SUBMITTED)
                self._say("The page shows that the application was received.")
                return
            if info.page_type == "sign_in":
                self._move(S.USER_CONTROL)
                self._handoff("This page needs you to sign in or pass a check. "
                              "Do it in the browser, then press Done.")
                self._n += 1
                return
            if info.fields:
                self._move(S.FILLING)
        self._plan(info)
        self._drop_changed(info)
        pending = [f for f in info.fields if not f.disabled and _key(self._n, f) not in self._done]
        if pending:
            resume_first = lambda f: self._match[_key(self._n, f)][0] != "files.resume"
            self._field(min(pending, key=resume_first), info)
            return
        if self.state.state == S.FILLING:
            self._move(S.VERIFYING)
        self._repeated_sections(info)
        self._forward(info)

    def _read(self):
        if not self._settled:
            wait_settled(self.page, 10, self.commands.should_stop)
        self._settled = False
        self._check()
        info = read_page(self.page, f"p{self._n}")
        self.state.page_index = self._n
        for i, f in enumerate(info.fields):
            raised = self._match.get(_key(self._n, f), (None, None))[1]
            if raised:
                update = {"sensitivity": raise_sensitivity(f.sensitivity, raised)}
                if update["sensitivity"] == ENTERS:
                    update |= {"current_value": None, "error_text": None}
                info.fields[i] = f.model_copy(update=update)
        return info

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
            self._say(messages.page_plan(info.step or self._n, info.total, info.heading, usable,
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
        if f.sensitivity == ENTERS:
            self._sensitive_entry(f)
        key = _key(self._n, f)
        profile_key = self._match[key][0]
        value, by = self._wanted.get(key) or (
            (get_value(self.profile, profile_key), "profile") if profile_key else (None, None))
        error = self._errors.pop(key, "")
        if f.sensitivity != NORMAL and value is not None and key not in self._wanted:
            if self._yes(f"{f.label}: your profile says {value}. Should I use it?", sensitive=True):
                self._wanted[key] = (value, by)
            else:
                value = by = None
        if not f.is_empty and not error:
            if value is None:
                if f.sensitivity == NORMAL:
                    return self._keep(f, f.current_value, "site_prefill")
                keep = self._yes(f"{f.label}: the page already has {f.current_value}. Is that right?",
                                 sensitive=True)
                if keep:
                    return self._keep(f, f.current_value, "site_prefill")
            else:
                seen = verify_field(self.page, f, value, timeout=self.config.time_limits.field_fill_s,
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
                value, by = self._answer(f, error), "user"
                if value is None:
                    self._check()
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
                if asked and profile_key is None:
                    self._offer_save(f, value)
                return
            error = {"not_offered": "That isn’t one of the options.",
                     "too_long": "That answer is too long for this field.",
                     "file_missing": "I can’t find that file."}.get(result)
            if again or not error:
                break
            asked = True
        right = self._yes(f"I couldn't confirm {f.label}. Check it in the browser. Is it right?")
        self._record(f, "confirmed_by_user" if right else "failed", by, value)

    def _enter(self, f, value, by, info):
        """Fill and verify, once more if needed. Returns "verified" or why not."""
        reason = "failed"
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
                if reason != "gone":
                    break
                continue
            self._move(S.VERIFYING)
            result = verify_field(self.page, f, value, timeout=self.config.time_limits.field_fill_s,
                                  attempts=attempt, answered_by=by, should_stop=self.commands.should_stop)
            self._check()
            if result.status == "verified":
                return result.status
            reason = result.status
        return reason

    def _keep(self, f, value, by):
        """A value already on the page. Only the verifier says whether it holds up."""
        result = verify_field(self.page, f, value, timeout=self.config.time_limits.field_fill_s,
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
        now = self._now(f)
        self._done[key] = {"page": self._n, "label": f.label or "Unlabeled field", "status": status,
                           "by": by, "value": value, "seen": now.current_value, "required": f.required,
                           "private": f.sensitivity != NORMAL, "source": self._match[key][0]}

    @staticmethod
    def _option(value, options):
        option = resolve_option(str(value), options)
        if option is None:
            raise InputError("That isn’t one of the options.")
        return option

    def _answer(self, f, error):
        """The user's checked answer, or None for Skip."""
        if f.kind == "long_text":
            self._draft_answer(f)
        text = f.label or "What should go in the field with no label?"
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
            question, check = Question(kind="file", voice_allowed=False, **extra), lambda v: str(check_resume(v))
        elif f.kind == "checkbox":
            question, check = Question(kind="yes_no", **{**extra, "default_focus": "no"}), yes_no
        elif f.options:
            question = Question(kind="choice", options=f.options, **extra)
            check = lambda v: self._option(v, f.options)
        else:
            question, check = Question(**extra), typed
        answer = self._ask(question, check, error)
        return None if answer.action != "answer" or answer.value == "" else answer.value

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
        if control is None:
            self._handoff("I can't find a Next or Submit button. Do that step in the browser, then press Done.")
            self._n += 1
        elif control.role == "next":
            self._next(info, control, [r for _, r in here])
        else:
            self._submit(info, control)

    def _summary(self, info, records):
        filled = [r for r in records if r["by"] == "profile" and r["status"] in _GOOD]
        groups = dict.fromkeys(_GROUP_NAMES[re.split(r"[.\[]", r["source"])[0]] for r in filled if r["source"])
        answers = [(r["label"], None if r["private"] else os.path.basename(str(r["value"])))
                   for r in records if r["by"] != "profile" and r["status"] in _GOOD]
        blanks = [r["label"] for r in records if r["status"] == "skipped"]
        unsure = [f"{r['label']} is not confirmed." for r in records if r["status"] not in (*_GOOD, "skipped")]
        return " ".join(unsure + [messages.page_result(list(groups), len(filled), answers, blanks,
                                                       info.step + 1 if info.step else None)])

    def _next(self, info, control, records):
        self._prove(info)
        self._waiting()
        if not self._yes(self._summary(info, records)):
            raise _Stop
        if self._changed(info):
            self._say("The page changed after you said yes, so I did not press Next.")
            return
        self._move(S.ADVANCING)
        token = self.gate.issue_advance(control.control_id, info.fingerprint, user_said_yes=True)
        try:
            press(self.page, control, gate=self.gate, token=token, fingerprint=info.fingerprint,
                  should_stop=self.commands.should_stop)
        except PressError as e:
            self._check()
            if e.reason != "click_unclear":
                self._handoff("I couldn't press Next. Do that step in the browser, then press Done.")
                return
        self.announcer.start_working()
        result, after = verify_advance(self.page, info, info.page_id,
                                       timeout=self.config.time_limits.advance_s,
                                       should_stop=lambda: self.commands.stopped)
        self.announcer.stop_working()
        if result.status == "verified":
            self._advanced()
            return
        self._check()
        self._tries += 1
        errors = list(after.page_errors)
        for f in after.fields:
            key = _key(self._n, f)
            if f.error_text:
                errors.append(f.error_text)
                self._errors[key] = f.error_text
                self._done.pop(key, None)
                self._wanted.pop(key, None)
        self._move(S.WAITING_FOR_USER)
        self._say(messages.page_error(" ".join(dict.fromkeys(errors))) if errors
                  else "I couldn't confirm that the page moved on.")
        if self._tries >= 2:
            self._tries = 0
            self._handoff("The page still didn't move on. Fix it in the browser, then press Done.")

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
            value = os.path.basename(str(r["value"])) if r["value"] else "blank"
            self._say(f"{r['label']}: {value}.")

    def _approve_submit(self, info, control):
        company = self.state.company
        if control.role != "submit":
            name = control.visible_text or control.accessible_name
            what = f"a button named {name}" if name else "a button with no label"
            return self._yes(f"There is {what}. It may send your application to {company}. Press it?")
        for r in self._done.values():  # flagged items are read without being asked
            if r["status"] == "confirmed_by_user":
                self._say(f"Please note: {r['label']} was confirmed by you. I could not check it.")
            elif r["status"] != "verified" and r["status"] != "skipped":
                self._say(f"Please note: {r['label']} is not confirmed.")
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

    def _submit(self, info, control):
        self._prove(info)
        self._move(S.REVIEWING)
        answers = self._answers(info)  # what the user is about to approve
        if not self._approve_submit(info, control):
            raise _Stop
        now = self._read()
        token = self.gate.issue_submit(control.control_id, info.fingerprint, answers, user_said_yes=True)
        self._move(S.SUBMITTING)
        earlier = None

        def before_click():
            if self.commands.should_stop() or self.commands.pauses != self._pauses:
                raise PressError("stopped")
            nonlocal earlier
            earlier = self.log.mark_pressed(self.state.url, self.state.company, self.state.job_title)
            self.state.submit_pressed = True

        try:
            press(self.page, control, gate=self.gate, token=token, fingerprint=now.fingerprint,
                  answers=self._answers(now), before_click=before_click, should_stop=self.commands.should_stop)
        except PolicyError:
            self.gate.cancel_submit_tokens()
            self._say("The page changed after you said yes, so I did not press Submit.")
            return
        except PressError as e:
            if e.reason != "click_unclear":
                self._move(S.READING)
                self._check()
                self._handoff("I couldn't press the button. Check the page, then press Done.")
                return
        self.announcer.start_working()
        # never cut short: the click has happened, and reading the answer changes nothing
        result, after, _, number = verify_submission(
            self.page, now, now.page_id, timeout=self.config.time_limits.submit_confirm_s)
        self.announcer.stop_working()
        if result.status == "verified":
            self.log.mark_submitted(self.state.url)
            self._move(S.SUBMITTED)
            self._prove(after)
            self._say(messages.success(number, receipt_saved=False))
            return
        # a page-wide alert can mean "sent but unconfirmed", so only field errors reopen the form
        errors = {f.error_text for f in after.fields if f.error_text} - {f.error_text for f in now.fields}
        if errors and not any(_MAYBE_SENT.search(e) for e in errors):
            self.log.undo_press(self.state.url, earlier)
            self.state.submit_pressed = False
            for f in after.fields:
                if f.error_text in errors:
                    key = _key(self._n, f)
                    self._errors[key] = f.error_text
                    self._done.pop(key, None)
                    self._wanted.pop(key, None)
            self._say(messages.page_error(" ".join(errors)))
        elif "new_step" in result.evidence:
            self.log.undo_press(self.state.url, earlier)
            self.state.submit_pressed = False
            self._advanced()
        else:
            self._move(S.SUBMIT_UNCLEAR)
            self._say(messages.unclear())
