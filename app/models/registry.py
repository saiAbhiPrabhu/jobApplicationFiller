"""Finds adapters by scanning this folder, so no other file needs to name a provider."""

import importlib
import pkgutil

import app.models as _pkg


def _classes():
    for m in pkgutil.iter_modules(_pkg.__path__):
        cls = getattr(importlib.import_module(f"app.models.{m.name}"), "ADAPTER", None)
        if cls is not None:
            yield cls


def adapter_class(provider: str):
    for cls in _classes():
        if cls.name == provider:
            return cls
    raise ValueError(f"unknown model provider (available: {', '.join(sorted(c.name for c in _classes()))})")


def default_provider() -> str:
    """The adapter marked IS_DEFAULT; a real provider, never the stub."""
    return next(c.name for c in _classes() if getattr(c, "IS_DEFAULT", False))


def get_adapter(config):
    return adapter_class(config.provider)(config)
