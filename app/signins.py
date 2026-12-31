"""Saved site sign-ins: cookies only, encrypted, one file per exact host.

localStorage and sessionStorage are never kept: sites store half-typed form values there.
"""

import hashlib
import json

from app import storage
from app.user_profile import InputError, reject_forbidden


def _path(domain: str):
    return storage.data_dir() / "signins" / (hashlib.sha256(domain.encode()).hexdigest() + ".bin")


def _typed(value: str) -> bool:
    """A cookie that looks like it holds a private number is never kept."""
    try:
        reject_forbidden(value)
    except InputError:
        return True
    return False


def _only(domain: str, cookies) -> list[dict]:
    return [c for c in cookies if c["domain"].lstrip(".").lower() == domain and not _typed(c["value"])]


def save(domain: str, state: dict) -> bool:
    """state: context.storage_state(). Call only after the user's yes. False: nothing to keep."""
    domain = domain.lower()
    cookies = _only(domain, state.get("cookies", []))
    if not cookies:
        return False
    storage.save_encrypted(_path(domain), json.dumps({"domain": domain, "cookies": cookies}).encode())
    return True


def load(domain: str) -> dict | None:
    """A storage_state for new_context, or None: sign in again. A damaged file is removed."""
    domain = domain.lower()
    path = _path(domain)
    if not path.is_file():
        return None
    try:
        data = json.loads(storage.load_encrypted(path))
        if data["domain"] != domain:
            raise ValueError
        return {"cookies": _only(domain, data["cookies"]), "origins": []}
    except (storage.StorageError, ValueError, KeyError, TypeError, AttributeError):
        path.unlink(missing_ok=True)
        return None
