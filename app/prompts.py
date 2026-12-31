"""How the app asks the user anything. The window implements UserPrompt; tests use ScriptedPrompt."""

import re
from typing import Callable, Literal, Protocol

from pydantic import Field

from app.schemas import Strict
from app.user_profile import InputError

Action = Literal["answer", "skip", "back", "repeat", "details", "stop", "done"]


class Question(Strict):
    text: str
    kind: Literal["text", "choice", "yes_no", "file", "handoff"] = "text"
    options: list[str] = []
    can_skip: bool = False
    can_go_back: bool = False
    default_focus: str = ""  # "no" for approvals, "review" before Submit
    sensitive: bool = False  # the answer must not be repeated aloud
    voice_allowed: bool = True


class Answer(Strict):
    action: Action = "answer"
    value: str | bool | None = Field(default=None, repr=False)


class UserPrompt(Protocol):
    def ask(self, question: Question, error: str = "") -> Answer:
        """Blocks until the user responds. Timeout, closed window or silence come back as "stop"."""


_YES = {"yes", "y", "yeah", "yep", "true"}
_NO = {"no", "n", "nope", "false"}


def parse_yes_no(value) -> bool | None:
    if isinstance(value, bool):
        return value
    t = str(value or "").strip().lower().rstrip(".!")
    return True if t in _YES else False if t in _NO else None


def ask_yes_no(prompt: UserPrompt, text: str, *, default_focus: str = "no", **kw) -> bool:
    """Only an explicit yes is True: no, skip, stop, anything unclear is False."""
    q = Question(text=text, kind="yes_no", default_focus=default_focus, **kw)
    while (a := prompt.ask(q)).action in ("repeat", "details"):
        pass
    return a.action == "answer" and parse_yes_no(a.value) is True


def ask_valid(prompt: UserPrompt, question: Question, check: Callable, say: Callable[[str], None] | None = None) -> Answer:
    """Asks again with the check's message until it passes. Returns the answer with the cleaned value."""
    error = ""
    while True:
        a = prompt.ask(question, error)
        if a.action in ("repeat", "details"):
            continue
        if a.action != "answer":
            return a
        try:
            return Answer(action="answer", value=check(a.value))
        except InputError as e:
            error = str(e)
            if say:
                say(error)


class ScriptedPrompt:
    """script: list of (fragment or re.Pattern, Answer or value), each used once in order of match; or a callable."""

    def __init__(self, script):
        self.script = script if callable(script) else list(script)
        self.asked: list[Question] = []
        self.errors: list[str] = []

    def ask(self, question: Question, error: str = "") -> Answer:
        self.asked.append(question)
        self.errors.append(error)
        if callable(self.script):
            reply = self.script(question, error)
        else:
            for i, (pat, r) in enumerate(self.script):
                hit = pat.search(question.text) if isinstance(pat, re.Pattern) else pat.lower() in question.text.lower()
                if hit:
                    del self.script[i]
                    reply = r
                    break
            else:
                raise AssertionError(f"Unexpected question: {question.text!r}")
        return reply if isinstance(reply, Answer) else Answer(action="answer", value=reply)
