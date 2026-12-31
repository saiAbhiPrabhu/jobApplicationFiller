"""Starting interview (spec 325-337) and later edits. Saving is the caller's job."""

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from app.prompts import Question, UserPrompt, ask_valid, parse_yes_no
from app.user_profile import (
    MONTHS, Education, Eligibility, InputError, Profile, Work, check_date_range, check_resume,
    clean_choice, clean_email, clean_month, clean_phone, clean_required, reject_forbidden,
)

Say = Callable[[str], None]


def _yn(v) -> bool:
    r = parse_yes_no(v)
    if r is None:
        raise InputError("That isn’t one of the options.")
    return r


def _text(key, d, v):
    reject_forbidden(str(v), postal_code=key == "postal")
    return clean_required(v)


def _opt(key, d, v):
    reject_forbidden(str(v), postal_code=False)
    return (v or "").strip()


def _none(key, d, v):
    t = _opt(key, d, v)
    return "" if t.lower() == "none" else t


def _email(key, d, v):
    return clean_email(_text(key, d, v))


def _phone(key, d, v):
    return clean_phone(_text(key, d, v))


def _month(key, d, v):
    return clean_month(_text(key, d, v))


def _wend(key, d, v):
    return check_date_range(d["wstart"], _text(key, d, v))[1]


def _send(key, d, v):
    return check_date_range(d["sstart"], _text(key, d, v))[1]


def _file(key, d, v):
    return str(check_resume(clean_required(v)))


def _flag(key, d, v):
    return _yn(v)


@dataclass
class Step:
    key: str
    text: Callable[[dict], str]
    check: Callable
    kind: str = "text"
    optional: bool = False
    applies: Callable[[dict], bool] = lambda d: True


def _job(d):
    return bool(d["employer"])


def _school(d):
    return bool(d["school"])


STEPS = [
    Step("first", lambda d: "What is your first name?", _text),
    Step("last", lambda d: "What is your last name?", _text),
    Step("preferred", lambda d: "What name should I use for you, if it is different? You can skip this.", _opt, optional=True),
    Step("email", lambda d: "What is your email address?", _email),
    Step("phone", lambda d: "What is your phone number, with area code?", _phone),
    Step("city", lambda d: "What city do you live in?", _text),
    Step("state", lambda d: "What state do you live in?", _text),
    Step("postal", lambda d: "What is your postal code?", _text),
    Step("country", lambda d: "What country do you live in?", _text),
    Step("resume", lambda d: "Choose your resume file.", _file, kind="file"),
    Step("employer", lambda d: "Who was your most recent employer? Say or type none if you have no job or experience to add.", _none, optional=True),
    Step("title", lambda d: "What was your job title?", _text, applies=_job),
    Step("wstart", lambda d: "When did you start? For example, June 2024.", _month, applies=_job),
    Step("wcurrent", lambda d: "Is this your current job?", _flag, kind="yes_no", applies=_job),
    Step("wend", lambda d: "When did you finish? For example, May 2025.", _wend, applies=lambda d: _job(d) and d["wcurrent"] is False),
    Step("school", lambda d: "What was your most recent school? Say or type none if you have none to add.", _none, optional=True),
    Step("degree", lambda d: "What degree did you earn or are you earning?", _text, applies=_school),
    Step("major", lambda d: "What was your major?", _text, applies=_school),
    Step("sstart", lambda d: "When did you start school? For example, September 2020.", _month, applies=_school),
    Step("send", lambda d: "When did you finish, or when will you? For example, May 2024.", _send, applies=_school),
    Step("auth_country", lambda d: "In which country are you applying for work?", _text),
    Step("authorized", lambda d: f"Are you authorized to work in {d['auth_country']}?", _flag, kind="yes_no"),
    Step("sponsor", lambda d: f"Will you now or in the future need sponsorship to work in {d['auth_country']}?", _flag, kind="yes_no"),
    Step("linkedin", lambda d: "What is your LinkedIn link? You can skip this.", _opt, optional=True),
    Step("github", lambda d: "What is your GitHub link? You can skip this.", _opt, optional=True),
    Step("portfolio", lambda d: "What is your portfolio link? You can skip this.", _opt, optional=True),
]

