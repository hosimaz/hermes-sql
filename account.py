"""Which database connections the active Hermes profile has, and its settings.

Every Hermes profile has its own list of named connections, read only through
Hermes:

* **Settings** live in the profile's ``config.yaml`` under
  ``plugins.entries.sql.settings``. ``plugin.yaml`` declares them as
  ``config_schema``. The plugin reads them with ``ctx.get_config``, which
  resolves the profile being served on every call, also on a gateway that serves
  several profiles. ``connections`` is a list of named connections::

      connections:
        - name: orders
          engine: postgres            # postgres | mysql (also MariaDB) | clickhouse
          host: db.example.com
          port: 5432                  # optional: the engine's usual port
          database: shop
          user: agent_orders_ro
          password: env:SQL_ORDERS_PASSWORD   # a reference, never the password itself
          tls: "on"                   # verify | on | off
          access: full                # full (default) | write | read
          description: Orders replica, refreshed nightly

  It is a list, not a mapping, because Hermes merges a mapping that a plugin
  writes into the one on disk, so an entry could never be removed or have a key
  dropped; a list is replaced as a whole. A hand-written mapping of name to
  connection is still read.

* **Passwords** are never in the settings. ``password`` is a reference that a
  credential provider resolves at connect time (see ``credentials``):
  ``env:SQL_…`` is a secret of this profile (its ``.env``, or any secret source
  Hermes is configured with), ``passbolt:<record>`` is fetched from this
  profile's Passbolt account. Left out, it is ``env:SQL_<NAME>_PASSWORD``.

Set them with ``hermes -p <profile> sql add``. A profile with no connection is
"not configured".
"""
from __future__ import annotations

import ipaddress
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

PLUGIN_ID = "sql"
ENGINES = ("postgres", "mysql", "clickhouse")
_ENGINE_ALIASES = {"postgresql": "postgres", "pg": "postgres", "mariadb": "mysql", "ch": "clickhouse"}
ACCESS = ("full", "write", "read")
TLS = ("verify", "on", "off")
DEFAULT_PORTS = {"postgres": 5432, "mysql": 3306}
ENV_PREFIX = "SQL_"
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_ENV_RE = re.compile(r"^SQL_[A-Z0-9_]{1,80}$")
_TRUE = ("1", "true", "yes", "on")

# Mirrors plugin.yaml's config_schema (a test keeps the two identical).
SETTINGS: Dict[str, Dict[str, Any]] = {
    "connections": {"type": "list", "default": [], "label": "Connections",
                    "description": "Named database connections of this agent, each {name, engine, host, port, "
                                   "database, user, password (a reference such as env:SQL_ORDERS_PASSWORD or "
                                   "passbolt:<record>), tls, ca_file, access, description}. `hermes sql add` "
                                   "writes one."},
    "max_rows": {"type": "int", "default": 20000, "label": "Max rows",
                 "description": "Most rows of a result returned to the agent at once."},
    "max_chars": {"type": "int", "default": 2000000, "label": "Max characters",
                  "description": "Most characters of a result returned to the agent at once."},
    "export_rows": {"type": "int", "default": 100000, "label": "Max export rows",
                    "description": "Most rows `hermes sql query … --out FILE` writes to a file."},
    "timeout": {"type": "int", "default": 1200, "label": "Timeout (seconds)",
                "description": "Seconds a statement may run before the database stops it."},
    "audit_log": {"type": "bool", "default": True, "label": "Audit log",
                  "description": "Log every statement the agent runs in the profile's plugin-data folder."},
}


class ConfigError(Exception):
    """The profile's settings are missing or invalid. Safe to show."""


# --------------------------------------------------------------------------- #
# Hermes routes (bound in register(); replaceable in tests)
# --------------------------------------------------------------------------- #
_CTX: Any = None


def bind(ctx: Any) -> None:
    """Remember the plugin context, whose ``get_config`` reads this plugin's settings."""
    global _CTX
    _CTX = ctx


def _get_config(key: str) -> Any:
    getter = getattr(_CTX, "get_config", None)
    if not callable(getter):
        return None
    try:
        return getter(key, default=None)
    except Exception:  # pragma: no cover - defensive
        logger.debug("sql: could not read setting %s", key, exc_info=True)
        return None


