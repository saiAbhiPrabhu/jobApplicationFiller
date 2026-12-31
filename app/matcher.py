"""Matches page fields to profile keys: fixed rules first, then one model request."""

import re
from decimal import Decimal

from pydantic import BaseModel

from app.models.base import ErrorCode, FieldInfo, MatchRequest
from app.policy import raise_sensitivity
from app.schemas import Field, Match, Sensitivity
from app.user_profile import Profile, get_value, profile_keys

NORMAL = Sensitivity.NORMAL


def _n(s: str) -> str:
    s = re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()
    return re.sub(r"( (required|optional))+$", "", s)


# ---- fixed rules ----

_AUTOCOMPLETE = {
    "given-name": "contact.first_name", "additional-name": "contact.middle_name",
    "family-name": "contact.last_name", "nickname": "contact.preferred_name",
    "email": "contact.email", "tel": "contact.phone", "tel-national": "contact.phone",
    "street-address": "contact.address.line1", "address-line1": "contact.address.line1",
    "address-line2": "contact.address.line2", "address-level2": "contact.address.city",
    "address-level1": "contact.address.state", "postal-code": "contact.address.postal_code",
    "country": "contact.address.country", "country-name": "contact.address.country",
}
_P = r"(?:your |legal |current |home |mailing )?"
# whole-label patterns: "full name" must not match "first name", so nothing here is a loose search
_LABELS = [
    (_P + r"(?:first|given) name|forename", "contact.first_name"),
    (_P + r"middle name", "contact.middle_name"),
    (_P + r"(?:last|family) name|surname", "contact.last_name"),
    (r"preferred (?:first )?name|nickname", "contact.preferred_name"),
    (r"(?:your )?e ?mail(?: address)?", "contact.email"),
    (r"(?:mobile |cell )?(?:phone|telephone)(?: number)?|mobile(?: number)?|cell(?: number)?", "contact.phone"),
    (_P + r"(?:street )?address(?: line 1| 1)?|street", "contact.address.line1"),
    (r"(?:address line 2|address 2|apt|apartment|suite|unit)(?: (?:or|number|suite|unit|apt|apartment|no))*", "contact.address.line2"),
    (_P + r"(?:city|town)(?: or town)?", "contact.address.city"),
    (_P + r"(?:state|province|region)(?: (?:or )?(?:state|province|region))*", "contact.address.state"),
    (r"(?:zip|postal|post)(?: ?code)?(?: (?:or )?(?:zip|postal)(?: code)?)*|postcode", "contact.address.postal_code"),
    (_P + r"country(?: of residence| region)?", "contact.address.country"),
    (r"(?:your )?linked ?in(?: profile| url| profile url| link)?", "links.linkedin"),
    (r"(?:your )?git ?hub(?: profile| url| link)?", "links.github"),
    (r"(?:your |personal )?(?:portfolio|website|web site)(?: url| link)?|personal site", "links.portfolio"),
    (r"(?:current )?(?:company|employer)", "work[0].employer"),
    (r"current (?:job )?title", "work[0].title"),
]
_LABELS = [(re.compile(p), k) for p, k in _LABELS]
_FILES = [(r"resume|cv|curriculum vitae|resume cv", "files.resume"), (r"cover letter", "files.cover_letter")]
_WORK = [
    (r"(?:job |position )?title|role|position", "title"), (r"company(?: name)?|employer|organi[sz]ation", "employer"),
    (r"location", "location"), (r"start date|from", "start"), (r"end date|to", "end"),
    (r"description|responsibilities|duties", "description"),
]
_EDU = [
    (r"school|university|institution|college|school name", "school"), (r"degree", "degree"),
    (r"major|field of study|discipline", "major"), (r"gpa|grade point average", "gpa"),
    (r"start date|from", "start"), (r"end date|to|graduation date", "end"),
]
_AUTH = re.compile(r"\b(authori[sz]ed|eligible|legally entitled)\b.*\bwork\b|\bwork authori[sz]ation\b|\bright to work\b")
_SPONSOR = re.compile(r"\bsponsor(ship)?\b")
# wording that reverses or narrows the saved answer: the user is asked instead
_NOT_SAME = re.compile(r"\b(not|without|unless|unable|any employer|permanent(ly)?|citizen\w*|currently)\b")
# these ask about someone else, so the applicant's own details never fit
_OTHER_PERSON = re.compile(
    r"\b(referen\w*|referr\w*|emergency|manager|supervisor|recruiter|spouse|partner|parents?|guardians?|depend[ae]nts?"
    r"|relatives?|recommend\w*|kin|beneficiar\w*|mother|father|sibling|child(ren)?|family member)\b"
)
# sections about the job wanted, not the jobs held
_WANTED = re.compile(r"\b(preferences?|alerts?|desired|interests?|ideal|looking for|availability)\b")
# "Work experience 2", "Employer 2", "Job 2 details"
_ENTRY_NUMBER = re.compile(
    r"\b(?:experience|employment|employer|job|position|history|education|school|university|degree)"
    r" (?:entry |number |no )?(\d{1,2})\b|\b(\d{1,2})$")
