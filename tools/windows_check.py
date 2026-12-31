"""Stage 1 Windows and NVDA check. Run on 64-bit Windows 10 22H2 with NVDA.

    python tools/windows_check.py --nvda-dll path\\to\\nvdaControllerClient.dll [--only name]

Plain console output, built to be read by NVDA: short lines, no tables, no colour.
Windows-only imports are lazy so this module imports on any system.
"""

import argparse
import base64
import importlib.util
import random
import struct
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

PASS, FAIL, SKIP = "pass", "fail", "skipped"
RESULT_FILE = "windows_check_result.txt"
PAGE_TITLE = "Windows check page"
PAGE = f"<title>{PAGE_TITLE}</title><body style='background:#fff'><h1>{PAGE_TITLE}</h1><p>Hello.</p></body>"
HOTKEYS = "PRDWST"  # Ctrl+Alt+Shift+<key>, from the spec


class StopRun(Exception):
    """Raised by a check when the requirements say to stop everything."""


def ask(prompt):
    try:
        return input(prompt + " ").strip().lower()
    except EOFError:
        return ""


def yes(prompt):
    return ask(prompt + " Type y then Enter for yes, n then Enter for no.").startswith("y")


# ---------- Windows plumbing (lazy) ----------

_u32 = None


def user32():
    global _u32
    if _u32 is None:
        import ctypes
        from ctypes import wintypes as w

        class MSG(ctypes.Structure):
            _fields_ = [("hwnd", w.HWND), ("message", w.UINT), ("wParam", w.WPARAM),
                        ("lParam", w.LPARAM), ("time", w.DWORD), ("pt", w.POINT)]

        u = ctypes.WinDLL("user32", use_last_error=True)
        u.MSG = MSG
        for name, res, args in [
            ("GetForegroundWindow", w.HWND, []),
            ("SetForegroundWindow", w.BOOL, [w.HWND]),
            ("GetWindowTextW", ctypes.c_int, [w.HWND, w.LPWSTR, ctypes.c_int]),
            ("RegisterHotKey", w.BOOL, [w.HWND, ctypes.c_int, w.UINT, w.UINT]),
            ("UnregisterHotKey", w.BOOL, [w.HWND, ctypes.c_int]),
            ("PeekMessageW", w.BOOL, [ctypes.POINTER(MSG), w.HWND, w.UINT, w.UINT, w.UINT]),
            ("OpenInputDesktop", ctypes.c_void_p, [w.DWORD, w.BOOL, w.DWORD]),
            ("CloseDesktop", w.BOOL, [ctypes.c_void_p]),
        ]:
            fn = getattr(u, name)
            fn.restype, fn.argtypes = res, args
        _u32 = u
    return _u32


def foreground():
    return user32().GetForegroundWindow()


def window_text(hwnd):
    import ctypes
    buf = ctypes.create_unicode_buffer(256)
    user32().GetWindowTextW(hwnd, buf, 256)
    return buf.value


def input_desktop_open():
    """False while the session is locked: the input desktop cannot be opened."""
    u = user32()
    h = u.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_SWITCHDESKTOP
    if h:
        u.CloseDesktop(h)
    return bool(h)


def real_platform():
    import platform
    v = sys.getwindowsversion()
    return {"system": platform.system(), "build": v.build, "machine": platform.machine(),
            "py_bits": struct.calcsize("P") * 8, "py_version": sys.version_info[:2]}


def nvda_version():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\NVDA") as k:
            return str(winreg.QueryValueEx(k, "DisplayVersion")[0])
    except OSError:
        return "unknown"


def nvda(ctx):
    if "nvda" not in ctx:
        if not ctx.get("dll"):
            raise RuntimeError("Give the library with --nvda-dll")
        from app.announcer import NvdaOutput
        ctx["nvda"] = NvdaOutput(ctx["dll"])
    return ctx["nvda"]


