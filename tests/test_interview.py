import re
from pathlib import Path

import pytest

from app import interview
from app.interview import edit_profile, run_interview
from app.prompts import Answer, ScriptedPrompt
from app.user_profile import (
    Address, Contact, Eligibility, Education, Files, Links, Profile, Work,
)

SSN = "000-12-3456"


@pytest.fixture
def resume(tmp_path):
    f = tmp_path / "resume.pdf"
    f.write_bytes(b"%PDF")
    return str(f)


def happy(resume, **over):
    r = dict(first="Sam", last="Rivera", preferred="Sammy", email="sam@example.com", phone="(301) 555-0142",
             city="Bethesda", state="MD", postal="20814-1234", country="United States", resume=resume,
             employer="Acme", title="Cashier", wstart="June 2024", wcurrent="no", wend="May 2025",
             school="State College", degree="BA", major="History", sstart="2020-09", send="May 2024",
             auth="United States", authorized="yes", sponsor="no", linkedin="https://example.com/in/sam",
             github="", portfolio="")
    r.update(over)
    return r


def pairs(r):
    return [
        ("first name", r["first"]), ("last name", r["last"]), ("different", r["preferred"]),
        ("email", r["email"]), ("phone", r["phone"]), ("city", r["city"]), ("state", r["state"]),
        ("postal", r["postal"]), ("country do you live", r["country"]), ("resume", r["resume"]),
        ("employer", r["employer"]), ("job title", r["title"]), ("start?", r["wstart"]),
        ("current job", r["wcurrent"]), ("finish?", r["wend"]),
        ("recent school", r["school"]), ("degree", r["degree"]), ("major", r["major"]),
        ("start school", r["sstart"]), ("finish, or", r["send"]),
        ("applying for work", r["auth"]), ("authorized", r["authorized"]), ("sponsorship", r["sponsor"]),
        ("LinkedIn", r["linkedin"]), ("GitHub", r["github"]), ("portfolio", r["portfolio"]),
    ]


def expected(resume):
    return Profile(
        contact=Contact(first_name="Sam", last_name="Rivera", preferred_name="Sammy", email="sam@example.com",
                        phone="301-555-0142", address=Address(city="Bethesda", state="MD", postal_code="20814-1234", country="United States")),
        work=[Work(employer="Acme", title="Cashier", start="2024-06", end="2025-05", current=False)],
        education=[Education(school="State College", degree="BA", major="History", start="2020-09", end="2024-05")],
        eligibility=[Eligibility(country="United States", authorized_to_work=True, needs_sponsorship=False)],
        links=Links(linkedin="https://example.com/in/sam"), files=Files(resume=resume),
    )


def run(script, **kw):
    said = []
    p = ScriptedPrompt(script)
    return run_interview(p, said.append, **kw), p, said


def test_full_interview_exact_profile_and_readback(resume):
    out, p, said = run(pairs(happy(resume)) + [("correct", "yes")])
    assert out == expected(resume)
    assert "Your latest job was Cashier at Acme, from June 2024 to May 2025." in said
    assert "You are authorized to work in United States." in said
    assert "You will not need sponsorship." in said
    assert p.asked[0].can_go_back is False and p.asked[1].can_go_back is True
    assert p.asked[-1].default_focus == "no"


def test_skips_none_and_current_job(resume):
    r = happy(resume, preferred="", employer="none", school="None", linkedin="")
    script = [x for x in pairs(r) if x[0] not in ("job title", "start?", "current job", "finish?", "degree", "major", "start school", "finish, or")]
    script[2] = ("different", Answer(action="skip"))
    out, _, said = run(script + [("correct", "yes")])
    assert out.work == [] and out.education == [] and out.contact.preferred_name == ""
    assert "You have no job to add." in said and "You added no links." in said
    r = happy(resume, wcurrent="yes")
    script = [x for x in pairs(r) if x[0] != "finish?"]
    out, _, said = run(script + [("correct", "yes")])
    assert out.work[0].current and out.work[0].end is None
    assert "to now." in " ".join(said)