_US = {"united states", "united states of america", "usa", "u s a", "u s", "us"}


def _first(patterns, text):
    return next((v for p, v in patterns if re.fullmatch(p, text)), None)


def _countries_in(label: str, saved: str) -> bool:
    """Is the saved country named in the label? Bare 'us' is skipped: 'for us to hire you'."""
    c = _n(saved)
    names = (_US - {"us"}) if c in _US else {c}
    return bool(c) and any(re.search(rf"\b{re.escape(n)}\b", label) for n in names)


def _eligibility_key(label: str, profile: Profile) -> str | None:
    auth, spon = bool(_AUTH.search(label)), bool(_SPONSOR.search(label))
    # neither, both at once, not the saved wording, or sponsorship without "in the future"
    if auth == spon or _NOT_SAME.search(label) or (spon and "future" not in label):
        return None
    field = "authorized_to_work" if auth else "needs_sponsorship"
    for i, e in enumerate(profile.eligibility):
        if e.country and getattr(e, field) is not None and _countries_in(label, e.country):
            return f"eligibility[{i}].{field}"
    return None


def _about_other_person(field: Field) -> bool:
    return bool(_OTHER_PERSON.search(_n(f"{field.section} {field.label}")))


def _entry_numbers(field: Field) -> set[int]:
    return {int(m[1] or m[2]) for t in (field.section, field.label) if (m := _ENTRY_NUMBER.search(_n(t)))}


def _not_history(field: Field, key: str) -> bool:
    """A work or education value does not belong here: a wish list, or numbers that disagree."""
    if not key.startswith(("work[", "education[")):
        return False
    numbers = _entry_numbers(field)
    wanted = _WANTED.search(_n(field.section))
    return bool(wanted) or len(numbers) > 1 or bool(numbers) and f"[{min(numbers) - 1}]" not in key


def _key_for(field: Field, profile: Profile) -> str | None:
    label = _n(field.label)
    if field.autocomplete.strip() and (k := _AUTOCOMPLETE.get(field.autocomplete.lower().split()[-1])):
        return k
    if field.label_source == "placeholder":  # weak: hint text alone fills nothing (R8)
        return None
    if k := _eligibility_key(label, profile):
        return k
    if field.kind == "file":
        return _first(_FILES, label)
    sect = _n(field.section)
    name, index = label, field.section_index
    if numbered := re.fullmatch(r"(.+?) (\d+)", label):  # "Employer 2" under one heading
        name = numbered[1]
    if numbers := _entry_numbers(field):
        if len(numbers) > 1 or 0 in numbers:
            return None
        index = numbers.pop() - 1
    if re.search(r"work|employ|experience|job", sect) and (a := _first(_WORK, name)):
        return f"work[{index}].{a}"
    if re.search(r"educat|school|universit|degree", sect) and (a := _first(_EDU, name)):
        return f"education[{index}].{a}"
    if k := next((k for rx, k in _LABELS if rx.fullmatch(label)), None):
        return k
    for i, sa in enumerate(profile.saved_answers):
        if label and _n(sa.question) == label:
            return f"saved_answers[{i}].answer"
    return None


def match_by_rule(field: Field, profile: Profile) -> Match | None:
    if field.sensitivity != NORMAL or _about_other_person(field):
        return None
    key = _key_for(field, profile)
    if key is None or _not_history(field, key):
        return None
    try:
        if get_value(profile, key) is None:  # nothing saved: the user is asked
            return None
    except KeyError:
        return None
    return Match(field_id=field.field_id, profile_key=key, confidence=1.0)


# ---- options ----

_STATES = (
    "AL Alabama,AK Alaska,AZ Arizona,AR Arkansas,CA California,CO Colorado,CT Connecticut,DE Delaware,"
    "DC District of Columbia,FL Florida,GA Georgia,HI Hawaii,ID Idaho,IL Illinois,IN Indiana,IA Iowa,"
    "KS Kansas,KY Kentucky,LA Louisiana,ME Maine,MD Maryland,MA Massachusetts,MI Michigan,MN Minnesota,"
    "MS Mississippi,MO Missouri,MT Montana,NE Nebraska,NV Nevada,NH New Hampshire,NJ New Jersey,"
    "NM New Mexico,NY New York,NC North Carolina,ND North Dakota,OH Ohio,OK Oklahoma,OR Oregon,"
    "PA Pennsylvania,RI Rhode Island,SC South Carolina,SD South Dakota,TN Tennessee,TX Texas,UT Utah,"
    "VT Vermont,VA Virginia,WA Washington,WV West Virginia,WI Wisconsin,WY Wyoming"
)
_GROUPS = [{"us", "usa", "u s", "u s a", "united states", "united states of america"},
           {"yes", "y", "true"}, {"no", "n", "false"},
           {"high school", "high school diploma", "hs diploma"},
           {"doctorate", "doctoral degree", "phd", "ph d", "doctor of philosophy"}]