def ensure_browser(ctx):
    """Open a visible Chromium, then Chrome, then Edge. Kept open for later checks."""
    if "page" in ctx:
        return
    from playwright.sync_api import sync_playwright
    import importlib.metadata
    pw = sync_playwright().start()
    ctx["close"].append(pw.stop)
    errors = []
    for label, opts in [("bundled Chromium", {}), ("Chrome", {"channel": "chrome"}), ("Edge", {"channel": "msedge"})]:
        try:
            browser = pw.chromium.launch(headless=False, **opts)
        except Exception as e:
            errors.append(f"{label}: {type(e).__name__}")
            continue
        ctx["close"].append(browser.close)
        ctx["page"] = browser.new_context().new_page()
        ctx["page"].set_content(PAGE)
        ctx["versions"]["playwright"] = importlib.metadata.version("playwright")
        ctx["versions"]["browser"] = f"{label} {browser.version}"
        ctx["browser_errors"] = errors
        return
    raise RuntimeError("No browser started. " + "; ".join(errors))


# ---------- checks: each takes ctx and returns (status, one-line reason) ----------

def check_windows(ctx):
    p = ctx["platform"]()
    ctx["versions"]["windows_build"] = str(p["build"])
    if p["system"] != "Windows" or p["build"] != 19045 or p["machine"] not in ("AMD64", "x86_64"):
        raise StopRun(f"This is not 64-bit Windows 10 22H2, build 19045. It is build {p['build']}.")
    if p["py_bits"] != 64 or tuple(p["py_version"]) != (3, 12):
        return FAIL, f"Python must be 64-bit 3.12. This is {p['py_bits']}-bit {p['py_version'][0]}.{p['py_version'][1]}."
    return PASS, "64-bit Windows 10 build 19045 and 64-bit Python 3.12."


def check_speech(ctx):
    out = nvda(ctx)
    if not out.is_running():
        return FAIL, "NVDA is not running. Start NVDA and run this again."
    ctx["versions"]["nvda"] = nvda_version()
    # The number is never printed: NVDA reads the console too, which would hide a dead connection.
    for name, speak in (("Plain", out.speak), ("Urgent", out.speak_urgent)):
        code = str(random.randint(100, 999))
        speak("The number is " + " ".join(code))
        if ask(f"{name} speech test. Type the 3 digit number you heard, then Enter. If you heard none, just press Enter.") != code:
            return FAIL, f"{name} speech was not heard correctly."
    out.braille("Braille test")
    b = ask("Braille test sent. Type y if braille showed it, n if not, s if you have no braille display.")
    if b not in ("y", "s"):
        return FAIL, "Braille did not show the message."
    return PASS, "Speech and urgent speech heard." + (" Braille not tried." if b == "s" else " Braille shown.")


def check_speaking(ctx):
    out = nvda(ctx)
    print("Do not press any key for about 20 seconds.")
    end = time.monotonic() + 10
    while time.monotonic() < end and out.is_speaking():  # let NVDA finish reading the console
        time.sleep(0.1)
    out.speak("This is a long test message. " + "It keeps NVDA talking for a while. " * 4 + "That is the end.")
    end = time.monotonic() + 3
    while time.monotonic() < end and not out.is_speaking():
        time.sleep(0.05)
    if not out.is_speaking():
        return FAIL, "isSpeaking never became true."
    end = time.monotonic() + 30
    while time.monotonic() < end and out.is_speaking():
        time.sleep(0.1)
    return (FAIL, "isSpeaking stayed true for 30 seconds.") if out.is_speaking() else (PASS, "True while speaking, false afterwards.")


def check_dpapi(ctx):
    from app.storage import protect, unprotect
    data = b"windows check sample 12345"
    blob = protect(data)
    if data in blob:
        return FAIL, "The protected bytes contain the original."
    if unprotect(blob) != data:
        return FAIL, "Unprotect did not give back the same bytes."
    return PASS, "Round trip works and the original is hidden."


