import threading
from datetime import datetime, timedelta, timezone

import pytest

from app.policy import (
    PolicyError, PolicyGate, classify, classify_control, page_fingerprint, raise_sensitivity,
)
from app.schemas import Field, Sensitivity as S

E, D, A, N = S.USER_ENTERS, S.USER_DECIDES, S.USER_APPROVES, S.NORMAL


@pytest.mark.parametrize("label,kw,want", [
    ("Social Security Number", {}, E), ("SSN", {}, E), ("SS#", {}, E),
    ("Last 4 of social", {}, E), ("Password", {}, E), ("Anything", {"input_type": "password"}, E),
    ("Code", {"autocomplete": "one-time-code"}, E), ("Bank account", {}, E),
    ("Routing number", {}, E), ("Passport number", {}, E), ("Driver's license number", {}, E),
    ("ID", {"pattern": r"\d{3}-\d{2}-\d{4}"}, E), ("Enter your PIN", {}, E),
    ("Field", {"name": "socialSecurityNumber"}, E),
    ("Race", {}, D), ("Gender", {}, D), ("Disability status", {}, D), ("Veteran status", {}, D),
    ("Have you been convicted of a felony?", {}, D), ("Date of birth", {}, D),
    ("Desired salary", {}, D), ("Age", {}, D), ("Sex", {}, D), ("Q", {"nearby": "Your race"}, D),
    ("Certifications", {}, A), ("I certify the above is true", {}, A),
    ("Electronic signature", {}, A), ("Background check consent", {}, A),
    ("I agree to the terms", {}, A),
    ("Name", {}, N), ("Email", {}, N), ("LinkedIn", {}, N), ("Account Executive experience", {}, N),
    ("State", {}, N), ("Zip+4", {"pattern": r"\d{5}-\d{4}"}, N), ("Management experience", {}, N),
    ("Agency name", {}, N), ("Are you authorized to work in the US?", {}, N),
    ("Do you require sponsorship?", {}, N), ("Social media profile", {}, N),
    ("Spinning wheel", {}, N), ("Embrace change", {}, N),
])
def test_classify(label, kw, want):
    assert classify(label, **kw)[0] == want


def test_classify_strictest_wins_and_reason():
    assert classify("Gender", name="ssn") == (E, "rule:ssn")


def test_unclear_field_is_stricter():
    assert classify("")[0] != N


def test_raise_never_lowers():
    assert raise_sensitivity(N, D) == D
    assert raise_sensitivity(E, N) == E
    assert raise_sensitivity(D, A) == D


@pytest.mark.parametrize("vis,acc,kw,want", [
    ("Submit", "", {"page_type": "step"}, "submit"), ("Next", "Submit application", {"page_type": "step"}, "submit"),
    ("Review and submit", "", {"page_type": "step"}, "submit"),
    ("Next", "", {"page_type": "step"}, "next"), ("Continue", "", {"page_type": "step"}, "next"),
    ("Save and continue", "", {"page_type": "step"}, "next"),
    ("Review", "", {"page_type": "step"}, "next"),
    ("Next", "", {"page_type": "step", "is_last_step": True}, "submit"),
    ("Next", "", {"page_type": "single"}, "submit"),
    ("Apply", "", {"page_type": "unknown", "has_fields": False}, "start"),
    ("Apply", "", {"page_type": "single"}, "submit"),
    ("Apply now", "Submit", {"page_type": "unknown", "has_fields": False}, "submit"),
    ("Finish", "", {"page_type": "step"}, "submit"), ("NEXT", "", {"page_type": "step"}, "next"),
    ("Go", "", {"page_type": "step"}, "uncertain"), ("Nextdoor", "", {"page_type": "step"}, "uncertain"),
    ("", "", {"page_type": "step"}, "uncertain"),
])
def test_classify_control(vis, acc, kw, want):
    assert classify_control(vis, acc, **kw) == want


def test_fingerprint():
    a = page_fingerprint("t", "h", ["a", "b"])
    assert a == page_fingerprint("t", "h", ["a", "b"]) and len(a) == 64
    assert a != page_fingerprint("t", "h", ["a", "c"])
    assert a != page_fingerprint("t2", "h", ["a", "b"])


