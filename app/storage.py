"""Private files: DPAPI encryption, atomic writes, and the submission record."""

import ctypes
import json
import os
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


class StorageError(Exception):
    pass


def data_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        if not base:
            raise StorageError("LOCALAPPDATA is not set.")
        return Path(base) / "AccessibleApply"
    # shortcut: no real encryption off Windows, so a folder must be named on purpose.
    base = os.environ.get("ACCESSIBLEAPPLY_DATA")
    if not base:
        raise StorageError("Set ACCESSIBLEAPPLY_DATA to a folder; private files are only supported on Windows.")
    return Path(base)


def _dpapi(data: bytes, encrypt: bool) -> bytes:
    if sys.platform != "win32":
        raise StorageError("Encryption is only available on Windows.")
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    fn = crypt32.CryptProtectData if encrypt else crypt32.CryptUnprotectData
    fn.restype = wintypes.BOOL
    fn.argtypes = [
        ctypes.POINTER(Blob), ctypes.c_void_p if encrypt else ctypes.POINTER(wintypes.LPWSTR),
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob),
    ]
    kernel32.LocalFree.restype = ctypes.c_void_p
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    buf = ctypes.create_string_buffer(data, len(data))
    src = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = Blob()
    CRYPTPROTECT_UI_FORBIDDEN = 0x1  # flags 0x4 (LocalMachine) is never used
    if not fn(ctypes.byref(src), None, None, None, None, CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out)):
        raise StorageError("Windows could not encrypt or decrypt the file.")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))


def protect(data: bytes) -> bytes:
    return _dpapi(data, True)


def unprotect(data: bytes) -> bytes:
    return _dpapi(data, False)


def atomic_write(path, data: bytes) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def save_encrypted(path, data: bytes) -> None:
    atomic_write(path, protect(data))


def load_encrypted(path) -> bytes:
    try:
        raw = Path(path).read_bytes()
    except OSError as e:
        raise StorageError("I can't read that private file.") from e
    return unprotect(raw)


_TRACKING = {"gh_src", "gclid", "fbclid", "msclkid", "mc_cid", "mc_eid", "lever-source", "lever-origin", "source", "src", "ref"}


def _norm_url(url: str) -> str:
    p = urlsplit(url.strip())
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
         if not k.lower().startswith("utm_") and k.lower() not in _TRACKING]
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), urlencode(sorted(q)), ""))


class SubmissionLog:
    """Only url, company, title, time and status are kept."""

    def __init__(self, path):
        self.path = Path(path)

    def _load(self) -> dict:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not all(
                isinstance(r, dict) and r.get("status") in ("submit_pressed", "submitted")
                for r in data.values()
            ):
                raise ValueError
            return data
        except (OSError, ValueError) as e:  # a bad file must never read as "no earlier submission"
            raise StorageError("The record of earlier submissions is damaged.") from e

    def _save(self, data: dict) -> None:
        atomic_write(self.path, json.dumps(data, indent=1).encode("utf-8"))

    def find(self, url: str) -> dict | None:
        return self._load().get(_norm_url(url))

    def mark_pressed(self, url: str, company: str, title: str) -> dict | None:
        """Returns the record this one replaces, for undo_press."""
        data = self._load()
        earlier = data.get(_norm_url(url))
        data[_norm_url(url)] = {
            "url": url, "company": company, "title": title,
            "time": datetime.now(timezone.utc).isoformat(), "status": "submit_pressed",
        }
        self._save(data)
        return earlier

    def undo_press(self, url: str, earlier: dict | None) -> None:
        """Only for a press the site clearly rejected, or that just opened another step."""
        data = self._load()
        data.pop(_norm_url(url), None)
        if earlier:
            data[_norm_url(url)] = earlier
        self._save(data)

    def mark_submitted(self, url: str) -> None:
        data = self._load()
        key = _norm_url(url)
        if key not in data:
            raise StorageError("No earlier press of Submit is recorded for this job.")
        data[key].update(status="submitted", time=datetime.now(timezone.utc).isoformat())
        self._save(data)


def delete_all_data() -> None:
    d = data_dir()
    if d.is_symlink():
        d.unlink()
    elif d.exists():
        shutil.rmtree(d)


def forget_sign_ins() -> None:
    d = data_dir() / "signins"
    if d.is_dir() and not d.is_symlink():
        for f in d.iterdir():
            if f.is_file() or f.is_symlink():
                f.unlink()