def check_hotkeys(ctx):
    import ctypes
    u = user32()
    mods = 0x1 | 0x2 | 0x4 | 0x4000  # Alt, Ctrl, Shift, no repeat
    done, bad = [], []
    try:
        for i, key in enumerate(HOTKEYS, 1):
            if u.RegisterHotKey(None, i, mods, ord(key)):
                done.append(i)
            else:
                bad.append(f"{key} (error {ctypes.get_last_error()})")
        if bad:
            print("These could not be registered: " + ", ".join(bad) + ".")
        if not done:
            return FAIL, "No hotkey could be registered."
        print("Press Control, Alt, Shift and any of " + ", ".join(HOTKEYS[i - 1] for i in done) + " together. You have 20 seconds.")
        msg, end, seen = u.MSG(), time.monotonic() + 20, False
        while time.monotonic() < end and not seen:
            seen = bool(u.PeekMessageW(ctypes.byref(msg), None, 0x312, 0x312, 1))  # WM_HOTKEY, PM_REMOVE
            time.sleep(0.02)
    finally:
        for i in done:
            u.UnregisterHotKey(None, i)
    if not seen:
        return FAIL, "No hotkey press was detected."
    if bad:
        return FAIL, f"A press was detected, but {len(bad)} could not be registered: {', '.join(bad)}."
    return PASS, "All six registered and a press was detected."


def check_playwright(ctx):
    ensure_browser(ctx)
    which = ctx["versions"]["browser"]
    print(f"Started {which}.")
    if not yes(f"The browser window is open. Switch to it with Alt Tab, press H in browse mode, then come back. Did NVDA read the heading {PAGE_TITLE}?"):
        return FAIL, "NVDA did not read the heading."
    return PASS, f"{which} works and NVDA read the heading."


def check_window_switch(ctx):
    ensure_browser(ctx)
    ctx["page"].bring_to_front()
    time.sleep(0.7)
    if PAGE_TITLE not in window_text(foreground()):
        return FAIL, "The browser did not come to the front."
    if not user32().SetForegroundWindow(ctx["console"]):
        return FAIL, "Windows refused to bring the console forward."
    time.sleep(0.7)
    if foreground() != ctx["console"]:
        return FAIL, "The console is not in front after the switch."
    return PASS, "Browser forward, then console forward, both confirmed."


def check_lock(ctx):
    if not input_desktop_open():
        return FAIL, "Reported locked while the session is open."
    seen, stop = [False], threading.Event()

    def poll():
        while not stop.is_set():
            if not input_desktop_open():
                seen[0] = True
            time.sleep(0.2)

    t = threading.Thread(target=poll, daemon=True)
    t.start()
    try:
        ask("Press Windows plus L to lock. Sign in again, come back to this window, then press Enter.")
    finally:
        stop.set()
        t.join()
    return (PASS, "The lock was seen.") if seen[0] else (FAIL, "The lock was not seen.")


def check_recognition(ctx):
    for mod in ("sounddevice", "faster_whisper"):
        if importlib.util.find_spec(mod) is None:
            return SKIP, "Install with: pip install sounddevice faster-whisper"
    import sounddevice as sd
    from faster_whisper import WhisperModel
    print("Loading the speech model. Models download on first use.")
    model = WhisperModel("tiny.en", device="cpu", compute_type="int8")
    ask("Press Enter, then say a short sentence for 3 seconds.")
    audio = sd.rec(3 * 16000, samplerate=16000, channels=1, dtype="float32")  # memory only
    sd.wait()
    start = time.monotonic()
    segments, _ = model.transcribe(audio[:, 0], language="en")
    text = " ".join(s.text.strip() for s in segments)
    took = time.monotonic() - start
    print(f"Heard: {text or 'nothing'}")
    print(f"Time taken: {took:.1f} seconds.")
    if not text or not yes("Is that what you said?"):
        return FAIL, "The words were not recognised correctly."
    return (PASS if took < 2 else FAIL), f"Recognition took {took:.1f} seconds, the limit is 2."


