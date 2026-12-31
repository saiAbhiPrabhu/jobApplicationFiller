import os

import pytest

from app import storage
from app.storage import StorageError, SubmissionLog, atomic_write


@pytest.fixture
def fake_crypto(monkeypatch):
    monkeypatch.setattr(storage, "protect", lambda b: b[::-1])
    monkeypatch.setattr(storage, "unprotect", lambda b: b[::-1])


def test_data_dir_needs_env_off_windows(monkeypatch, tmp_path):
    monkeypatch.setattr(storage.sys, "platform", "linux")
    monkeypatch.delenv("ACCESSIBLEAPPLY_DATA", raising=False)
    with pytest.raises(StorageError):
        storage.data_dir()
    monkeypatch.setenv("ACCESSIBLEAPPLY_DATA", str(tmp_path))
    assert storage.data_dir() == tmp_path


def test_protect_refuses_off_windows(monkeypatch):
    monkeypatch.setattr(storage.sys, "platform", "linux")
    with pytest.raises(StorageError):
        storage.protect(b"x")


def test_atomic_write_replaces_and_cleans_up_on_failure(tmp_path, monkeypatch):
    p = tmp_path / "f.bin"
    atomic_write(p, b"old")
    atomic_write(p, b"new")
    assert p.read_bytes() == b"new"

    def boom(*a):
        raise OSError("disk")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        atomic_write(p, b"newer")
    assert p.read_bytes() == b"new"
    assert os.listdir(tmp_path) == ["f.bin"]


def test_encrypted_roundtrip_not_plain(tmp_path, fake_crypto):
    p = tmp_path / "a" / "p.bin"
    storage.save_encrypted(p, b"hello")
    assert p.read_bytes() != b"hello"
    assert storage.load_encrypted(p) == b"hello"


def test_load_missing_file(tmp_path, fake_crypto):
    with pytest.raises(StorageError):
        storage.load_encrypted(tmp_path / "nope")


def test_log_press_then_submit(tmp_path):
    log = SubmissionLog(tmp_path / "log.json")
    assert log.find("https://jobs.example.com/1") is None
    log.mark_pressed("https://jobs.example.com/1", "Example", "Intern")
    assert SubmissionLog(tmp_path / "log.json").find("https://jobs.example.com/1")["status"] == "submit_pressed"
    log.mark_submitted("https://jobs.example.com/1")
    assert log.find("https://jobs.example.com/1")["status"] == "submitted"


def test_log_url_matching(tmp_path):
    log = SubmissionLog(tmp_path / "log.json")
    log.mark_pressed("https://Jobs.Example.com/a/?utm_source=x&gh_src=y#apply", "E", "T")
    assert log.find("https://jobs.example.com/a")
    assert log.find("https://jobs.example.com/a?utm_medium=z")


def test_log_keeps_job_identifying_query(tmp_path):
    log = SubmissionLog(tmp_path / "log.json")
    log.mark_pressed("https://jobs.example.com/view?gh_jid=111&utm_source=x", "E", "T")
    assert log.find("https://jobs.example.com/view?gh_jid=111")
    assert log.find("https://jobs.example.com/view?gh_jid=222") is None


def test_log_corrupt_file_raises(tmp_path):
    p = tmp_path / "log.json"
    for bad in ("{not json", "[]", '{"x": {"status": "weird"}}'):
        p.write_text(bad)
        log = SubmissionLog(p)
        with pytest.raises(StorageError):
            log.find("https://jobs.example.com/1")
        with pytest.raises(StorageError):
            log.mark_pressed("https://jobs.example.com/1", "E", "T")
        assert p.read_text() == bad


def test_mark_submitted_unknown(tmp_path):
    with pytest.raises(StorageError):
        SubmissionLog(tmp_path / "l.json").mark_submitted("https://jobs.example.com/1")


def test_delete_all_and_forget_sign_ins(tmp_path, monkeypatch):
    d = tmp_path / "data"
    (d / "signins").mkdir(parents=True)
    (d / "signins" / "a.bin").write_bytes(b"1")
    (d / "profile.bin").write_bytes(b"2")
    outside = tmp_path / "keep.txt"
    outside.write_text("k")
    monkeypatch.setattr(storage, "data_dir", lambda: d)
    storage.forget_sign_ins()
    assert not (d / "signins" / "a.bin").exists() and (d / "profile.bin").exists()
    storage.delete_all_data()
    assert not d.exists() and outside.exists()
    storage.delete_all_data()  # nothing there is fine
