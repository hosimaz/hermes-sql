"""Keep database passwords out of the agent's shell (best effort).

Hermes strips its own provider and platform secrets from every process the
agent spawns, but has no public way for a standalone plugin to add its own. In
a single-profile process Hermes loads the profile's ``.env`` into its
environment, so without this every terminal command would see
``SQL_ORDERS_PASSWORD``. The agent does not need it there: the tools connect
in-process, and ``hermes sql …`` reads it through Hermes.

The names are not fixed: each connection names its own secret (always starting
with ``SQL_``). ``add`` puts the names a profile's connections use into the sets
Hermes consults at spawn time (``_HERMES_PROVIDER_ENV_BLOCKLIST`` for terminal
and script children, ``_ALWAYS_STRIP_KEYS`` / ``_ALWAYS_STRIP_FOLDED`` for every
spawn, including sub-agents that inherit credentials) in whichever module layout
this Hermes has. It runs whenever the plugin reads a profile's connections, and
once at start for every ``SQL_…_PASSWORD`` already in the environment. Anything
unexpected is a silent no-op, never an import failure; ``covered()`` reports
whether it took effect, and ``sql_status`` warns when it did not (for example
when the plugin runs in a separate plugin host process, ``plugins.isolation:
host``, where it cannot reach the agent's spawn code).

Defence in depth, not isolation: the shell runs as the same OS user and can read
the profile's files.
"""
from __future__ import annotations

import importlib
import logging
import os
import re
import sys
import threading
from typing import Iterable, Optional, Set

logger = logging.getLogger(__name__)

_MODULES = ("tools.environments.local_env_policy", "tools.environments.local")
_SETS = ("_HERMES_PROVIDER_ENV_BLOCKLIST", "_ALWAYS_STRIP_KEYS", "_ALWAYS_STRIP_FOLDED")
_HOST_PROCESS_ENV = "HERMES_PLUGIN_HOST_PROCESS"
_NAME_RE = re.compile(r"^SQL_[A-Z0-9_]{1,80}$")
_AMBIENT_RE = re.compile(r"^SQL_[A-Z0-9_]{1,70}_PASSWORD$")
# Process-wide off switch, set in the gateway's environment (e.g. a systemd drop-in). The sets
# changed here are global to the process: on a gateway serving several profiles, scrubbing also
# hides these names from the profile that started the gateway. Turn it off where that profile's
# own tools still read them from the environment.
SWITCH_ENV = "HERMES_PLUGINS_SHELL_SCRUB"
_NAMES: Set[str] = set()
_LOCK = threading.Lock()
_COVERED: Optional[bool] = None
_REASON = ""


def switched_off() -> bool:
    return os.environ.get(SWITCH_ENV, "").strip().lower() in ("off", "0", "false", "no")


def names() -> frozenset:
    return frozenset(_NAMES)


def add(new: Iterable[str]) -> bool:
    """Also strip these secret names (only names starting with ``SQL_`` are taken). True when covered."""
    fresh = {n for n in new if isinstance(n, str) and _NAME_RE.match(n)} - _NAMES
    if not fresh and _COVERED is not None:
        return bool(_COVERED)
    with _LOCK:
        _NAMES.update(fresh)
        return install()


def install() -> bool:
    """Extend Hermes' spawn-time scrub sets with the names known so far. Idempotent. True when covered."""
    global _COVERED, _REASON
    if switched_off():
        _COVERED, _REASON = False, f"turned off for this Hermes process ({SWITCH_ENV}=off)"
        return False
    if os.environ.get(_HOST_PROCESS_ENV):
        _COVERED = False  # a plugin host is not the process that spawns the agent's commands
        _REASON = "the plugin runs in a separate plugin host (plugins.isolation: host)"
        return False
    wanted = frozenset(_NAMES)
    covered = False
    for module_name in _MODULES:
        module = sys.modules.get(module_name)
        if module is None:
            try:
                module = importlib.import_module(module_name)
            except Exception:
                continue
        for attr in _SETS:
            current = getattr(module, attr, None)
            if not isinstance(current, (frozenset, set)):
                continue
            if not wanted <= current:
                setattr(module, attr, frozenset(current) | wanted)
            covered = True
    _COVERED = covered
    _REASON = "" if covered else "this Hermes version has no spawn-time list to extend"
    return covered


def reason() -> str:
    """Why the secrets are not hidden ("" when they are)."""
    return _REASON


def covered() -> Optional[bool]:
    """True when the names are stripped from spawned commands, False when they could not be, None outside Hermes."""
    if _COVERED is False and "tools" not in sys.modules and not os.environ.get(_HOST_PROCESS_ENV) \
            and not switched_off():
        return None  # not running inside Hermes (tests, imports)
    return _COVERED


try:
    add(name for name in os.environ if _AMBIENT_RE.match(name))
    install()
except Exception:  # pragma: no cover - defensive
    logger.debug("sql: could not extend the shell env scrub", exc_info=True)