GROUPS = {
    "Name": ["first", "last", "preferred"],
    "Email": ["email"],
    "Phone": ["phone"],
    "Address": ["city", "state", "postal", "country"],
    "Resume": ["resume"],
    "Job": ["employer", "title", "wstart", "wcurrent", "wend"],
    "School": ["school", "degree", "major", "sstart", "send"],
    # one group: both answers belong to the country, so a new country asks both again
    "Work authorization and sponsorship": ["auth_country", "authorized", "sponsor"],
    "Links": ["linkedin", "github", "portfolio"],
}


def _load(p: Profile) -> dict:
    c, a = p.contact, p.contact.address
    w = p.work[0] if p.work else Work()
    e = p.education[0] if p.education else Education()
    g = p.eligibility[0] if p.eligibility else Eligibility()
    return dict(
        first=c.first_name, last=c.last_name, preferred=c.preferred_name, email=c.email, phone=c.phone,
        city=a.city, state=a.state, postal=a.postal_code, country=a.country, resume=p.files.resume,
        employer=w.employer, title=w.title, wstart=w.start, wcurrent=w.current, wend=w.end or "",
        school=e.school, degree=e.degree, major=e.major, sstart=e.start, send=e.end,
        auth_country=g.country, authorized=g.authorized_to_work, sponsor=g.needs_sponsorship,
        linkedin=p.links.linkedin, github=p.links.github, portfolio=p.links.portfolio,
    )


def _build(d: dict, base: Profile) -> Profile:
    c = base.contact
    contact = c.model_copy(update=dict(
        first_name=d["first"], last_name=d["last"], preferred_name=d["preferred"], email=d["email"], phone=d["phone"],
        address=c.address.model_copy(update=dict(city=d["city"], state=d["state"], postal_code=d["postal"], country=d["country"])),
    ))

    def first(old, cls, fields, keep=True):
        return ([(old[0] if old else cls()).model_copy(update=fields)] if keep else []) + old[1:]

    work = first(base.work, Work, dict(
        employer=d["employer"], title=d["title"], start=d["wstart"], current=bool(d["wcurrent"]),
        end=None if d["wcurrent"] else d["wend"] or None), bool(d["employer"]))
    edu = first(base.education, Education, dict(
        school=d["school"], degree=d["degree"], major=d["major"], start=d["sstart"], end=d["send"]), bool(d["school"]))
    elig = first(base.eligibility, Eligibility, dict(
        country=d["auth_country"], authorized_to_work=d["authorized"], needs_sponsorship=d["sponsor"]))
    return base.model_copy(update=dict(
        contact=contact, work=work, education=edu, eligibility=elig,
        links=base.links.model_copy(update=dict(linkedin=d["linkedin"], github=d["github"], portfolio=d["portfolio"])),
        files=base.files.model_copy(update=dict(resume=d["resume"])),
    ))


def _words(m: str) -> str:
    y, mo = m.split("-")
    return f"{MONTHS[int(mo) - 1].title()} {y}"


