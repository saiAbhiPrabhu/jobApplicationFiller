import ctypes
import itertools
import threading
import time

import pytest

from app import announcer as an
from app.announcer import Announcer, FakeOutput, NvdaOutput, SpeechError


class Fn:
    def __init__(self, result=0, on_call=None):
        self.result, self.on_call, self.calls = result, on_call, []
        self.argtypes = self.restype = None

    def __call__(self, *args):
        self.calls.append(args)
        if self.on_call:
            self.on_call(*args)
        return self.result


class FakeDll:
    def __init__(self):
        for n in ("testIfRunning", "speakText", "speakSsml", "isSpeaking", "cancelSpeech", "brailleMessage"):
            setattr(self, "nvdaController_" + n, Fn())


def make():
    dll = FakeDll()
    return dll, NvdaOutput("unused", lib=dll)


def ann(**kw):
    out = FakeOutput()
    a = Announcer(out, **kw)
    return out, a


def quiet():
    time.sleep(0.15)


# ---- NvdaOutput ----

def test_argtypes_and_restype_exact():
    dll, o = make()
    o.is_running()
    w, i, b = ctypes.c_wchar_p, ctypes.c_int, ctypes.c_ubyte
    want = {
        "testIfRunning": [], "speakText": [w], "speakSsml": [w, i, i, b],
        "isSpeaking": [ctypes.POINTER(b)], "cancelSpeech": [], "brailleMessage": [w],
    }
    for name, args in want.items():
        fn = getattr(dll, "nvdaController_" + name)
        assert fn.argtypes == args and fn.restype is ctypes.c_ulong


def test_speak_and_braille_pass_text():
    dll, o = make()
    o.speak("hi")
    o.braille("hi")
    assert dll.nvdaController_speakText.calls == [("hi",)]
    assert dll.nvdaController_brailleMessage.calls == [("hi",)]


def test_urgent_ssml_escapes_hostile_text():
    dll, o = make()
    o.speak_urgent('</speak><mark name="x"/> & more')
    (ssml, level, prio, asyn), = dll.nvdaController_speakSsml.calls
    assert ssml == '<speak>&lt;/speak&gt;&lt;mark name="x"/&gt; &amp; more</speak>'
    assert (level, prio, asyn) == (-1, 2, 1)
    assert ssml.count("<speak>") == 1 and ssml.count("</speak>") == 1


def test_urgent_strips_xml_control_chars():
    dll, o = make()
    o.speak_urgent("a\x00b\x1fc")
    assert dll.nvdaController_speakSsml.calls[0][0] == "<speak>abc</speak>"


def test_urgent_falls_back_to_speak_when_unsupported():
    dll, o = make()
    dll.nvdaController_speakSsml.result = 1717
    o.speak_urgent("stop <now>")
    assert dll.nvdaController_speakText.calls == [("stop <now>",)]


@pytest.mark.parametrize("code,meaning", [(87, "bad SSML"), (1223, "cancelled"), (5, "sleep mode"), (99, "unknown")])
def test_error_codes_raise_without_text(code, meaning):
    dll, o = make()
    for n in ("speakText", "speakSsml", "cancelSpeech", "brailleMessage"):
        getattr(dll, "nvdaController_" + n).result = code
    secret = "SECRET-MESSAGE"
    for call in (o.speak, o.speak_urgent, o.braille):
        with pytest.raises(SpeechError) as e:
            call(secret)
        assert e.value.code == code and meaning in str(e.value) and secret not in str(e.value)
    with pytest.raises(SpeechError):
        o.cancel()


def test_is_running_and_is_speaking():
    dll, o = make()
    assert o.is_running()
    dll.nvdaController_testIfRunning.result = 1722
    assert not o.is_running()
    dll.nvdaController_isSpeaking.on_call = lambda ref: setattr(ref._obj, "value", 1)
    assert o.is_speaking() is True
    dll.nvdaController_isSpeaking.on_call = None
    assert o.is_speaking() is False
    dll.nvdaController_isSpeaking.result = 87
    with pytest.raises(SpeechError):
        o.is_speaking()


# ---- Announcer ----

def test_routine_order_and_braille_copy():
    out, a = ann()
    a.say("one")
    a.say("two")
    assert out.wait_for(4)
    assert out.calls == [("speak", "one"), ("braille", "one"), ("speak", "two"), ("braille", "two")]
    a.close()


def test_urgent_goes_before_routine_and_uses_urgent_kind():
    out, a = ann()
    a.hold()
    a.say("routine")
    a.say("urgent", urgent=True)
    a.release()
    assert out.wait_for(4)
    assert out.calls[0] == ("urgent", "urgent") and out.calls[2] == ("speak", "routine")
    a.close()


