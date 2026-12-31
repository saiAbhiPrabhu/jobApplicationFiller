"""Profile model, storage and input checks. Messages are exact per the spec table."""

import mimetypes
import re
from pathlib import Path

from app.schemas import Sensitivity, Strict
from app.storage import load_encrypted, save_encrypted


class InputError(ValueError):
    pass


class Address(Strict):
    line1: str = ""
    line2: str = ""
    city: str = ""
    state: str = ""
    postal_code: str = ""
    country: str = ""


class Contact(Strict):
    first_name: str = ""
    middle_name: str = ""
    last_name: str = ""
    preferred_name: str = ""
    email: str = ""
    phone: str = ""
    address: Address = Address()


class Work(Strict):
    employer: str = ""
    title: str = ""
    location: str = ""
    start: str = ""
    end: str | None = None
    current: bool = False
    description: str = ""


class Education(Strict):
    school: str = ""
    degree: str = ""
    major: str = ""
    gpa: str = ""
    start: str = ""
    end: str = ""


class Eligibility(Strict):
    country: str = ""
    authorized_to_work: bool | None = None
    needs_sponsorship: bool | None = None


class Links(Strict):
    linkedin: str = ""
    github: str = ""
    portfolio: str = ""


class Files(Strict):
    resume: str = ""
    cover_letter: str = ""


class SavedAnswer(Strict):
    question: str = ""
    answer: str = ""


class Profile(Strict):
    contact: Contact = Contact()
    work: list[Work] = []
    education: list[Education] = []
    eligibility: list[Eligibility] = []
    links: Links = Links()
    files: Files = Files()
    saved_answers: list[SavedAnswer] = []


# ---- input checks ----

MONTHS = ["january", "february", "march", "april", "may", "june", "july",
          "august", "september", "october", "november", "december"]


def clean_email(text: str) -> str:
    t = text.strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s.]+", t):
        raise InputError("That email address looks incomplete.")
    return t


def clean_phone(text: str) -> str:
    digits = re.sub(r"\D", "", text)
    if len(digits) == 11 and digits[0] == "1":
        digits = digits[1:]
    if len(digits) != 10:
        raise InputError("That phone number needs an area code.")
    return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"


def clean_month(text: str) -> str:
    t = text.strip().lower().replace(",", "")
    m = re.fullmatch(r"(\d{4})-(\d{2})", t)
    if m:
        year, month = int(m[1]), int(m[2])
    else:
        m = re.fullmatch(r"([a-z]+)\.? (\d{4})", t)
        names = [n for n in MONTHS if m and len(m[1]) >= 3 and n.startswith(m[1])]
        if not names:
            raise InputError("That month isn’t valid.")
        year, month = int(m[2]), MONTHS.index(names[0]) + 1
    if not 1 <= month <= 12 or year < 1900:
        raise InputError("That month isn’t valid.")
    return f"{year:04d}-{month:02d}"


def check_date_range(start: str, end: str) -> tuple[str, str]:
    s, e = clean_month(start), clean_month(end)
    if e < s:
        raise InputError("The end date is before the start date.")
    return s, e


def check_resume(path, accepted_types: list[str] | None = None) -> Path:
    p = Path(str(path).strip().strip('"'))
    if not p.is_file():
        raise InputError("I can’t find that file.")
    mime = mimetypes.guess_type(p.name)[0] or ""
    types = [t.strip().lower() for t in accepted_types or () if t.strip()]  # ".pdf", "application/pdf" or "image/*"
    if types and not any(t in (p.suffix.lower(), mime, "*/*") or t.endswith("/*") and mime.startswith(t[:-1])
                         for t in types):
        raise InputError("This site doesn’t accept that file type.")
    return p


_TEST_HOSTS = {"127.0.0.1:8765", "localhost:8766"}


def clean_job_url(url: str, allow_test_hosts: bool = False) -> str:
    from urllib.parse import urlsplit

    bad = InputError("I can’t open that as a secure job link.")
    t = url.strip()
    try:
        p = urlsplit(t)
        p.port
    except ValueError:
        raise bad from None
    if re.search(r"\s", t) or not p.hostname or "@" in p.netloc:
        raise bad
    if p.scheme == "https" or (p.scheme == "http" and allow_test_hosts and p.netloc.lower() in _TEST_HOSTS):
        return t
    raise bad


def _norm(s: str) -> str:
    return re.sub(r"[\W_]+", "", s.lower())


def clean_choice(answer: str, options: list[str]) -> str:
    a = _norm(answer)
    for o in options:
        if a and _norm(o) == a:
            return o
    raise InputError("That isn’t one of the options.")


def clean_required(answer: str) -> str:
    t = (answer or "").strip()
    if not t:
        raise InputError("This question needs an answer.")
    return t


_SSN = re.compile(r"(?<!\d)\d{3}[-‐-―−.\s]?\d{2}[-‐-―−.\s]?\d{4}(?!\d)")
_LONG = re.compile(
    r"(?<!\d)(?:\d{13,19}|\d{4}(?:[ -]\d{4}){2,3}(?:[ -]\d{1,3})?|\d{4}[ -]\d{6}[ -]\d{5})(?!\d)"
)


def reject_forbidden(text: str, *, postal_code: bool = False) -> None:
    if postal_code and re.fullmatch(r"\s*(\d{5}(-\d{4})?|\d{9})\s*", text):
        return
    if _SSN.search(text):
        raise InputError("I don’t store Social Security numbers.")
    if _LONG.search(text):
        raise InputError("I don’t store full bank, card or ID numbers.")


# ---- storage ----

def _strings(node, path=""):
    if isinstance(node, str):
        yield path, node
    elif isinstance(node, dict):
        for k, v in node.items():
            yield from _strings(v, f"{path}.{k}" if path else k)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _strings(v, f"{path}[{i}]")


def save_profile(profile: Profile, path) -> None:
    for key, text in _strings(profile.model_dump()):
        reject_forbidden(text, postal_code=key == "contact.address.postal_code")
    if not all(can_save_answer(a.question) for a in profile.saved_answers):
        raise InputError("I don’t store answers to salary or sensitive questions.")
    save_encrypted(path, profile.model_dump_json().encode("utf-8"))


def load_profile(path) -> Profile:
    return Profile.model_validate_json(load_encrypted(path))


def _flat(profile: Profile) -> dict[str, str | None]:
    out = {}
    for key, v in _strings_and_flags(profile.model_dump()):
        out[key] = v
    return out


def _strings_and_flags(node, path=""):
    if isinstance(node, dict):
        for k, v in node.items():
            yield from _strings_and_flags(v, f"{path}.{k}" if path else k)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _strings_and_flags(v, f"{path}[{i}]")
    elif node is None or node == "":
        yield path, None
    elif isinstance(node, bool):
        yield path, "yes" if node else "no"
    else:
        yield path, str(node)


def profile_keys(profile: Profile) -> list[str]:
    return list(_flat(profile))


def get_value(profile: Profile, key: str) -> str | None:
    flat = _flat(profile)
    if key not in flat:
        raise KeyError(key)
    return flat[key]


def can_save_answer(question: str) -> bool:
    if re.search(r"salary|compensation|pay expectation|desired pay", question, re.I):
        return False
    from app.policy import classify

    return classify(question)[0] == Sensitivity.NORMAL