@pytest.mark.parametrize("key,field,bad,msg", [
    ("email", "email", "sam@example", "That email address looks incomplete."),
    ("phone", "phone", "555-0142", "That phone number needs an area code."),
    ("start?", "wstart", "2025-13", "That month isn’t valid."),
    ("finish?", "wend", "May 2023", "The end date is before the start date."),
    ("resume", "resume", "missing.pdf", "I can’t find that file."),
    ("authorized", "authorized", "perhaps", "That isn’t one of the options."),
    ("first name", "first", "  ", "This question needs an answer."),
])
def test_invalid_input_asks_again_changes_nothing(resume, key, field, bad, msg):
    r = happy(resume)
    script = []
    for k, v in pairs(r):
        if k == key:
            script.append((k, bad))
        script.append((k, v))
    out, p, _ = run(script + [("correct", "yes")])
    assert out == expected(resume)
    i = next(n for n, e in enumerate(p.errors) if e)
    assert p.errors[i] == msg and p.errors.count(msg) == 1
    assert p.asked[i] == p.asked[i - 1]


def test_go_back_returns_to_previous_question_and_keeps_answers(resume):
    r = happy(resume)
    script = [("first name", "Wrong"), ("last name", Answer(action="back")), ("first name", "Sam")] + pairs(r)[1:]
    out, p, _ = run(script + [("correct", "yes")])
    assert out == expected(resume)
    assert [q.text for q in p.asked[:3]] == ["What is your first name?", "What is your last name?", "What is your first name?"]


def test_back_on_first_question_is_asked_again(resume):
    script = [("first name", Answer(action="back"))] + pairs(happy(resume)) + [("correct", "yes")]
    out, _, _ = run(script)
    assert out == expected(resume)


def n_questions(resume):
    return len(pairs(happy(resume))) + 1


def test_stop_at_every_question_returns_none(resume):
    total = n_questions(resume)
    for n in range(total):
        script = pairs(happy(resume)) + [("correct", "yes")]
        seq = iter(script[:n])
        asked = []

        def fn(q, e, seq=seq, asked=asked):
            asked.append(q)
            try:
                k, v = next(seq)
            except StopIteration:
                return Answer(action="stop")
            assert k.lower() in q.text.lower()
            return v

        assert run_interview(ScriptedPrompt(fn), lambda s: None) is None
        assert len(asked) == n + 1


def test_no_at_readback_then_change_and_reread(resume):
    script = pairs(happy(resume)) + [("correct", "no"), ("Which answer", "email"), ("email", "new@example.com"), ("correct", "yes")]
    out, p, said = run(script)
    assert out.contact.email == "new@example.com"
    assert out.model_copy(update={"contact": expected(resume).contact}) == expected(resume)
    assert said.count("Your name is Sam Rivera.") == 2


def test_no_at_readback_then_stop_returns_none(resume):
    out, _, _ = run(pairs(happy(resume)) + [("correct", "no"), ("Which answer", Answer(action="stop"))])
    assert out is None
    out, _, _ = run(pairs(happy(resume)) + [("correct", "no"), ("Which answer", "nonsense"), ("Which answer", Answer(action="stop"))])
    assert out is None


def test_change_group_back_returns_to_readback(resume):
    script = pairs(happy(resume)) + [("correct", "no"), ("Which answer", "Name"), ("first name", Answer(action="back")),
                                     ("correct", "yes")]
    out, _, _ = run(script)
    assert out == expected(resume)


def test_readback_unclear_answer_is_not_yes(resume):
    out, p, _ = run(pairs(happy(resume)) + [("correct", "sure"), ("correct", Answer(action="stop"))])
    assert out is None and p.errors[-1] == "That isn’t one of the options."


FREE = ["first name", "last name", "different", "email", "phone", "city", "state", "postal", "country do you live",
        "employer", "job title", "start?", "finish?", "recent school", "degree", "major", "start school", "finish, or",
        "applying for work", "LinkedIn", "GitHub", "portfolio"]