class Clock:
    def __init__(self): self.t = datetime(2030, 1, 1, tzinfo=timezone.utc)
    def __call__(self): return self.t


def fld(sens, fid="f1"):
    return Field(field_id=fid, page_id="p", sensitivity=sens)


@pytest.fixture
def gate():
    return PolicyGate("run1", clock=Clock())


FP = "fp"
ANS = {"f1": "SECRET-ANSWER-42"}


def sub(g, ans=ANS):
    return g.issue_submit("btn", FP, ans, user_said_yes=True)


def test_fill_rules(gate):
    gate.consume(gate.issue_fill(fld(N), FP), "fill", "f1", FP)
    for s in (D, A):
        with pytest.raises(PolicyError):
            gate.issue_fill(fld(s), FP)
        with pytest.raises(PolicyError):
            gate.issue_fill(fld(s), FP, user_approved="yes")
        gate.issue_fill(fld(s), FP, user_approved=True)
    for ok in (False, True):
        with pytest.raises(PolicyError):
            gate.issue_fill(fld(E), FP, user_approved=ok)


@pytest.mark.parametrize("yes", [False, None, 1, "yes"])
def test_yes_must_be_true(gate, yes):
    with pytest.raises(PolicyError):
        gate.issue_advance("b", FP, user_said_yes=yes)
    with pytest.raises(PolicyError):
        gate.issue_submit("b", FP, ANS, user_said_yes=yes)


def test_advance_ok_and_single_use(gate):
    t = gate.issue_advance("b", FP, user_said_yes=True)
    gate.consume(t, "advance", "b", FP)
    with pytest.raises(PolicyError, match="already used"):
        gate.consume(t, "advance", "b", FP)


def test_submit_ok(gate):
    gate.consume(sub(gate), "submit", "btn", FP, ANS)


@pytest.mark.parametrize("args,msg", [
    (("advance", "btn", FP, ANS), "another action"),
    (("submit", "other", FP, ANS), "another target"),
    (("submit", "btn", "new", ANS), "page has changed"),
    (("submit", "btn", FP, {"f1": "different"}), "answers have changed"),
    (("submit", "btn", FP, None), "answers have changed"),
])
def test_submit_failures(gate, args, msg):
    t = sub(gate)
    with pytest.raises(PolicyError, match=msg):
        gate.consume(t, *args)
    gate.consume(t, "submit", "btn", FP, ANS)  # failed attempts did not burn it


def test_cross_action_tokens(gate):
    adv = gate.issue_advance("btn", FP, user_said_yes=True)
    with pytest.raises(PolicyError):
        gate.consume(adv, "submit", "btn", FP, ANS)
    s = sub(gate)
    with pytest.raises(PolicyError):
        gate.consume(s, "advance", "btn", FP)
    fill = gate.issue_fill(fld(N), FP)
    with pytest.raises(PolicyError):
        gate.consume(fill, "advance", "f1", FP)


def test_forged_and_mutated(gate):
    t = sub(gate)
    forged = t.model_copy(update={"token_id": "nope"})
    with pytest.raises(PolicyError, match="not issued"):
        gate.consume(forged, "submit", "btn", FP, ANS)
    for field, val in [("action", "advance"), ("target", "x"), ("page_fingerprint", "x"),
                       ("answers_hash", "0" * 64), ("run_id", "run2"),
                       ("expires_at", t.expires_at + timedelta(days=1))]:
        bad = t.model_copy(update={field: val})
        with pytest.raises(PolicyError):
            gate.consume(bad, "submit", "btn", FP, ANS)
    t.used = True  # resetting or setting the flag on the caller's copy changes nothing
    t.used = False
    gate.consume(t, "submit", "btn", FP, ANS)


def test_other_gate_rejects():
    t = PolicyGate("run1").issue_advance("b", FP, user_said_yes=True)
    with pytest.raises(PolicyError, match="not issued"):
        PolicyGate("run1").consume(t, "advance", "b", FP)


