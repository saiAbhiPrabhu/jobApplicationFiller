import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import windows_check as wc  # noqa: E402


def mk(name, status=wc.PASS, log=None):
    def fn(ctx):
        if log is not None:
            log.append(name)
        return status, f"{name} reason"
    return name, fn


def crash(ctx):
    raise ValueError("boom")


def plat(**kw):
    p = {"system": "Windows", "build": 19045, "machine": "AMD64", "py_bits": 64, "py_version": (3, 12)}
    return lambda: {**p, **kw}


def test_order_and_crash_isolation():
    log = []
    checks = [mk("a", log=log), ("b", crash), mk("c", wc.SKIP, log)]
    res = wc.run_checks(checks, {}, say=lambda *_: None)
    assert log == ["a", "c"]
    assert [(n, s) for n, s, _ in res] == [("a", wc.PASS), ("b", wc.FAIL), ("c", wc.SKIP)]
    assert "ValueError" in res[1][2]
    assert wc.exit_code(res) == 1


def test_only_runs_one():
    log = []
    res = wc.run_checks([mk("a", log=log), mk("b", log=log)], {}, only="b", say=lambda *_: None)
    assert log == ["b"] and len(res) == 1


def test_exit_code_zero_when_pass_or_skip():
    assert wc.exit_code([("a", wc.PASS, ""), ("b", wc.SKIP, "")]) == 0


def test_wrong_windows_version_stops_the_run():
    log, said = [], []
    ctx = {"platform": plat(build=22631), "versions": {}}
    res = wc.run_checks([("windows", wc.check_windows), mk("next", log=log)], ctx, say=said.append)
    assert log == [] and len(res) == 1 and res[0][1] == wc.FAIL
    assert any("requirements say to stop" in s for s in said)
    assert ctx["versions"]["windows_build"] == "22631"


def test_32_bit_python_fails_but_continues():
    log = []
    ctx = {"platform": plat(py_bits=32), "versions": {}}
    res = wc.run_checks([("windows", wc.check_windows), mk("next", log=log)], ctx, say=lambda *_: None)
    assert res[0][1] == wc.FAIL and log == ["next"]


def test_good_platform_passes():
    ctx = {"platform": plat(), "versions": {}}
    assert wc.check_windows(ctx)[0] == wc.PASS


def test_main_on_mac_exits_2(capsys):
    assert wc.main([], platform="darwin") == 2
    assert "needs Windows" in capsys.readouterr().out


def test_main_rejects_unknown_check():
    with pytest.raises(SystemExit) as e:
        wc.main(["--only", "nope"], platform="darwin")
    assert e.value.code == 2


def test_result_file_has_only_names_results_versions(tmp_path):
    res = [("windows", wc.PASS, "C:\\Users\\Alice\\x"), ("speech", wc.FAIL, "heard: my secret words")]
    versions = {"windows_build": "19045", "nvda": "2026.3.3", "playwright": "1.50.0", "browser": "Chrome 130.0"}
    f = tmp_path / "r.txt"
    wc.write_result(f, res, versions)
    text = f.read_text()
    assert text.splitlines() == [
        "windows_build: 19045", "nvda: 2026.3.3", "playwright: 1.50.0", "browser: Chrome 130.0",
        "windows: pass", "speech: fail"]
    assert "Alice" not in text and "secret" not in text


def test_result_file_marks_missing_versions_unknown(tmp_path):
    f = tmp_path / "r.txt"
    wc.write_result(f, [], {})
    assert "nvda: unknown" in f.read_text()


def test_summary_lists_failures():
    lines = wc.summary([("a", wc.PASS, ""), ("b", wc.FAIL, ""), ("c", wc.SKIP, "")])
    assert lines[0] == "Summary. 1 passed, 1 failed, 1 skipped." and "Failed: b." in lines


def test_black_screenshot_is_detected():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page()
        for colour, black in (("#000", True), ("#fff", False)):
            page.set_content(f"<body style='background:{colour}'>")
            assert wc.is_black(page, page.screenshot()) is black
        browser.close()


class FakeNvda:
    """Remembers what was spoken; can go silent for one kind of speech."""

    def __init__(self, silent=()):
        self.silent, self.heard = silent, ""

    def is_running(self):
        return True

    def speak(self, text, kind="speak"):
        self.heard = "" if kind in self.silent else "".join(c for c in text if c.isdigit())

    def speak_urgent(self, text):
        self.speak(text, "urgent")

    def braille(self, text):
        pass


@pytest.mark.parametrize("silent,expected", [((), wc.PASS), (("speak",), wc.FAIL), (("urgent",), wc.FAIL)])
def test_speech_passes_only_when_the_number_was_heard(monkeypatch, silent, expected):
    out = FakeNvda(silent)
    prompts = []

    def ask(prompt):
        prompts.append(prompt)
        return "s" if "Braille" in prompt else out.heard

    monkeypatch.setattr(wc, "ask", ask)
    monkeypatch.setattr(wc, "nvda_version", lambda: "unknown")
    assert wc.check_speech({"nvda": out, "versions": {}})[0] == expected
    # the number must never be on screen, where NVDA would read it anyway
    assert not out.heard or all(out.heard not in p for p in prompts)
