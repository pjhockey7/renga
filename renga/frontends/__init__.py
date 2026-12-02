"""Front-end registry. Same lazy pattern as providers."""

from __future__ import annotations

from typing import Callable

from .base import Frontend, NotebookView, digest

_FACTORIES: dict[str, Callable[..., Frontend]] = {}


def register(name: str, factory: Callable[..., Frontend]) -> None:
    _FACTORIES[name] = factory


def available() -> list[str]:
    return sorted(_FACTORIES)


def build(name: str, **kw) -> Frontend:
    if name not in _FACTORIES:
        raise KeyError(f"unknown frontend {name!r}; have {available()}")
    return _FACTORIES[name](**kw)


def _register_builtins() -> None:
    def _files(**kw) -> Frontend:
        from .files import FilesFrontend

        return FilesFrontend()

    def _nvim(**kw) -> Frontend:
        from .nvim import NvimFrontend

        return NvimFrontend(socket=kw.get("socket"))

    register("files", _files)
    register("nvim", _nvim)


_register_builtins()

__all__ = [
    "Frontend",
    "NotebookView",
    "available",
    "build",
    "digest",
    "register",
]
