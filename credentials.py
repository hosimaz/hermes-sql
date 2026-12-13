"""Credential providers: where a connection's password comes from.

A connection's settings never hold a password. They hold a reference,
``<provider>:<what>``, that a provider turns into the value when the plugin
connects:

``env:SQL_ORDERS_PASSWORD``
    A secret of this Hermes profile: its ``.env``, or whatever secret source
    Hermes is configured with (a vault, an OS keystore, a secret-source plugin).
    Read through Hermes, never from the process environment. The name must start
    with ``SQL_`` so the plugin can keep it out of the agent's shell.

``passbolt:<record id or exact name>``
    A record of this profile's own Passbolt account, fetched with
    ``hermes passbolt get`` (the Passbolt plugin, which must be installed and set
    up for the profile). ``passbolt:<record>#username`` reads the record's
    username, so ``user`` can come from the same record. The value is kept in
    memory for a few minutes and fetched again when the database refuses it, so
    a rotated password is picked up without a restart.

``user`` may be a reference too; anything else there is the user name itself.

Adding a provider: write ``def fetch(what: str, ctx: Lookup) -> str`` that
returns the value or raises ``CredentialError`` with a message that is safe to
show, and put it in ``PROVIDERS``. A provider must not read ``.env`` or key
files itself and must never put a value in an error, a log line or a command
line.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

from . import account

PASSBOLT_TIMEOUT = 150
CACHE_SECONDS = 600.0
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_PASSBOLT_FIELDS = ("password", "username")
# Passed to `hermes passbolt` so proxies and custom trust stores keep working. Nothing else is.
_PASSTHROUGH = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "TMPDIR", "TZ",
                "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "NO_PROXY", "no_proxy",
                "SSL_CERT_FILE", "SSL_CERT_DIR")
_CACHE: Dict[Tuple[str, str], Tuple[float, str]] = {}
_CACHE_LOCK = threading.Lock()


class CredentialError(Exception):
    """A credential could not be read. The message is safe to show (it never holds a value)."""


@dataclass
class Lookup:
    """What a provider may use: the profile being served and its own secrets."""
    profile: str
    secret: Callable[[str], Optional[str]]
    home: Optional[Path] = None


# --------------------------------------------------------------------------- #
# providers
# --------------------------------------------------------------------------- #
def from_env(what: str, ctx: Lookup) -> str:
    name = what.strip()
    if not account.valid_env(name):
        raise CredentialError(f"the secret name {name!r} must start with {account.ENV_PREFIX} and use only capital "
                              "letters, digits and '_' (for example env:SQL_ORDERS_PASSWORD)")
    value = ctx.secret(name)
    if not value:
        raise CredentialError(f"the Hermes profile '{ctx.profile}' has no secret named {name}: set it in that "
                              "profile's .env (`hermes sql add` does) or in its secret source")
    return value


def hermes_command() -> str:
    """The absolute path of ``hermes`` when it can be found (a gateway started by systemd has no
    ``hermes`` on PATH), else ``hermes`` itself."""
    override = os.environ.get("HERMES_SQL_HERMES_BIN", "").strip()
    if override:
        return override
    found = shutil.which("hermes")
    if found:
        return found
    import sys
    beside = Path(sys.executable).parent / "hermes"
    return str(beside) if beside.is_file() else "hermes"


def from_passbolt(what: str, ctx: Lookup) -> str:
    record, _, field = what.strip().partition("#")
    record, field = record.strip(), (field.strip().lower() or "password")
    if not record:
        raise CredentialError("passbolt: needs a record id or its exact name (passbolt:<record>)")
    if field not in _PASSBOLT_FIELDS:
        raise CredentialError(f"passbolt:<record>#{field} is not supported; use #username or nothing (the password)")
    if ctx.home is None:
        raise CredentialError("Passbolt can be used only inside Hermes, for a known profile")
    key = (str(ctx.home), f"{record}#{field}")
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached and time.monotonic() - cached[0] < CACHE_SECONDS:
            return cached[1]
    env = {k: os.environ[k] for k in _PASSTHROUGH if k in os.environ}
    env["HERMES_HOME"] = str(ctx.home)  # the profile being served, whatever profile started this process
    argv = [hermes_command(), "passbolt", "get", "--id" if _UUID_RE.match(record) else "--name", record,
            "--field", field]
    try:
        proc = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=PASSBOLT_TIMEOUT,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise CredentialError(f"`hermes passbolt get` timed out after {PASSBOLT_TIMEOUT}s") from None
    except OSError as exc:
        raise CredentialError(f"could not run `hermes passbolt get` ({exc.strerror or exc}); is Hermes on PATH? "
                              "(set HERMES_SQL_HERMES_BIN to its full path)") from None
    value = (proc.stdout or "").strip("\r\n")
    if proc.returncode != 0 or not value:
        detail = " ".join((proc.stderr or "").split())[:300] or f"exit status {proc.returncode}"
        if value:
            detail = detail.replace(value, "***")
        raise CredentialError(
            f"could not read the Passbolt record {record!r} as the Hermes profile '{ctx.profile}': {detail}. The "
            "Passbolt plugin must be installed and set up for this profile, and the record shared with its user.")
    with _CACHE_LOCK:
        _CACHE[key] = (time.monotonic(), value)
    return value


PROVIDERS: Dict[str, Callable[[str, Lookup], str]] = {"env": from_env, "passbolt": from_passbolt}


# --------------------------------------------------------------------------- #
# resolving
# --------------------------------------------------------------------------- #
def is_reference(value: str) -> bool:
    scheme, sep, _ = value.partition(":")
    return bool(sep) and scheme.lower() in PROVIDERS


def fetch(reference: str, ctx: Lookup) -> str:
    scheme, _, what = reference.partition(":")
    provider = PROVIDERS.get(scheme.lower())
    if provider is None:
        raise CredentialError(f"unknown credential provider {scheme!r}; known: {', '.join(PROVIDERS)}")
    return provider(what, ctx)


def forget(reference: Optional[str] = None, ctx: Optional[Lookup] = None) -> None:
    """Drop a cached value (the database refused it), or all of them."""
    with _CACHE_LOCK:
        if reference is None or ctx is None:
            _CACHE.clear()
            return
        scheme, _, what = reference.partition(":")
        if scheme.lower() == "passbolt":
            record, _, field = what.strip().partition("#")
            _CACHE.pop((str(ctx.home), f"{record.strip()}#{field.strip().lower() or 'password'}"), None)


def cached(reference: str) -> bool:
    """Whether this kind of reference is cached (so a refused login is worth one fresh try)."""
    return reference.partition(":")[0].lower() == "passbolt"


def user_and_password(conn: "account.Connection", ctx: Lookup) -> Tuple[str, str]:
    user = fetch(conn.user, ctx) if is_reference(conn.user) else conn.user
    return user, fetch(conn.password_ref, ctx)
