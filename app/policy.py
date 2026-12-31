"""Fixed sensitivity rules, Next/Submit detection and single-use approval tokens."""

import hashlib
import hmac
import json
import re
import secrets
import threading
import unicodedata
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Literal

from app.schemas import Action, ApprovalToken, Field, Sensitivity

ENTERS, DECIDES, APPROVES, NORMAL = (
    Sensitivity.USER_ENTERS, Sensitivity.USER_DECIDES,
    Sensitivity.USER_APPROVES, Sensitivity.NORMAL,
)
_RANK = {NORMAL: 0, APPROVES: 1, DECIDES: 2, ENTERS: 3}

# (class, reason, regex) run against the lowercased, separator-normalised text.
_RULES = [
    (ENTERS, "ssn", r"\bssn\d*\b|\bs s n\b|\bss ?#|\bss ?(no|num|number)\b|social ?security|\bsocial\b(?! (media|network|profile|link|url|handle))|\bsin number\b"),
    (ENTERS, "password", r"\bpass ?words?\b|\bpasscode\b|current password|new password"),
    (ENTERS, "one_time_code", r"one ?time|\botp\b|verification code|security code|auth(entication)? code|\b2fa\b|\bpin\b"),
    (ENTERS, "bank", r"bank account|bank details|routing number|\baba\b|account number|\biban\b|\bswift\b|sort code|direct deposit|credit card|card number|\bcvv\b"),
    (ENTERS, "government_id", r"passport|driver'?s? licen[sc]e|drivers? licen[sc]e|driving licen[sc]e|government id|national id|tax id|\bitin\b|\bein\b|identity card|id number"),
    (ENTERS, "government_id", r"tax ?payer|\btins?\b|tax (identification|identifier|identity|file|registration|reference)|tax (number|no\b)|national (insurance|identification|identity|registration)|\bni (number|no\b)|\bnino\b|social insurance|\bsin\b|(identification|identity) (number|no\b|card)|aadhaar|\bpps (number|no\b)|codice fiscale"),
    (ENTERS, "ssn_pattern", r"\\d\{3\}-\\d\{2\}-\\d\{4\}|\[0-9\]\{3\}-\[0-9\]\{2\}-\[0-9\]\{4\}"),
    (DECIDES, "demographic", r"\brace\b|\bracial\b|ethnic|hispanic|latin[oax]\b|national origin|religio|marital status|\bgender\b|\bsex\b|pronoun|sexual orientation|transgender|disabilit|\bveterans?\b|military status"),
    (DECIDES, "criminal", r"criminal|convict|felony|misdemeanor|arrest"),
    (DECIDES, "birth_date", r"date of birth|\bdob\b|birth ?date|\bbday\b|birthday|\bage\b|year of birth"),
    (DECIDES, "salary", r"salary|compensation|desired pay|pay expectation|expected pay|hourly rate|wage"),
    (APPROVES, "legal", r"certif(y|ication)|attest|i agree|\bagree\b|\bterms\b|conditions|consent|authori[sz]e us|acknowledg|background check|signature|\bsign here\b|privacy (policy|notice)|declaration|under penalty"),
]
_RULES = [(c, r, re.compile(p)) for c, r, p in _RULES]

# Nearby text cannot reclassify these: page notes often mention sensitive topics in passing.
_PLAIN_LABEL = re.compile(
    r"((first|last|middle|preferred|full) name|e ?mail( address)?|(mobile |cell )?phone( number)?"
    r"|(street )?address( line [12])?|city|state|country|zip( code)?|postal code"
    r"|linked ?in( (url|profile))?|git ?hub( (url|profile))?|portfolio|website)[ *:]*(\(?(required|optional)\)?)?"
)


def _clean(s: str, filler: str = "") -> str:
    """Fold look-alike forms and drop (or replace) zero-width and format characters."""
    return "".join(filler if unicodedata.category(c) == "Cf" or c == "\u034f" or "\ufe00" <= c <= "\ufe0f" else c
                   for c in unicodedata.normalize("NFKC", s))


# A help sentence that only says the site does not ask. Anything less clear counts as asking.
_DISCLAIMER = re.compile(
    r"\s*(please note[:,]? |note[:,]? )?we (will )?(never|do not|don['’]t|won['’]t|will not) (ever )?"
    r"(ask|request|collect|require|need)\b(?!.*\b(but|except|unless|until|however|enter|type|below|here)\b)", re.I)


def _asks(text: str) -> str:
    return " ".join(x for x in re.split(r"(?<=[.!?;])\s+", text) if not _DISCLAIMER.match(x))


def _norm(s: str) -> str:
    s = _clean(s)
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", s)  # camelCase field names
    s = re.sub(r"[_\-.]+", " ", s.replace("’", "'").lower())
    return re.sub(r"\s+", " ", s).strip()