_IS_BLACK = """async b64 => {
  const img = new Image(); img.src = "data:image/png;base64," + b64; await img.decode();
  const c = document.createElement("canvas"); c.width = img.width; c.height = img.height;
  const g = c.getContext("2d"); g.drawImage(img, 0, 0);
  return g.getImageData(0, 0, c.width, c.height).data.every((v, i) => i % 4 === 3 || v < 16);
}"""


def is_black(page, png):
    return page.evaluate(_IS_BLACK, base64.b64encode(png).decode())


def check_screen_curtain(ctx):
    ensure_browser(ctx)
    if not yes("Turn Screen Curtain on in NVDA settings, in the Vision category. Did NVDA accept the change?"):
        return SKIP, "Screen Curtain was not turned on."
    shot = ctx["page"].screenshot()
    print("You can turn Screen Curtain off again now.")
    return (FAIL, "The screenshot is black.") if is_black(ctx["page"], shot) else (PASS, "The screenshot is not black.")


CHECKS = [
    ("windows", check_windows), ("speech", check_speech), ("speaking", check_speaking),
    ("dpapi", check_dpapi), ("hotkeys", check_hotkeys), ("playwright", check_playwright),
    ("window_switch", check_window_switch), ("lock", check_lock),
    ("recognition", check_recognition), ("screen_curtain", check_screen_curtain),
]


# ---------- runner ----------

def run_checks(checks, ctx, only=None, say=print):
    """Run in order. A crash is a fail for that check only; StopRun ends the run."""
    results = []
    chosen = [c for c in checks if only is None or c[0] == only]
    for n, (name, fn) in enumerate(chosen, 1):
        say(f"Check {n} of {len(chosen)}, {name}.")
        try:
            status, reason = fn(ctx)
        except StopRun as e:
            results.append((name, FAIL, str(e)))
            say(f"Fail. {e} The requirements say to stop, so I am stopping here.")
            break
        except Exception as e:  # any crash is a fail for this check only
            status, reason = FAIL, f"Crashed with {type(e).__name__}: {e}"
        results.append((name, status, reason))
        say(f"{status.capitalize()}. {reason}")
    return results


def exit_code(results):
    return 1 if any(r[1] == FAIL for r in results) else 0


def summary(results):
    counts = {s: sum(r[1] == s for r in results) for s in (PASS, FAIL, SKIP)}
    lines = [f"Summary. {counts[PASS]} passed, {counts[FAIL]} failed, {counts[SKIP]} skipped."]
    lines += [f"Failed: {name}." for name, s, _ in results if s == FAIL]
    return lines


def write_result(path, results, versions):
    """Names, results and versions only. No reasons, speech, paths or machine names."""
    lines = [f"{k}: {versions.get(k, 'unknown')}" for k in ("windows_build", "nvda", "playwright", "browser")]
    lines += [f"{name}: {status}" for name, status, _ in results]
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")


def main(argv=None, platform=None):
    ap = argparse.ArgumentParser(description="Windows and NVDA check")
    ap.add_argument("--nvda-dll", dest="dll", help="path to nvdaControllerClient.dll (64-bit)")
    ap.add_argument("--only", choices=[n for n, _ in CHECKS], help="run one check")
    args = ap.parse_args(argv)
    if (platform or sys.platform) != "win32":
        print("This check needs Windows 10. Run it on the Windows PC.")
        return 2
    ctx = {"dll": args.dll, "platform": real_platform, "versions": {}, "close": []}
    ctx["console"] = foreground()  # the window the user ran this from
    try:
        results = run_checks(CHECKS, ctx, args.only)
    finally:
        for close in reversed(ctx["close"]):
            try:
                close()
            except Exception:
                pass
    for line in summary(results):
        print(line)
    write_result(RESULT_FILE, results, ctx["versions"])
    print(f"Results saved to {RESULT_FILE}.")
    return exit_code(results)


if __name__ == "__main__":
    sys.exit(main())