_OWN_SCOPES: Dict[str, Any] = {}
_OWN_SCOPE_TTL = 60.0  # seconds; a secret source can change without ``.env`` changing


def _routed_scope(secret_scope) -> Optional[Any]:
    """The scope Hermes bound, when it belongs to a profile OTHER than the process's own; else None.

    Hermes builds a routed profile's scope from that profile's files alone, so it is the answer. The
    scope it binds for the process's own (launch) profile on a gateway serving several profiles also
    carries the launch environment, so that profile's files are read directly instead. A Hermes that
    cannot say whose scope it is keeps the scope as the answer.
    """
    scope = secret_scope.current_secret_scope()
    if scope is None:
        return None
    try:
        import hermes_constants
        stamped = secret_scope.current_secret_scope_home()
        if not stamped:
            return None
        if Path(stamped).resolve() == Path(hermes_constants.get_process_hermes_home()).resolve():
            return None
    except Exception:
        pass
    return scope


def _own_scope(secret_scope, home: Path) -> Any:
    """``home``'s own secrets (``.env``, secret sources, managed values), built by Hermes and kept for a
    short time, or until its ``.env`` changes, so a tool call does not rebuild it for every read."""
    import time
    try:
        stat = (home / ".env").stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        stamp = (-1, -1)
    now = time.monotonic()
    cached = _OWN_SCOPES.get(str(home))
    if cached is not None and cached[0] == stamp and now - cached[1] < _OWN_SCOPE_TTL:
        return cached[2]
    scope = secret_scope.build_profile_secret_scope(home)
    _OWN_SCOPES[str(home)] = (stamp, now, scope)
    return scope


def profile_home() -> Optional[Path]:
    """The home folder of the profile being served, or None when the call belongs to no profile
    (an unscoped call on a gateway serving several profiles) or Hermes is not there."""
    try:
        from agent import secret_scope
        import hermes_constants
    except Exception:  # not running inside Hermes
        return None
    try:
        if secret_scope.is_multiplex_active():
            home = hermes_constants.get_hermes_home_override()
            return Path(home) if home else None
        return Path(hermes_constants.get_hermes_home())
    except Exception:  # pragma: no cover - defensive
        return None


def get_secret(name: str) -> Optional[str]:
    """The active profile's OWN secret, through Hermes: its ``.env``, secret sources and managed values.

    Never the process environment. Hermes' ``get_secret`` falls back to ``os.environ`` for the profile a
    process serves as its own, so ``hermes -p echo sql …`` run from a shell holding someone else's
    ``SQL_ORDERS_PASSWORD`` would connect as that user. A profile must never act as another account, so
    the plugin reads the profile's secret mapping itself: the scope Hermes installed for a routed
    profile, or, with none installed (a single-profile process such as ``hermes sql`` in a terminal), a
    fresh build of the profile's own scope.

    On a gateway serving several profiles, a call with no scope installed belongs to no profile: like
    Hermes' own ``get_secret`` (which raises there), it gets nothing, unless a profile home is explicitly
    bound to the current context.
    """
    try:
        from agent import secret_scope
    except Exception:  # not running inside Hermes
        return None
    try:
        scope = _routed_scope(secret_scope)
        if scope is None:
            home = profile_home()
            if home is None:
                return None  # no profile to speak for: never the gateway's default profile
            scope = _own_scope(secret_scope, home)
        value = scope.get(name)
    except Exception:  # pragma: no cover - defensive: no secret is better than a wrong one
        logger.debug("sql: could not read the profile's secrets", exc_info=True)
        return None
    value = None if value is None else str(value).strip()
    return value or None


def profile_name() -> str:
    try:
        return str(getattr(_CTX, "profile_name", "") or "default")
    except Exception:  # pragma: no cover - defensive
        return "default"


def data_dir() -> Optional[Path]:
    """This plugin's data folder in the active profile (survives updates and removal)."""
    try:
        from plugins.plugin_storage import plugin_data_dir
    except Exception:
        return None
    try:
        return Path(plugin_data_dir(PLUGIN_ID))
    except Exception:  # pragma: no cover - defensive
        logger.debug("sql: no plugin data dir", exc_info=True)
        return None


