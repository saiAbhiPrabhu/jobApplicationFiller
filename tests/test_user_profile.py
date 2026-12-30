import sys
import types

import pytest

from app import storage, user_profile as up
from app.schemas import Sensitivity
from app.user_profile import InputError, Profile

SSN = "000-12-3456"


@pytest.fixture
def fake_crypto(monkeypatch):
    monkeypatch.setattr(storage, "protect", lambda b: b[::-1])
    monkeypatch.setattr(storage, "unprotect", lambda b: b[::-1])


def msg(fn, *a, **k):
    with pytest.raises(InputError) as e:
        fn(*a, **k)
    return str(e.value)


def test_email():
    assert up.clean_email(" sam@example.com ") == "sam@example.com"
    for bad in ("sam@example", "sam", "@example.com", "a b@example.com"):
        assert msg(up.clean_email, bad) == "That email address looks incomplete."


def test_phone():
    assert up.clean_phone("301-555-0142") == "301-555-0142"
    assert up.clean_phone("+1 (301) 555-0142") == "301-555-0142"
    assert msg(up.clean_phone, "555-0142") == "That phone number needs an area code."
    assert msg(up.clean_phone, "") == "That phone number needs an area code."


def test_month():
    assert up.clean_month("2025-06") == "2025-06"
    assert up.clean_month("June 2024") == "2024-06"
    assert up.clean_month("jun 2024") == "2024-06"
    for bad in ("2025-13", "2025-00", "Smarch 2024", "2024", ""):
        assert msg(up.clean_month, bad) == "That month isn’t valid."


def test_date_range():
    assert up.check_date_range("June 2024", "May 2025") == ("2024-06", "2025-05")
    assert msg(up.check_date_range, "May 2025", "June 2024") == "The end date is before the start date."
    assert msg(up.check_date_range, "2025-13", "2025-12") == "That month isn’t valid."


def test_resume(tmp_path):
    f = tmp_path / "cv.PDF"
    f.write_bytes(b"x")
    assert up.check_resume(f, [".pdf"]) == f
    assert msg(up.check_resume, tmp_path / "none.pdf") == "I can’t find that file."
    assert msg(up.check_resume, tmp_path) == "I can’t find that file."
    assert msg(up.check_resume, f, [".docx"]) == "This site doesn’t accept that file type."


def test_job_url():
    ok = "https://jobs.example.com/123?gh_jid=5"
    assert up.clean_job_url(ok) == ok
    for bad in ("http://jobs.example.com/1", "jobs.example.com", "", "https://", "ftp://x.com/1",
                "https://a b.com", "https://x@evil.com/1", "http://127.0.0.1:8765/job"):
        assert msg(up.clean_job_url, bad) == "I can’t open that as a secure job link."
    assert up.clean_job_url("http://127.0.0.1:8765/job", allow_test_hosts=True)
    assert up.clean_job_url("http://localhost:8766/job", allow_test_hosts=True)
    assert msg(up.clean_job_url, "http://example.com/job", allow_test_hosts=True)


def test_choice():
    opts = ["Yes, I am", "No"]
    assert up.clean_choice("  yes i AM!", opts) == "Yes, I am"
    for bad in ("maybe", "", "!!!"):
        assert msg(up.clean_choice, bad, opts) == "That isn’t one of the options."


def test_required():
    assert up.clean_required(" hi ") == "hi"
    assert msg(up.clean_required, "  ") == "This question needs an answer."


def test_reject_forbidden():
    ssn_msg = "I don’t store Social Security numbers."
    for bad in (SSN, "000123456", "000 12 3456", "000.12.3456", "my number is 000-12-3456 ok"):
        assert msg(up.reject_forbidden, bad) == ssn_msg
    for good in ("301-555-0142", "3015550142", "+1 301 555 0142", "Intern 2020 2021"):
        up.reject_forbidden(good)
    assert "bank" in msg(up.reject_forbidden, "4111111111111111")
    assert "bank" in msg(up.reject_forbidden, "4111 1111 1111 1111")


def test_zip_plus_4_only_in_postal():
    up.reject_forbidden("12345-6789", postal_code=True)
    up.reject_forbidden("123456789", postal_code=True)
    assert msg(up.reject_forbidden, SSN, postal_code=True) == "I don’t store Social Security numbers."


def sample():
    return Profile.model_validate({
        "contact": {"first_name": "Sam", "email": "sam@example.com", "phone": "301-555-0142",
                    "address": {"postal_code": "12345-6789", "city": "Town"}},
        "work": [{"employer": "Acme", "title": "Dev", "start": "2024-06", "current": True}],
        "eligibility": [{"country": "US", "authorized_to_work": True, "needs_sponsorship": False}],
    })


def test_save_load_roundtrip(tmp_path, fake_crypto):
    p = tmp_path / "profile.bin"
    up.save_profile(sample(), p)
    assert b"sam@example.com" not in p.read_bytes()
    assert up.load_profile(p) == sample()


def test_save_rejects_ssn_anywhere_and_leaves_old_file(tmp_path, fake_crypto):
    p = tmp_path / "profile.bin"
    up.save_profile(sample(), p)
    before = p.read_bytes()
    bad = sample()
    bad.work[0].description = f"id {SSN}"
    assert msg(up.save_profile, bad, p) == "I don’t store Social Security numbers."
    bad2 = sample()
    bad2.contact.address.postal_code = SSN
    assert msg(up.save_profile, bad2, p) == "I don’t store Social Security numbers."
    bad3 = sample()
    bad3.contact.address.line1 = "123456789"  # ZIP+4 exemption is postal only
    assert msg(up.save_profile, bad3, p)
    assert p.read_bytes() == before


def test_validation_error_hides_input():
    with pytest.raises(Exception) as e:
        Profile.model_validate({"contact": {"email": 5, "bogus": SSN}})
    assert SSN not in str(e.value)


def test_keys_and_values():
    pr = sample()
    keys = up.profile_keys(pr)
    assert "contact.phone" in keys and "work[0].title" in keys and "contact.address.postal_code" in keys
    assert up.get_value(pr, "contact.phone") == "301-555-0142"
    assert up.get_value(pr, "work[0].end") is None
    assert up.get_value(pr, "eligibility[0].authorized_to_work") == "yes"
    assert up.get_value(pr, "eligibility[0].needs_sponsorship") == "no"
    for bad in ("work[1].title", "__class__", "contact", "contact.nope", "work[0]"):
        with pytest.raises(KeyError):
            up.get_value(pr, bad)


def test_can_save_answer(monkeypatch):
    fake = types.ModuleType("app.policy")
    fake.classify = lambda label, **k: (
        (Sensitivity.USER_DECIDES, "x") if "veteran" in label.lower() else (Sensitivity.NORMAL, "")
    )
    monkeypatch.setitem(sys.modules, "app.policy", fake)
    assert up.can_save_answer("Why do you want this job?")
    assert not up.can_save_answer("What are your salary expectations?")
    assert not up.can_save_answer("Are you a veteran?")


@pytest.mark.parametrize("sep", ["", "-", " ", ".", "\u2013", "\u2014", "\u2011", "\u00a0"])
def test_ssn_rejected_with_any_separator(sep):
    with pytest.raises(InputError, match="Social Security"):
        up.reject_forbidden(sep.join(["000", "12", "3456"]))