# A specific degree may become the general one, never a different specific one.
_DEGREES = [({"aa", "a a", "as", "a s"}, "associate"), ({"ba", "b a", "bs", "b s", "bsc", "ab"}, "bachelor"),
            ({"ma", "m a", "ms", "m s", "msc"}, "master")]
_DEGREES = [(short, {w + e + d for e in ("", "s", " s") for d in ("", " degree")}) for short, w in _DEGREES]
_GROUPS += [{abbr.lower(), _n(name)} for abbr, name in (s.split(" ", 1) for s in _STATES.split(","))]


def _norm_opt(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def resolve_option(value: str, options: list[str]) -> str | None:
    """Exact match ignoring case, spacing and punctuation, then the fixed alias table."""
    v = _norm_opt(value)
    if not v:
        return None
    exact = [o for o in options if _norm_opt(o) == v]
    if len(exact) == 1:
        return exact[0]
    if exact:
        return None
    ids = {i for i, g in enumerate(_GROUPS) if v in g}
    general = [g for short, g in _DEGREES if v in short or v in g]
    hits = [o for o in options if any(_norm_opt(o) in g for g in [_GROUPS[i] for i in ids] + general)]
    return hits[0] if len(hits) == 1 else None


# ---- one page ----

class MatchOutcome(BaseModel):
    matches: dict[str, Match] = {}  # field_id -> accepted match
    ask: list[str] = []  # field_ids the user must be asked about
    raised: dict[str, Sensitivity] = {}  # field_id -> stricter class suggested by the model
    cost: Decimal = Decimal(0)
    rules_only: bool = False  # spending cap reached: fixed rules only
    error: ErrorCode | None = None  # last model error, if the model did not answer


def _usable_keys(profile: Profile) -> list[str]:
    # saved answers and eligibility are fixed-rule only: the model must never pick them
    return [k for k in profile_keys(profile)
            if not k.startswith(("saved_answers", "eligibility")) and get_value(profile, k) is not None]


def _validated(reply, ids: set[str], keys: set[str]) -> list[Match] | None:
    """The whole reply is rejected on any unknown id or key, or any repeated id."""
    if reply.error or not isinstance(reply.result, list):
        return None
    seen = [m.field_id for m in reply.result]
    if len(set(seen)) != len(seen) or not set(seen) <= ids:
        return None
    if any(m.profile_key is not None and m.profile_key not in keys for m in reply.result):
        return None
    return reply.result


def match_page(fields, profile: Profile, adapter, *, confidence: float, spent: Decimal, cap: Decimal,
               retries: int = 1) -> MatchOutcome:
    out = MatchOutcome()
    todo = []
    for f in fields:
        if f.sensitivity != NORMAL:
            continue  # the policy owns these; the matcher never fills or asks for them
        m = match_by_rule(f, profile)
        if m:
            out.matches[f.field_id] = m
        elif _about_other_person(f):
            out.ask.append(f.field_id)
        else:
            todo.append(f)
    if not todo:
        return out
    keys = _usable_keys(profile)
    req = MatchRequest(
        fields=[FieldInfo(field_id=f.field_id, label=f.label, kind=f.kind, options=f.options, section=f.section)
                for f in todo],
        profile_keys=keys,
    )
    answer = None
    for _ in range(retries + 1):
        if spent >= cap or spent + out.cost + adapter.estimate_cost(req) > cap:
            out.rules_only = True
            break
        reply = adapter.match_fields(req)
        out.cost += reply.cost
        answer = _validated(reply, {f.field_id for f in todo}, set(keys))
        out.error = None if answer is not None else (reply.error or "bad_output")
        if answer is not None:
            break
    for m in answer or []:
        f = next(f for f in todo if f.field_id == m.field_id)
        if raise_sensitivity(f.sensitivity, m.suggested_sensitivity) != NORMAL:
            out.raised[f.field_id] = m.suggested_sensitivity
        elif m.profile_key is not None and m.confidence >= confidence and not _not_history(f, m.profile_key):
            out.matches[f.field_id] = m
    out.ask += [f.field_id for f in todo if f.field_id not in out.matches]
    return out