def classify(label, *, name="", autocomplete="", input_type="", pattern="", nearby="", options=(),
             also=(), help_texts=()):
    """Return (class, reason). Strictest matching rule wins; unclear fields get a stricter class."""
    if input_type.lower() == "password":
        return ENTERS, "rule:password_input"
    own = [_norm(t) for t in (label, name, autocomplete)]
    plain = _PLAIN_LABEL.fullmatch(own[0])
    if plain:  # text around a clearly named field must not change what the app does (A6)
        help_texts = ()
    else:
        own.append(_norm(nearby))
    # the raw pattern keeps its punctuation, which _norm would destroy
    texts = own + [_norm(o) for o in (*options, *also)] + [_norm(_asks(h)) for h in help_texts] + [pattern.lower()]
    best = (NORMAL, "rule:none")
    for text in texts:
        for cls, reason, rx in _RULES:
            if _RANK[cls] > _RANK[best[0]] and rx.search(text):
                best = (cls, f"rule:{reason}")
    # a code name such as "field1" tells the user nothing, so it does not count as a label
    if best[0] is NORMAL and not (own[0] or own[2] or _norm(nearby)):
        return DECIDES, "unclear:no_label"
    return best


def raise_sensitivity(current: Sensitivity, suggested: Sensitivity) -> Sensitivity:
    return suggested if _RANK[suggested] > _RANK[current] else current


_SUBMIT = (r"submit|apply|send (?:in )?(?:(?:my|your|the|this) )?(?:job )?application"
           r"|finish|complete application|certify")
_NEXT = r"next|continue|save and continue|proceed|review"


def _has(words: str, *texts: str) -> bool:
    # a zero-width character may sit inside a word or stand in for the space between two
    return any(re.search(rf"\b(?:{words})\b", _clean(t, f), re.I) for t in texts for f in ("", " "))


def classify_control(
    visible_text, accessible_name, *, page_type, is_last_step=False, has_fields=True
) -> Literal["next", "submit", "start", "uncertain"]:
    t = (visible_text, accessible_name)
    if _has(_SUBMIT, *t):
        if not has_fields and not _has(_SUBMIT.replace("apply|", ""), *t):
            return "start"
        return "submit"
    if _has(_NEXT, *t):
        # shortcut: a review page counts as final too, the stricter choice
        return "submit" if is_last_step or page_type in ("single", "review") else "next"
    return "uncertain"


def page_fingerprint(step_text, heading, labels) -> str:
    return hashlib.sha256(json.dumps([step_text, heading, list(labels)]).encode()).hexdigest()


class PolicyError(Exception):
    """Message is always a fixed string, never a value."""


_TTL = {"fill": 60, "advance": 60, "submit": 120}


class PolicyGate:
    def __init__(self, run_id: str, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.run_id = run_id
        self._clock = clock
        self._key = secrets.token_bytes(32)
        self._tokens: dict[str, ApprovalToken] = {}  # private copies; callers get separate objects
        self._lock = threading.Lock()

    def _hash(self, answers: dict) -> str:
        # the type is part of the answer: None, "None", True and "True" all differ
        data = json.dumps(sorted((str(k), type(v).__name__, str(v)) for k, v in answers.items()))
        return hmac.new(self._key, data.encode(), hashlib.sha256).hexdigest()

    def _issue(self, action: Action, target, fingerprint, answers_hash=None) -> ApprovalToken:
        tok = ApprovalToken(
            token_id=secrets.token_urlsafe(16), run_id=self.run_id, action=action,
            target=target, page_fingerprint=fingerprint, answers_hash=answers_hash,
            expires_at=self._clock() + timedelta(seconds=_TTL[action]),
        )
        with self._lock:
            self._tokens[tok.token_id] = tok.model_copy()
        return tok

    def issue_fill(self, field: Field, fingerprint, *, user_approved=False) -> ApprovalToken:
        if field.sensitivity == ENTERS:
            raise PolicyError("the user must enter this field")
        if field.sensitivity != NORMAL and user_approved is not True:
            raise PolicyError("this field needs the user's approval")
        return self._issue("fill", field.field_id, fingerprint)

    def issue_advance(self, control_id, fingerprint, *, user_said_yes) -> ApprovalToken:
        if user_said_yes is not True:
            raise PolicyError("advance needs an explicit yes")
        return self._issue("advance", control_id, fingerprint)

    def issue_submit(self, control_id, fingerprint, answers, *, user_said_yes) -> ApprovalToken:
        if user_said_yes is not True:
            raise PolicyError("submit needs an explicit yes")
        return self._issue("submit", control_id, fingerprint, self._hash(answers))

    def consume(self, token, action, target, fingerprint, answers=None) -> None:
        with self._lock:  # check-and-mark is atomic, so one of two racing threads wins
            stored = self._tokens.get(token.token_id)
            if stored is None or stored.model_dump(exclude={"used"}) != token.model_dump(exclude={"used"}):
                raise PolicyError("approval was not issued here")
            if stored.run_id != self.run_id:
                raise PolicyError("approval is for another run")
            if stored.action != action:
                raise PolicyError("approval is for another action")
            if stored.target != target:
                raise PolicyError("approval is for another target")
            if stored.page_fingerprint != fingerprint:
                raise PolicyError("the page has changed")
            if stored.used:
                raise PolicyError("approval was already used")
            if self._clock() >= stored.expires_at:
                raise PolicyError("approval expired")
            if action == "submit" and (
                answers is None or not hmac.compare_digest(stored.answers_hash, self._hash(answers))
            ):
                raise PolicyError("the answers have changed")
            stored.used = True
            token.used = True

    def cancel_submit_tokens(self) -> None:
        with self._lock:
            self._tokens = {i: t for i, t in self._tokens.items() if t.action != "submit"}
