"""Saved sign-ins and the Windows lock watcher, with fake encryption and a fake Windows API."""

import ctypes

import pytest

from app import signins, storage, winlock

SECRET = "000-12-3456"


@pytest.fixture(autouse=True)
def data(tmp_path, monkeypatch):
    monkeypatch.setenv("ACCESSIBLEAPPLY_DATA", str(tmp_path))
    monkeypatch.setattr(storage.sys, "platform", "linux")
    monkeypatch.setattr(storage, "protect", lambda b: b[::-1])
    monkeypatch.setattr(storage, "unprotect", lambda b: b[::-1])
    return tmp_path


def cookie(domain, value="session-abc", name="sid"):
    return {"name": name, "value": value, "domain": domain, "path": "/", "expires": -1,
            "httpOnly": True, "secure": True, "sameSite": "Lax"}


STATE = {"cookies": [cookie("jobs.example.com"), cookie(".jobs.example.com", name="b"),
                     cookie(".example.com", name="parent"), cookie("evil.example.net", name="other"),
                     cookie("jobs.example.com", SECRET, "typed")],
         "origins": [{"origin": "https://jobs.example.com",
                      "localStorage": [{"name": "draft", "value": "something typed"}]}]}


def test_round_trip_keeps_only_this_hosts_cookies(data):
    assert signins.save("jobs.example.com", STATE)
    loaded = signins.load("jobs.example.com")
    assert [c["name"] for c in loaded["cookies"]] == ["sid", "b"]
    assert loaded["origins"] == []
    [file] = (data / "signins").iterdir()
    plain = file.read_bytes()[::-1]
    assert b"something typed" not in plain and SECRET.encode() not in plain and b"evil" not in plain


def test_wrong_domain_is_refused_even_with_a_copied_file(data):
    signins.save("jobs.example.com", STATE)
    assert signins.load("example.com") is None
    [file] = (data / "signins").iterdir()
    file.rename(signins._path("other.example.org"))
    assert signins.load("other.example.org") is None


@pytest.mark.parametrize("junk", [b"junk", b"[1]"[::-1], b'{"domain": "jobs.example.com"}'[::-1]])
def test_damaged_file_means_signing_in_again(junk):
    signins.save("jobs.example.com", STATE)
    path = signins._path("jobs.example.com")
    path.write_bytes(junk)
    assert signins.load("jobs.example.com") is None and not path.exists()


def test_nothing_to_keep_writes_nothing_and_forget_removes(data):
    assert not signins.save("nowhere.example.com", STATE)
    assert not (data / "signins").exists()
    signins.save("jobs.example.com", STATE)
    storage.forget_sign_ins()
    assert signins.load("jobs.example.com") is None


def test_no_real_encryption_means_nothing_is_saved(monkeypatch, data):
    monkeypatch.undo()
    monkeypatch.setenv("ACCESSIBLEAPPLY_DATA", str(data))
    monkeypatch.setattr(storage.sys, "platform", "linux")
    with pytest.raises(storage.StorageError):
        signins.save("jobs.example.com", STATE)
    assert not (data / "signins").exists()


# ----- Windows lock

class Fn:
    def __init__(self, call):
        self.call, self.seen = call, []

    def __call__(self, *args):
        self.seen.append(args)
        return self.call(*args)


class Api:
    def __init__(self, hooked=1234, registered=1):
        self.SetWindowLongPtrW = Fn(lambda *a: hooked)
        self.CallWindowProcW = Fn(lambda *a: 0)
        self.WTSRegisterSessionNotification = Fn(lambda *a: registered)
        self.WTSUnRegisterSessionNotification = Fn(lambda *a: 1)


class Calls:
    def __init__(self):
        self.seen = []

    def lock(self):
        self.seen.append("lock")

    def unlock(self):
        self.seen.append("unlock")


def test_lock_and_unlock_messages_reach_commands():
    api, commands = Api(), Calls()
    assert winlock.watch(99, commands, api, api)
    assert api.WTSRegisterSessionNotification.seen == [(99, 0)]
    proc = winlock._hooks[99]
    assert api.SetWindowLongPtrW.seen[0][1] == -4
    assert ctypes.cast(proc, ctypes.c_void_p).value == api.SetWindowLongPtrW.seen[0][2].value
    for message, wparam in ((0x02B1, 7), (0x02B1, 8), (0x02B1, 5), (0x0100, 7)):
        proc(99, message, wparam, 0)
    assert commands.seen == ["lock", "unlock"]
    assert len(api.CallWindowProcW.seen) == 4  # every message still reaches the window
    assert api.CallWindowProcW.argtypes and api.WTSRegisterSessionNotification.restype
    proc(99, 0x0082, 0, 0)  # the window is destroyed
    assert api.WTSUnRegisterSessionNotification.seen == [(99,)]
    assert api.SetWindowLongPtrW.seen[-1] == (99, -4, 1234)


@pytest.mark.parametrize("api", [Api(hooked=0), Api(registered=0)])
def test_failure_to_watch_is_reported(api):
    assert not winlock.watch(98, Calls(), api, api)


def test_does_nothing_off_windows(monkeypatch):
    monkeypatch.setattr(winlock.sys, "platform", "darwin")
    assert winlock.watch(1, Calls())
