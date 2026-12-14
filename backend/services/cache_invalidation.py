"""Lightweight, cycle-free cache invalidation hook registry for CookMate."""

from __future__ import annotations

import inspect
import logging
from threading import RLock
from typing import Any, Callable

logger = logging.getLogger(__name__)

CacheHook = Callable[..., Any]

_HOOKS_LOCK = RLock()
_HOOKS: dict[str, CacheHook] = {}


def register_cache_invalidation_hook(
    name_or_hook: str | CacheHook,
    hook: CacheHook | None = None,
) -> str:
    """Register a named or anonymous cache invalidation callback.

    Supports both ``register_cache_invalidation_hook("search", fn)`` and
    ``register_cache_invalidation_hook(fn)``.
    """
    if callable(name_or_hook) and hook is None:
        callback = name_or_hook
        name = f"{getattr(callback, '__module__', '')}.{getattr(callback, '__qualname__', repr(callback))}"
    elif isinstance(name_or_hook, str) and callable(hook):
        name = name_or_hook.strip()
        callback = hook
        if not name:
            raise ValueError("Hook name must be a non-empty string.")
    else:
        raise TypeError("Expected (callback) or (name, callback).")

    with _HOOKS_LOCK:
        _HOOKS[name] = callback
    return name


def unregister_cache_invalidation_hook(name: str) -> bool:
    """Remove a registered cache invalidation hook by name."""
    with _HOOKS_LOCK:
        return _HOOKS.pop(name, None) is not None


def list_cache_invalidation_hooks() -> list[str]:
    """Return registered cache invalidation hook names."""
    with _HOOKS_LOCK:
        return list(_HOOKS.keys())


def _invoke_hook(callback: CacheHook, recipe_id: int | None) -> Any:
    try:
        sig = inspect.signature(callback)
        params = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.VAR_POSITIONAL)
        ]
        accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if params or accepts_kwargs:
            return callback(recipe_id)
        return callback()
    except (TypeError, ValueError):
        try:
            return callback(recipe_id)
        except TypeError:
            return callback()


def invalidate_recipe_caches(recipe_id: int | None = None) -> dict[str, Any]:
    """Trigger all registered cache invalidation hooks safely without raising."""
    with _HOOKS_LOCK:
        snapshot = list(_HOOKS.items())

    executed: list[str] = []
    errors: dict[str, str] = {}
    for name, callback in snapshot:
        try:
            _invoke_hook(callback, recipe_id)
            executed.append(name)
        except Exception as exc:
            logger.warning("[CACHE] Hook %s failed during invalidation (%s)", name, type(exc).__name__)
            errors[name] = type(exc).__name__

    return {
        "ok": len(errors) == 0,
        "recipe_id": recipe_id,
        "executed": executed,
        "errors": errors,
    }
