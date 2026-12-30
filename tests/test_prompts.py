import re

import pytest

from app.prompts import Answer, Question, ScriptedPrompt, ask_valid, ask_yes_no
from app.user_profile import InputError, clean_email


def test_answer_repr_hides_value():
    assert "secret" not in repr(Answer(value="secret"))


@pytest.mark.parametrize("reply,expected", [
    ("yes", True), (True, True), ("Yes.", True),
    ("no", False), ("maybe", False), ("", False), (None, False),
    (Answer(action="stop"), False), (Answer(action="skip"), False), (Answer(action="back"), False),
])
def test_only_explicit_yes_is_true(reply, expected):
    p = ScriptedPrompt([("ok?", reply)])
    assert ask_yes_no(p, "ok?") is expected
    assert p.asked[0].default_focus == "no" and p.asked[0].kind == "yes_no"


def test_ask_valid_repeats_with_message_and_changes_nothing_else():
    said = []
    p = ScriptedPrompt([("email", "sam@example"), ("email", Answer(action="repeat")), ("email", " sam@example.com ")])
    q = Question(text="Your email?")
    a = ask_valid(p, q, clean_email, said.append)
    assert a.value == "sam@example.com"
    assert said == ["That email address looks incomplete."]
    assert p.errors == ["", "That email address looks incomplete.", "That email address looks incomplete."]
    assert all(x == q for x in p.asked)


@pytest.mark.parametrize("action", ["skip", "back", "stop"])
def test_ask_valid_returns_navigation(action):
    p = ScriptedPrompt([("email", Answer(action=action))])
    assert ask_valid(p, Question(text="Your email?"), clean_email).action == action


def test_scripted_unexpected_question_raises_naming_it():
    with pytest.raises(AssertionError, match="Surprise"):
        ScriptedPrompt([("email", "x")]).ask(Question(text="Surprise?"))


def test_scripted_regex_callable_and_records():
    p = ScriptedPrompt([(re.compile(r"^Em"), "a")])
    assert p.ask(Question(text="Email?")).value == "a"
    c = ScriptedPrompt(lambda q, e: Answer(action="stop"))
    assert c.ask(Question(text="x")).action == "stop"
    assert [q.text for q in p.asked] == ["Email?"]


def test_repeat_asks_the_yes_no_question_again():
    from app.prompts import Answer, ScriptedPrompt, ask_yes_no

    replies = iter([Answer(action="repeat"), Answer(action="details"), Answer(value="yes")])
    p = ScriptedPrompt(lambda q, e: next(replies))
    assert ask_yes_no(p, "Continue?") is True
    assert len(p.asked) == 3