def _lines(d: dict) -> list[str]:
    out = [f"Your name is {d['first']} {d['last']}."]
    if d["preferred"]:
        out.append(f"You like to be called {d['preferred']}.")
    out += [
        f"Your email is {d['email']}.",
        f"Your phone number is {d['phone']}.",
        f"You live in {d['city']}, {d['state']} {d['postal']}, {d['country']}.",
        f"Your resume is {Path(d['resume']).name}.",
    ]
    if d["employer"]:
        end = "now" if d["wcurrent"] else _words(d["wend"])
        out.append(f"Your latest job was {d['title']} at {d['employer']}, from {_words(d['wstart'])} to {end}.")
    else:
        out.append("You have no job to add.")
    if d["school"]:
        out.append(f"You studied {d['major']}, {d['degree']}, at {d['school']}, from {_words(d['sstart'])} to {_words(d['send'])}.")
    else:
        out.append("You have no school to add.")
    out.append(f"You {'are' if d['authorized'] else 'are not'} authorized to work in {d['auth_country']}.")
    out.append(f"You {'will' if d['sponsor'] else 'will not'} need sponsorship.")
    for k, name in (("linkedin", "LinkedIn"), ("github", "GitHub"), ("portfolio", "portfolio")):
        if d[k]:
            out.append(f"Your {name} link is {d[k]}.")
    if not (d["linkedin"] or d["github"] or d["portfolio"]):
        out.append("You added no links.")
    return out


def _run(prompt: UserPrompt, say: Say, d: dict, keys: list[str], can_exit: bool) -> str:
    """Asks the steps in order. Returns "done", "back" (left before the first step) or "stop"."""
    steps = [s for s in STEPS if s.key in keys]
    i, way = 0, 1
    while 0 <= i < len(steps):
        s = steps[i]
        if not s.applies(d):
            i += way
            continue
        q = Question(
            text=s.text(d), kind=s.kind, can_skip=s.optional,
            can_go_back=can_exit or any(t.applies(d) for t in steps[:i]),
            default_focus="no" if s.kind == "yes_no" else "",
        )
        a = ask_valid(prompt, q, lambda v, s=s: s.check(s.key, d, v), say)
        if a.action == "answer":
            d[s.key], way = a.value, 1
        elif a.action == "skip" and s.optional:
            d[s.key], way = "", 1
        elif a.action == "back" and q.can_go_back:
            way = -1
        elif a.action in ("skip", "back"):
            continue  # not allowed here: ask again
        else:
            return "stop"
        i += way
    return "back" if i < 0 else "done"


def _change(prompt: UserPrompt, say: Say, d: dict) -> bool:
    """Lets the user pick one answer to change. False means stop."""
    q = Question(text="Which answer would you like to change?", kind="choice", options=list(GROUPS), can_skip=True, can_go_back=True)
    a = ask_valid(prompt, q, lambda v: clean_choice(str(v), list(GROUPS)), say)
    if a.action == "answer":
        new = dict(d)
        end = _run(prompt, say, new, GROUPS[a.value], True)
        if end == "done":  # going back out drops a half-made change
            d.update(new)
        return end != "stop"
    return a.action in ("skip", "back")


def _review(prompt: UserPrompt, say: Say, d: dict, base: Profile) -> Profile | None:
    while True:
        for line in _lines(d):
            say(line)
        q = Question(text="Is all of this correct?", kind="yes_no", default_focus="no")
        a = ask_valid(prompt, q, lambda v: _yn(v), say)
        if a.action != "answer":
            return None
        if a.value:
            return _build(d, base)
        if not _change(prompt, say, d):
            return None


def run_interview(prompt: UserPrompt, say: Say, *, profile: Profile | None = None, need_adult: bool = False) -> Profile | None:
    base = profile or Profile()
    if need_adult:
        q = Question(text="Are you 18 years old or older?", kind="yes_no", default_focus="no")
        a = ask_valid(prompt, q, lambda v: _yn(v), say)
        if a.action != "answer":
            return None
        if not a.value:
            say("Thank you. This app is for people who are 18 or older, so I can’t continue. Nothing was saved.")
            return None
    d = _load(base)
    if _run(prompt, say, d, [s.key for s in STEPS], False) != "done":
        return None
    return _review(prompt, say, d, base)


def edit_profile(prompt: UserPrompt, say: Say, profile: Profile) -> Profile | None:
    d = _load(profile)
    if not _change(prompt, say, d):
        return None
    return _review(prompt, say, d, profile)