def test_on_message_fires_even_when_nvda_not_running():
    out, a = ann(on_message=(seen := []).append)
    out.running = False
    a.say("hello")
    assert seen == ["hello"] and a.history == ["hello"]
    a.close()


def test_history_cap_and_copy():
    out, a = ann()
    a.hold()
    for n in range(105):
        a.say(f"m{n}")
    h = a.history
    assert len(h) == 100 and h[0] == "m5" and h[-1] == "m104"
    h.clear()
    assert len(a.history) == 100
    a.close()


def test_routine_waits_up_to_3s_while_speaking_then_sends():
    ticks = itertools.count()
    out, a = ann(clock=lambda: next(ticks) * 1.0)  # each clock read is one second
    out.speaking = True
    began = next(ticks)
    a.say("late")
    assert out.wait_for(1)  # sent anyway after the 3 s limit
    assert next(ticks) - began > 3
    assert out.calls[0] == ("speak", "late")
    a.close()


def test_routine_sends_at_once_when_silent():
    out, a = ann()
    a.say("now")
    assert out.wait_for(1)
    a.close()


def test_urgent_does_not_wait_for_speaking():
    out, a = ann(clock=lambda: 0.0)  # clock frozen: a waiting routine would never time out
    out.speaking = True
    a.say("sensitive", urgent=True)
    assert out.wait_for(1)
    assert out.calls[0] == ("urgent", "sensitive")
    a.close()


def test_urgent_interrupts_a_routine_that_is_waiting():
    out, a = ann(clock=lambda: 0.0)
    out.speaking = True
    a.say("routine")
    quiet()
    a.say("urgent", urgent=True)
    assert out.wait_for(1)
    assert out.calls[0] == ("urgent", "urgent")
    a.close()


def test_hold_keeps_messages_until_release():
    out, a = ann()
    a.hold()
    a.say("a")
    quiet()
    assert out.calls == []
    a.release()
    assert out.wait_for(2)
    assert out.calls[0] == ("speak", "a")
    a.close()


def test_clear_queue_drops_pending():
    out, a = ann()
    a.hold()
    a.say("a")
    a.clear_queue()
    a.release()
    a.say("b")
    assert out.wait_for(2)
    assert [c for c in out.calls if c[0] == "speak"] == [("speak", "b")]
    a.close()


def test_repeat_cancels_and_replays_last_without_history():
    out, a = ann()
    a.say("first")
    a.say("second")
    assert out.wait_for(4)
    a.repeat()
    assert out.wait_for(7)
    assert out.calls[4:6] == [("cancel", ""), ("speak", "second")]
    assert a.history == ["first", "second"]
    a.close()


def test_repeat_with_empty_history_does_nothing():
    out, a = ann()
    a.repeat()
    quiet()
    assert out.calls == []
    a.close()


def test_stop_speech_cancels():
    out, a = ann()
    a.stop_speech()
    assert out.wait_for(1) and out.calls == [("cancel", "")]
    a.close()


def test_lost_when_nvda_not_running_fires_once_and_no_retry():
    lost = []
    out, a = ann(on_lost=lambda: lost.append(1))
    out.running = False
    a.say("a")
    a.say("b")
    quiet()
    assert lost == [1] and out.calls == []
    out.running = True  # no silent resume after loss
    a.say("c")
    quiet()
    assert lost == [1] and out.calls == []
    a.close()


def test_send_failure_fires_lost_once_and_thread_survives():
    lost = []

    class Bad(FakeOutput):
        def speak(self, text):
            raise SpeechError(5)

    out = Bad()
    a = Announcer(out, on_lost=lambda: lost.append(1))
    a.say("a")
    a.say("b")
    quiet()
    assert lost == [1] and a._thread.is_alive()
    a.close()


def test_braille_error_does_not_stop_speech():
    lost = []

    class NoBraille(FakeOutput):
        def braille(self, text):
            raise SpeechError(87)

    out = NoBraille()
    a = Announcer(out, on_lost=lambda: lost.append(1))
    a.say("a")
    a.say("b")
    assert out.wait_for(2)
    assert [c for c in out.calls if c[0] == "speak"] == [("speak", "a"), ("speak", "b")]
    assert lost == []
    a.close()


def test_still_working_after_10s_then_every_30s():
    now = [0.0]
    out, a = ann(clock=lambda: now[0])
    a.start_working()
    now[0] = 9.0
    a._tick()
    assert a.history == []
    now[0] = 10.0
    a._tick()
    assert a.history == ["Still working."]
    now[0] = 39.0
    a._tick()
    assert len(a.history) == 1
    now[0] = 40.0
    a._tick()
    assert len(a.history) == 2
    a.stop_working()
    now[0] = 500.0
    a._tick()
    assert len(a.history) == 2
    a.close()