# --------------------------------------------------------------------------- #
# Connections
# --------------------------------------------------------------------------- #
def default_env(name: str) -> str:
    """The secret a connection's password is read from when its settings name none."""
    return ENV_PREFIX + re.sub(r"[^A-Z0-9]", "_", name.upper()) + "_PASSWORD"


def valid_env(name: str) -> bool:
    return bool(_ENV_RE.match(name))


def is_local(host: str) -> bool:
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def named(raw: Any) -> Dict[str, Dict[str, Any]]:
    """The ``connections`` setting as name -> settings, without the name: from the list the plugin
    writes, or from a hand-written mapping. Entries that are not mappings, or have no name, are left out;
    of two with the same name the later one counts."""
    if isinstance(raw, dict):
        items = [(name, spec) for name, spec in raw.items()]
    elif isinstance(raw, (list, tuple)):
        items = [(spec.get("name"), spec) for spec in raw if isinstance(spec, dict)]
    else:
        items = []
    out: Dict[str, Dict[str, Any]] = {}
    for name, spec in items:
        if _text(name) and isinstance(spec, dict):
            out[_text(name)] = {k: v for k, v in spec.items() if k != "name"}
    return out


@dataclass
class Connection:
    """One named connection, as the profile's settings describe it. Holds no password."""
    name: str
    raw: Dict[str, Any] = field(default_factory=dict)

    def _get(self, key: str) -> str:
        return _text(self.raw.get(key))

    @property
    def engine(self) -> str:
        engine = self._get("engine").lower()
        return _ENGINE_ALIASES.get(engine, engine)

    @property
    def host(self) -> str:
        return self._get("host")

    @property
    def tls(self) -> str:
        """``verify`` (encrypted, certificate checked), ``on`` (encrypted, certificate not checked) or
        ``off``. Not set: ``off`` for this machine, ``on`` for any other host."""
        value = self.raw.get("tls")
        if isinstance(value, bool):  # YAML reads a bare on/off as a boolean
            return "on" if value else "off"
        value = _text(value).lower()
        if value in ("true", "yes", "require", "required"):
            return "on"
        if value in ("false", "no", "disable", "disabled"):
            return "off"
        return value or ("off" if is_local(self.host) else "on")

    @property
    def port(self) -> int:
        try:
            return int(self.raw.get("port") or 0) or self.default_port
        except (TypeError, ValueError):
            return 0

    @property
    def default_port(self) -> int:
        if self.engine == "clickhouse":
            return 8123 if self.tls == "off" else 8443
        return DEFAULT_PORTS.get(self.engine, 0)

    @property
    def database(self) -> str:
        return self._get("database")

    @property
    def user(self) -> str:
        return self._get("user")

    @property
    def password_ref(self) -> str:
        return self._get("password") or "env:" + default_env(self.name)

    @property
    def ca_file(self) -> Optional[str]:
        value = self._get("ca_file")
        return os.path.expanduser(value) if value else None

    @property
    def access(self) -> str:
        """``full`` (the default: whatever the database user may do), ``write`` (rows, not the schema) or
        ``read`` (read only, enforced by the database)."""
        value = self._get("access").lower()
        return {"": "full", "admin": "full", "all": "full", "readonly": "read", "read-only": "read",
                "read_only": "read"}.get(value, value)

    @property
    def description(self) -> str:
        return self._get("description")[:300]

    def env_names(self) -> List[str]:
        """Secret names this connection reads (kept out of the agent's shell)."""
        return [ref[4:].strip() for ref in (self.password_ref, self.user) if ref.lower().startswith("env:")]

    def summary(self) -> Dict[str, Any]:
        out = {"name": self.name, "engine": self.engine, "host": self.host, "port": self.port,
               "database": self.database, "access": self.access, "tls": self.tls}
        if self.description:
            out["description"] = self.description
        return out

    def validate(self) -> None:
        where = f"connection '{self.name}'"
        if not _NAME_RE.match(self.name):
            raise ConfigError(f"{where}: a connection name is lowercase letters, digits, '-' and '_' (at most 40)")
        if self.engine not in ENGINES:
            raise ConfigError(f"{where}: engine must be one of {', '.join(ENGINES)} (mysql also serves MariaDB), "
                              f"got {self._get('engine')!r}")
        if not self.host or "/" in self.host or "@" in self.host or " " in self.host:
            raise ConfigError(f"{where}: host must be a host name or an IP address, got {self.host!r}")
        if not 0 < self.port < 65536:
            raise ConfigError(f"{where}: port must be a number between 1 and 65535")
        if not self.user:
            raise ConfigError(f"{where}: user is required (give the agent a database user of its own)")
        if self.access not in ACCESS:
            raise ConfigError(f"{where}: access must be one of {', '.join(ACCESS)}, got {self.access!r}")
        if self.tls not in TLS:
            raise ConfigError(f"{where}: tls must be one of {', '.join(TLS)}, got {self.tls!r}")
        ca = self.ca_file
        if ca and not os.path.isabs(ca):
            raise ConfigError(f"{where}: ca_file must be an absolute path, got {ca!r}")
        if self.engine != "clickhouse" and not self.database:
            raise ConfigError(f"{where}: database is required")
        scheme = self.password_ref.partition(":")[0].lower()
        if ":" not in self.password_ref or scheme not in _providers():
            raise ConfigError(
                f"{where}: password must be a reference, not the password itself: "
                f"env:{default_env(self.name)} (a secret of this profile) or passbolt:<record id or name>")


