"""Database drivers: one small module per engine behind one interface (see ``base``).

A driver's packages are imported only when a connection of its engine is used,
so a missing or broken driver never takes the others (or the plugin) down.
"""
from __future__ import annotations

import importlib
from typing import Dict

from .base import DatabaseError, Driver, Result, Session, Target

_MODULES: Dict[str, str] = {"postgres": "postgres", "mysql": "mysql", "clickhouse": "clickhouse"}
_DRIVERS: Dict[str, Driver] = {}


def get(engine: str) -> Driver:
    """The driver for ``engine`` (``postgres``, ``mysql``, ``clickhouse``)."""
    if engine not in _DRIVERS:
        if engine not in _MODULES:
            raise DatabaseError(f"no driver for the engine {engine!r}", "driver")
        module = importlib.import_module(f".{_MODULES[engine]}", __name__)
        _DRIVERS[engine] = module.DRIVER
    return _DRIVERS[engine]


__all__ = ["get", "DatabaseError", "Driver", "Result", "Session", "Target"]
