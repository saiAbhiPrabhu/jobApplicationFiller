"""Settings from config.toml. Defaults come from the adapters; API keys are never stored here."""

import re
import tomllib
from decimal import Decimal

from pydantic import Field as PField, ValidationError, model_validator
from typing import Literal

from app.schemas import Strict


class ConfigError(ValueError):
    """Message names the setting, never its value."""


class TimeLimits(Strict):
    field_fill_s: int = PField(5, gt=0)
    advance_s: int = PField(30, gt=0)
    upload_s: int = PField(30, gt=0)
    submit_confirm_s: int = PField(30, gt=0)
    model_call_s: int = PField(20, gt=0)
    model_retries: int = PField(1, ge=0, le=3)
    settle_ms: int = PField(500, gt=0)
    max_pages: int = PField(30, gt=0)


class Hotkeys(Strict):
    pause: str = "Ctrl+Alt+Shift+P"
    repeat: str = "Ctrl+Alt+Shift+R"
    done: str = "Ctrl+Alt+Shift+D"
    switch: str = "Ctrl+Alt+Shift+W"
    stop: str = "Ctrl+Alt+Shift+S"
    talk: str = "Ctrl+Alt+Shift+T"


class Config(Strict):
    provider: str = ""  # empty means the default adapter; filled in below
    model: str = ""
    price_in: Decimal | None = PField(None, ge=0)  # USD per million tokens
    price_out: Decimal | None = PField(None, ge=0)
    confidence: float = PField(0.85, ge=0, le=1)
    spending_cap: Decimal = PField(Decimal("0.50"), ge=0)
    time_limits: TimeLimits = TimeLimits()
    hotkeys: Hotkeys = Hotkeys()
    drafting: bool = False
    verbosity: Literal["brief", "normal", "detailed"] = "normal"
    proof_retention_days: int | None = PField(None, gt=0)  # None: until the user deletes it

    @model_validator(mode="before")
    @classmethod
    def _adapter_defaults(cls, data):
        from app.models.registry import adapter_class, default_provider

        if not isinstance(data, dict):
            return data
        data = dict(data)
        data["provider"] = data.get("provider") or default_provider()
        try:
            adapter = adapter_class(data["provider"])
        except (ValueError, TypeError) as e:
            raise ValueError(f"provider: {e}") from None
        for key, default in (("model", adapter.DEFAULT_MODEL), ("price_in", adapter.DEFAULT_PRICE_IN),
                             ("price_out", adapter.DEFAULT_PRICE_OUT)):
            if data.get(key) in (None, ""):
                data[key] = default
        return data


_KEY_NAME = re.compile(r"api.?key|secret|token|passw|credential", re.I)
_KEY_VALUE = re.compile(r"AIza[\w-]{20,}|sk-[\w-]{16,}|[A-Za-z0-9_\-]{32,}")


def _check_no_secrets(node, path=""):
    if isinstance(node, dict):
        for k, v in node.items():
            here = f"{path}.{k}" if path else str(k)
            if _KEY_NAME.search(str(k)):
                raise ConfigError(f"Setting '{here}' looks like an API key. Keys are never kept in the config file.")
            _check_no_secrets(v, here)
    elif isinstance(node, str) and _KEY_VALUE.search(node):
        raise ConfigError(f"Setting '{path}' holds something that looks like an API key. Keys are never kept in the config file.")


def load_config(path) -> Config:
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        data = {}
    except tomllib.TOMLDecodeError:
        raise ConfigError("The config file is not valid TOML.") from None
    _check_no_secrets(data)
    try:
        return Config.model_validate(data)
    except ValidationError as e:
        err = e.errors(include_input=False, include_url=False, include_context=False)[0]
        where = ".".join(str(p) for p in err["loc"])
        raise ConfigError(f"Setting '{where}': {err['msg']}" if where else f"Config: {err['msg']}") from None