def _providers() -> List[str]:
    from . import credentials
    return list(credentials.PROVIDERS)


@dataclass
class Account:
    profile: str
    values: Dict[str, Any] = field(default_factory=dict)
    secret: Callable[[str], Optional[str]] = field(default=lambda name: get_secret(name))

    def _int(self, key: str, lo: int, hi: int) -> int:
        default = int(SETTINGS[key]["default"])
        try:
            number = int(self.values.get(key, default))
        except (TypeError, ValueError):
            return default
        return max(lo, min(hi, number))

    @property
    def max_rows(self) -> int:
        return self._int("max_rows", 1, 10_000_000)

    @property
    def max_chars(self) -> int:
        return self._int("max_chars", 2_000, 1_000_000_000)

    @property
    def export_rows(self) -> int:
        return self._int("export_rows", 1, 100_000_000)

    @property
    def timeout(self) -> int:
        return self._int("timeout", 1, 86400)

    @property
    def audit_path(self) -> Optional[Path]:
        value = self.values.get("audit_log", True)
        on = value if isinstance(value, bool) else str(value).strip().lower() in _TRUE
        if not on:
            return None
        folder = data_dir()
        return folder / "audit.log" if folder is not None else None

    def connections(self) -> List[Connection]:
        return [Connection(name, spec) for name, spec in sorted(named(self.values.get("connections")).items())]

    def connection(self, name: str) -> Connection:
        """The named connection, validated. ``name`` may be left out when the profile has only one."""
        conns = self.connections()
        wanted = _text(name).lower()
        if not wanted:
            if len(conns) == 1:
                conns[0].validate()
                return conns[0]
            raise ConfigError("connection is required: " + ", ".join(c.name for c in conns))
        for conn in conns:
            if conn.name.lower() == wanted:
                conn.validate()
                return conn
        raise ConfigError(f"this agent has no connection named {name!r}. It has: "
                          + (", ".join(c.name for c in conns) or "none"))



def resolve() -> Optional[Account]:
    """The active profile's account, or None when this profile has no connection."""
    values = {key: _get_config(key) for key in SETTINGS}
    values = {k: v for k, v in values.items() if v is not None}
    if not named(values.get("connections")):
        return None
    acct = Account(profile_name(), values)
    try:  # keep the passwords this profile names out of the agent's shell
        from . import env_scrub
        env_scrub.add(n for c in acct.connections() for n in c.env_names() if valid_env(n))
    except Exception:  # pragma: no cover - defensive
        pass
    return acct


def require() -> Account:
    acct = resolve()
    if acct is None:
        raise ConfigError(not_configured_message())
    return acct


def not_configured_message() -> str:
    return (f"No database connection is configured for the Hermes profile '{profile_name()}'. Run "
            f"`hermes sql add` in that profile (or set plugins.entries.sql.settings.connections).")