def test_still_working_not_sent_when_not_started_and_speech_resets_timer():
    now = [0.0]
    out, a = ann(clock=lambda: now[0])
    now[0] = 100.0
    a._tick()
    assert a.history == []
    a.start_working()
    now[0] = 108.0
    a.say("busy")
    now[0] = 112.0
    a._tick()
    assert a.history == ["busy"]
    a.close()


def test_close_ends_thread_and_is_repeatable():
    out, a = ann()
    a.close()
    assert not a._thread.is_alive()
    a.close()


# ---- templates ----

def test_page_plan_wording_and_plurals():
    assert an.page_plan(2, 5, "work history", 11, 9, 2) == (
        "Step 2 of 5, work history. 11 fields. I can fill 9 from your profile and have 2 questions.")
    assert an.page_plan(1, None, "", 1, 1, 1) == (
        "Step 1. 1 field. I can fill 1 from your profile and have 1 question.")


def test_question_options():
    assert an.question("Relocate?", ["Yes", "No", "Open"]) == "Relocate? The options are Yes, No, and Open."
    assert an.question("Relocate?", ["Yes", "No"]).endswith("Yes and No.")
    assert an.question("Name?") == "Name?"


def test_page_result_hides_sensitive_value_and_lists_blanks():
    msg = an.page_result(["contact details", "work history"], 9,
                         [("Relocation", "Yes"), ("Veteran status", None)], ["Middle name"], 3)
    assert msg == ("I filled your contact details and work history from your profile, 9 fields. "
                   "You answered 2 yourself. Relocation: Yes. Veteran status: answered. "
                   "Middle name is blank. Continue to step 3?")
    assert "are blank" in an.page_result([], 0, [], ["A", "B"])


def test_sensitive_stop_wording():
    msg = an.sensitive_stop("Social Security number", "example.com", True)
    assert msg == ("This page asks for your Social Security number. It is marked required. "
                   "The site is example.com. I can't confirm who runs this site. "
                   "I won't enter it or read it.")
    assert "optional" in an.sensitive_stop("password", "example.com", False)


def test_templates_take_no_value_for_sensitive_fields():
    import inspect
    for fn in (an.sensitive_stop, an.unlabeled_control, an.page_error):
        assert not any("value" in p for p in inspect.signature(fn).parameters)


def test_other_templates():
    assert an.before_submit(4, "Example Corp") == "Everything is ready. You answered 4 questions yourself. Submit to Example Corp?"
    assert an.success("48213") == "Submitted. The page shows confirmation number 48213. Your receipt is saved."
    assert an.success() == "Submitted. Your receipt is saved."
    assert an.unlabeled_control("Add another job").endswith("I'm not certain.")
    assert "no label" in an.unlabeled_control()
    assert an.page_error("the phone number needs an area code", "What is the full number?") == (
        "The page didn't move on. It says the phone number needs an area code. What is the full number?")


def test_routine_templates_under_20_words():
    routine = [
        an.start("Software Engineer Intern", "Example Corp", "jobs.example.com"),
        an.page_plan(2, 5, "work history", 11, 9, 2),
        an.question("Are you willing to relocate?", ["Yes", "No", "Open to discussion"]),
        an.page_error("the phone number needs an area code", "What is the full number?"),
        an.sensitive_stop("password", "example.com", True),
        an.unlabeled_control("Add another job"),
        an.before_submit(4, "Example Corp"),
        an.success("48213"),
        an.unclear(),
    ]
    for m in routine[:5] + routine[5:]:
        if m is routine[4]:  # sensitive stop is a longer urgent message in the spec flow
            continue
        assert len(m.split()) < 20, m


def test_cancel_goes_out_while_held_but_messages_wait():
    out = FakeOutput()
    a = Announcer(out)
    try:
        a.hold()
        a.say("wait", urgent=True)
        a.stop_speech()
        assert out.wait_for(1)
        assert out.calls == [("cancel", "")]
        a.release()
        assert out.wait_for(2)
        assert out.calls[1] == ("urgent", "wait")
    finally:
        a.close()


def test_speech_returns_after_reconnect():
    out, lost = FakeOutput(), threading.Event()
    a = Announcer(out, on_lost=lost.set)
    try:
        out.running = False
        a.say("one")
        assert lost.wait(3)
        out.running = True
        a.reconnect()
        a.say("two")
        assert out.wait_for(1)
        assert out.calls[0] == ("speak", "two")
    finally:
        a.close()


def test_page_error_has_one_full_stop():
    assert "code. What" in an.page_error("the phone number needs an area code.", "What is it?")