@pytest.mark.parametrize("key", FREE)
def test_forbidden_number_rejected_in_every_free_text_question(resume, key):
    script = []
    for k, v in pairs(happy(resume)):
        if k == key:
            script.append((k, f"x {SSN}" if k != "postal" else SSN))
        script.append((k, v))
    out, p, said = run(script + [("correct", "yes")])
    assert out == expected(resume)
    msg = "I don’t store Social Security numbers."
    assert p.errors.count(msg) == 1 and said.count(msg) == 1


def test_zip_plus_four_allowed_only_for_postal(resume):
    out, _, _ = run(pairs(happy(resume)) + [("correct", "yes")])
    assert out.contact.address.postal_code == "20814-1234"
    r = happy(resume, city="20814-1234")
    out, p, _ = run(pairs(r) + [("city", "Bethesda"), ("correct", "yes")])
    assert out == expected(resume) and p.errors.count("I don’t store Social Security numbers.") == 1


def test_need_adult_yes_asks_first(resume):
    out, p, _ = run([("18", "yes")] + pairs(happy(resume)) + [("correct", "yes")], need_adult=True)
    assert out == expected(resume) and "18" in p.asked[0].text and p.asked[0].default_focus == "no"


@pytest.mark.parametrize("reply", ["no", Answer(action="stop"), Answer(action="skip")])
def test_need_adult_not_yes_ends_with_nothing(reply):
    out, p, said = run([("18", reply)], need_adult=True)
    assert out is None and len(p.asked) <= 2
    if reply == "no":
        assert any("Nothing was saved" in s for s in said)


def test_adult_not_asked_by_default(resume):
    _, p, _ = run(pairs(happy(resume)) + [("correct", "yes")])
    assert not any("18" in q.text for q in p.asked)


def test_closed_window_is_never_yes(resume):
    stop = ScriptedPrompt(lambda q, e: Answer(action="stop"))
    assert run_interview(stop, lambda s: None) is None
    assert run_interview(stop, lambda s: None, need_adult=True) is None


def test_edit_profile_changes_one_answer_and_keeps_the_rest(resume):
    base = expected(resume).model_copy(update={"contact": expected(resume).contact.model_copy(
        update={"address": expected(resume).contact.address.model_copy(update={"line1": "1 Main St"})})})
    p = ScriptedPrompt([("Which answer", "Phone"), ("phone", "301-555-0199"), ("correct", "yes")])
    out = edit_profile(p, lambda s: None, base)
    assert out.contact.phone == "301-555-0199"
    assert out.model_copy(update={"contact": base.contact}) == base
    assert out.contact.address.line1 == "1 Main St"
    assert edit_profile(ScriptedPrompt([("Which answer", Answer(action="stop"))]), lambda s: None, base) is None


def test_interview_file_names_no_provider():
    src = Path(interview.__file__).read_text().lower()
    assert "gemini" not in src and "google" not in src


def _saved_profile():
    from app.user_profile import Address, Contact, Eligibility, Files, Profile

    return Profile(
        contact=Contact(first_name="Maya", last_name="Testerson", email="maya@example.com", phone="301-555-0142",
                        address=Address(city="X", state="MD", postal_code="20001", country="US")),
        eligibility=[Eligibility(country="US", authorized_to_work=True, needs_sponsorship=False)],
        files=Files(resume="resume.pdf"))


def test_a_new_work_country_asks_authorization_and_sponsorship_again():
    from app.interview import edit_profile
    from app.prompts import ScriptedPrompt

    p = ScriptedPrompt([("which answer", "Work authorization and sponsorship"), ("which country", "Canada"),
                        ("authorized", "no"), ("sponsorship", "yes"), ("all of this correct", "yes")])
    e = edit_profile(p, lambda s: None, _saved_profile()).eligibility[0]
    assert (e.country, e.authorized_to_work, e.needs_sponsorship) == ("Canada", False, True)


def test_going_back_out_of_an_edit_drops_the_half_made_change():
    from app.interview import edit_profile
    from app.prompts import Answer, ScriptedPrompt

    back = Answer(action="back")
    p = ScriptedPrompt([("which answer", "Job"), ("recent employer", "Acme"), ("job title", back),
                        ("recent employer", back), ("all of this correct", "yes")])
    before = _saved_profile()
    assert edit_profile(p, lambda s: None, before) == before