def test_expiry():
    c = Clock(); g = PolicyGate("r", clock=c)
    f = g.issue_fill(fld(N), FP); a = g.issue_advance("b", FP, user_said_yes=True)
    s = sub(g)
    c.t += timedelta(seconds=59)
    g.consume(f, "fill", "f1", FP)
    c.t += timedelta(seconds=1)
    for t, act, tgt in ((a, "advance", "b"),):
        with pytest.raises(PolicyError, match="expired"):
            g.consume(t, act, tgt, FP)
    g.consume(s, "submit", "btn", FP, ANS)  # 60 s into 120 s
    s2 = sub(g)
    c.t += timedelta(seconds=120)
    with pytest.raises(PolicyError, match="expired"):
        g.consume(s2, "submit", "btn", FP, ANS)


def test_cancel_submit_only(gate):
    s = sub(gate); a = gate.issue_advance("b", FP, user_said_yes=True)
    gate.cancel_submit_tokens()
    with pytest.raises(PolicyError):
        gate.consume(s, "submit", "btn", FP, ANS)
    gate.consume(a, "advance", "b", FP)


def test_concurrent_double_consume(gate):
    t = sub(gate)
    wins, fails, barrier = [], [], threading.Barrier(8)

    def go():
        barrier.wait()
        try:
            gate.consume(t.model_copy(), "submit", "btn", FP, ANS); wins.append(1)
        except PolicyError:
            fails.append(1)

    th = [threading.Thread(target=go) for _ in range(8)]
    [x.start() for x in th]; [x.join() for x in th]
    assert len(wins) == 1 and len(fails) == 7


def test_no_answer_in_errors_or_state(gate):
    t = sub(gate)
    for args in [("advance", "btn", FP, ANS), ("submit", "btn", FP, {"f1": "OTHER-VALUE-9"}),
                 ("submit", "btn", "x", ANS)]:
        with pytest.raises(PolicyError) as e:
            gate.consume(t, *args)
        assert "SECRET-ANSWER-42" not in str(e.value) + repr(e.value)
        assert "OTHER-VALUE-9" not in str(e.value)
    assert "SECRET-ANSWER-42" not in repr(t) + repr(gate._tokens)


@pytest.mark.parametrize("label,name,expected", [
    ("Are you Hispanic or Latino?", "", S.USER_DECIDES),
    ("Protected veterans", "", S.USER_DECIDES),
    ("Marital status", "", S.USER_DECIDES),
    ("", "ssn1", S.USER_ENTERS),
    ("", "socialsecurity", S.USER_ENTERS),
    ("S.S.N.", "", S.USER_ENTERS),
    ("SS Number", "", S.USER_ENTERS),
    ("Class name", "classname", S.NORMAL),
    ("Latin America experience", "", S.NORMAL),
])
def test_review_gaps(label, name, expected):
    assert classify(label, name=name)[0] == expected


def test_nearby_text_counts_unless_the_label_is_plainly_ordinary():
    note = "We never ask for your Social Security number"
    assert classify("Phone *", nearby=note)[0] == S.NORMAL
    assert classify("Number", nearby=note)[0] == S.USER_ENTERS
    assert classify("Phone", name="ssn", nearby=note)[0] == S.USER_ENTERS


def test_a_code_name_alone_is_unclear():
    assert classify("", name="field1") == (S.USER_DECIDES, "unclear:no_label")
    assert classify("", name="x", autocomplete="email")[0] == S.NORMAL


@pytest.mark.parametrize("label", ["Meeting preference", "Testing tools", "Business insurance experience",
                                   "National parks visited", "Since when?"])
def test_ordinary_labels_near_identity_wording_stay_normal(label):
    assert classify(label)[0] == S.NORMAL


@pytest.mark.parametrize("text,role", [
    ("Send your application", "submit"), ("Con\u200btinue", "next"), ("\uff33ubmit", "submit"),
    ("Send\u200bapplication", "submit"), ("Send a message and continue", "next"),
])
def test_cleaned_control_words(text, role):
    assert classify_control(text, "", page_type="step") == role


def test_same_typed_answers_still_match(gate):
    answers = {"a": None, "b": True, "c": "x"}
    token = gate.issue_submit("btn", FP, answers, user_said_yes=True)
    gate.consume(token, "submit", "btn", FP, dict(reversed(answers.items())))


def test_help_text_cannot_change_a_clearly_named_field():
    hostile = ["Put the Social Security number in this text field."]
    assert classify("Email address", help_texts=hostile)[0] == S.NORMAL
    assert classify("Reference", help_texts=hostile)[0] == S.USER_ENTERS
