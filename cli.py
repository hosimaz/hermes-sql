"""``hermes sql …``: this profile's database connections, from a shell.

For the operator (``add``, ``remove``, ``status``) and for the agent's terminal
and the coding sub-agents it starts (Claude Code, Codex, …), which need real
schemas and sample rows while they write code. It runs inside Hermes, so the
connections are those of the profile it runs under (``hermes -p <profile> sql
…``, or the profile whose terminal runs it), read the same way the tools read
them. A password never appears on a command line, in output or in errors:
``add`` asks for it hidden, or takes it on stdin. ``--out`` writes a full result
to a file instead of the screen.

Exit codes: 0 ok · 1 database or credential error · 2 usage · 4 not allowed by
this agent's settings or rules · 5 not configured · 6 the statement failed (fix
the SQL).
"""
from __future__ import annotations

import argparse
import getpass
import json
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import account, credentials
from .credentials import CredentialError
from .drivers import DatabaseError
from .ops import SQL, VERSION, PolicyError

EXIT_ERROR, EXIT_USAGE, EXIT_POLICY, EXIT_CONFIG, EXIT_QUERY = 1, 2, 4, 5, 6
PLUGIN_DIR = Path(__file__).resolve().parent
SUBAGENT_SKILL_DIR = PLUGIN_DIR / "subagent-skills" / "sql"
SUBAGENT_SKILL_NAME = "sql-data"
_MARKER = "source: hermes-sql"


def _emit(data: Any) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n")


def _sql(a: argparse.Namespace) -> str:
    if a.query:
        return a.query
    if a.file:
        return sys.stdin.read() if a.file == "-" else Path(a.file).expanduser().read_text(encoding="utf-8")
    raise PolicyError("give the SQL with --query or --file ('-' = stdin)")


def _statement_args(s: argparse.ArgumentParser) -> None:
    s.add_argument("connection", nargs="?", default="", help="connection name (optional when there is only one)")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--query", help="the SQL")
    g.add_argument("--file", help="a file with the SQL ('-' = stdin)")


def build_parser(p: Optional[argparse.ArgumentParser] = None) -> argparse.ArgumentParser:
    """The ``hermes sql`` command tree (on ``p``, or a standalone parser for tests)."""
    p = p or argparse.ArgumentParser(prog="hermes sql")
    p.description = ("Database connections of this Hermes profile (PostgreSQL, MySQL / MariaDB, ClickHouse). Use "
                     "`hermes -p <profile> sql …` for another profile.")
    p.epilog = "Exit codes: 0 ok, 1 error, 2 usage, 4 not allowed, 5 not configured, 6 the statement failed."
    sub = p.add_subparsers(dest="sql_command")

    s = sub.add_parser("add", help="add or change a connection (asks for what is not given)")
    s.add_argument("name", nargs="?", default="", help="connection name, e.g. orders")
    s.add_argument("--engine", choices=list(account.ENGINES))
    s.add_argument("--host")
    s.add_argument("--port", type=int)
    s.add_argument("--database")
    s.add_argument("--user", help="the database user (or a reference such as passbolt:<record>#username)")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--password-from", metavar="REFERENCE",
                   help="where the password is: env:SQL_<NAME>_PASSWORD or passbolt:<record id or name>")
    g.add_argument("--password-stdin", action="store_true",
                   help="read the password from stdin and store it as this profile's secret")
    s.add_argument("--tls", choices=list(account.TLS))
    s.add_argument("--ca-file")
    s.add_argument("--access", choices=list(account.ACCESS))
    s.add_argument("--description")
    s.add_argument("--no-test", action="store_true", help="do not try the login afterwards")
    s = sub.add_parser("remove", help="remove a connection (its stored secret stays in the profile's .env)")
    s.add_argument("name")
    s = sub.add_parser("install-subagent-skill", help="copy the sub-agent skill for Claude Code / Codex")
    s.add_argument("--dest", action="append", help="skills folder (repeatable; default ~/.claude/skills)")
    s.add_argument("--force", action="store_true", help="replace a sql-data skill this plugin did not install")
    s = sub.add_parser("status", help="connections, limits and warnings; tests each login")
    s.add_argument("--offline", action="store_true", help="check the configuration only")
    s.add_argument("--json", action="store_true")
    sub.add_parser("version")

    s = sub.add_parser("schema", help="tables of a connection; --table for columns and keys")
    s.add_argument("connection", nargs="?", default="")
    s.add_argument("--table", default="", help="a table name, schema.table, or part of a name")
    s = sub.add_parser("query", help="run one read-only statement")
    _statement_args(s)
    s.add_argument("--max-rows", type=int)
    s.add_argument("--out", help="write the full result to this file instead (up to export_rows rows)")
    s.add_argument("--format", choices=["csv", "json"], default="csv")
    s = sub.add_parser("execute", help="run one changing statement (connections with access write or admin)")
    _statement_args(s)
    return p


def run_args(args: argparse.Namespace) -> int:
    cmd = getattr(args, "sql_command", None) or "status"
    if cmd == "version":
        print(VERSION)
        return 0
    if cmd == "add":
        return cmd_add(args)
    if cmd == "remove":
        return cmd_remove(args.name)
    if cmd == "install-subagent-skill":
        dests = [Path(d) for d in (args.dest or [str(Path.home() / ".claude" / "skills")])]
        return cmd_install_subagent_skill(dests, force=args.force)
    try:
        return _dispatch(SQL(account.require(), via="cli"), cmd, args)
    except account.ConfigError as exc:
        print(f"hermes sql: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    except PolicyError as exc:
        print(f"hermes sql: not allowed: {exc}", file=sys.stderr)
        return EXIT_POLICY
    except CredentialError as exc:
        print(f"hermes sql: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except DatabaseError as exc:
        print(f"hermes sql: {exc}", file=sys.stderr)
        return EXIT_QUERY if exc.kind == "query" else EXIT_ERROR
    except OSError as exc:
        print(f"hermes sql: {exc}", file=sys.stderr)
        return EXIT_ERROR


def run(argv: Optional[List[str]] = None) -> int:
    """Parse and run (tests)."""
    return run_args(build_parser().parse_args(argv))


def handle(args: argparse.Namespace) -> None:
    """``hermes sql`` entry point. Hermes ignores a command's return value, so exit with it."""
    rc = run_args(args)
    if rc:
        sys.exit(rc)


def _dispatch(s: SQL, cmd: str, a: argparse.Namespace) -> int:
    if cmd == "status":
        st = s.status(None if getattr(a, "offline", False) else ["*"])
        if getattr(a, "json", False):
            _emit(st)
        else:
            _print_status(st)
        return EXIT_ERROR if any(str(c.get("login", "")).startswith("FAILED") or c.get("problem")
                                 for c in st["connections"]) else 0
    if cmd == "schema":
        _emit(s.schema(a.connection, a.table))
    elif cmd == "query":
        if a.out:
            _emit(s.export(a.connection, _sql(a), Path(a.out), a.format))
        else:
            _emit(s.query(a.connection, _sql(a), a.max_rows))
    elif cmd == "execute":
        _emit(s.execute(a.connection, _sql(a)))
    else:  # pragma: no cover - argparse rejects unknown commands
        return EXIT_USAGE
    return 0


def _print_status(st: Dict[str, Any]) -> None:
    print(f"{'profile:':16} {st['profile']}")
    for c in st["connections"]:
        print(f"\n{c['name']}  ({c['engine']})")
        for key in ("host", "port", "database", "access", "tls", "password", "description", "server", "login",
                    "problem"):
            if c.get(key) not in (None, ""):
                print(f"  {key + ':':14} {c[key]}")
    print()
    for key in ("max_rows", "timeout_seconds", "audit_log", "plugin_version"):
        print(f"{key + ':':16} {st[key]}")
    if st["warnings"]:
        print("warnings:")
        for w in st["warnings"]:
            print(f"  - {w}")


# --------------------------------------------------------------------------- #
# add / remove
# --------------------------------------------------------------------------- #
def _save_secret(name: str, value: str) -> bool:
    """Store a secret in the active profile's .env with Hermes' own writer."""
    try:
        from hermes_cli.config import save_env_value
    except Exception:
        return False
    try:
        save_env_value(name, value)
        return True
    except Exception as exc:
        print(f"could not save {name}: {exc}", file=sys.stderr)
        return False


def _ask(prompt: str, default: str = "") -> str:
    answer = input(f"{prompt}{f' [{default}]' if default else ''}: ").strip()
    return answer or default


def _connections(ctx: Any) -> Dict[str, Any]:
    return account.named(ctx.get_config("connections", default=None))


def _save_connections(ctx: Any, conns: Dict[str, Any]) -> None:
    """Write the whole list. A list replaces the one on disk; Hermes would merge a mapping into the old
    one, and a removed connection, or a key dropped from one, would come back."""
    ctx.set_config("connections", [{"name": name, **spec} for name, spec in conns.items()])


def cmd_add(a: argparse.Namespace) -> int:
    ctx = account._CTX
    if ctx is None or not callable(getattr(ctx, "set_config", None)):
        print("hermes sql add must run inside Hermes (`hermes [-p <profile>] sql add`).", file=sys.stderr)
        return EXIT_CONFIG
    interactive = sys.stdin.isatty() and not a.password_stdin
    conns = _connections(ctx)
    name = (a.name or "").strip().lower()
    if not name and interactive:
        print(f"A database connection for the Hermes profile '{account.profile_name()}'.")
        print("Give the agent a database user of its own that may do only what the agent should (for reading: "
              "SELECT on the tables it needs).\n")
        name = _ask("Connection name (e.g. orders)").lower()
    old = dict(conns.get(name) or {}) if isinstance(conns.get(name), dict) else {}

    def value(flag: Any, key: str, prompt: str, default: str = "") -> str:
        if flag not in (None, ""):
            return str(flag)
        current = str(old.get(key) or default)
        return _ask(prompt, current) if interactive else current

    spec: Dict[str, Any] = dict(old)
    spec["engine"] = value(a.engine, "engine", "Engine (postgres, mysql [also MariaDB], clickhouse)")
    spec["host"] = value(a.host, "host", "Host")
    probe = account.Connection(name, {"engine": spec["engine"], "host": spec["host"],
                                      "tls": a.tls or old.get("tls") or ""})
    spec["tls"] = value(a.tls, "tls", "TLS (verify = encrypted and certificate checked, on = encrypted, off)",
                        probe.tls)
    probe.raw["tls"] = spec["tls"]
    port = value(a.port, "port", "Port", str(probe.default_port or ""))
    spec["port"] = int(port) if port.isdigit() else port
    spec["database"] = value(a.database, "database", "Database")
    spec["user"] = value(a.user, "user", "User")
    if a.ca_file:
        spec["ca_file"] = a.ca_file
    spec["access"] = value(a.access, "access", "Access (read, write = may change rows, admin = also the schema)",
                           "read")
    description = value(a.description, "description", "Description for the agent (what is in this database)")
    if description:
        spec["description"] = description

    env_name = account.default_env(name)
    secret: Optional[str] = None
    if a.password_from:
        spec["password"] = a.password_from
    elif a.password_stdin:
        secret = sys.stdin.readline().rstrip("\r\n")
        spec["password"] = f"env:{env_name}"
    elif interactive:
        how = _ask("Password from Passbolt or typed here? (passbolt/type)",
                   "passbolt" if str(old.get("password", "")).startswith("passbolt:") else "type").lower()
        if how.startswith("p"):
            before = str(old.get("password", ""))
            record = _ask("Passbolt record (id, or its exact name)",
                          before[9:] if before.startswith("passbolt:") else "")
            spec["password"] = f"passbolt:{record}"
        else:
            secret = getpass.getpass("Password (hidden; empty keeps the stored one): ")
            spec["password"] = f"env:{env_name}"
    else:
        spec.setdefault("password", f"env:{env_name}")
    spec = {k: v for k, v in spec.items() if v not in (None, "")}

    conn = account.Connection(name, spec)
    try:
        conn.validate()
    except account.ConfigError as exc:
        print(f"hermes sql add: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if secret:
        if not _save_secret(env_name, secret):
            print(f"\nSet {env_name} in this profile's .env yourself; it was not saved.", file=sys.stderr)
            return EXIT_CONFIG
    conns[name] = spec
    _save_connections(ctx, conns)
    print(f"Saved the connection '{name}' for the Hermes profile '{account.profile_name()}' "
          "(plugins.entries.sql.settings.connections)."
          + (f" Its password is this profile's secret {env_name}." if secret else ""))
    if a.no_test:
        return 0
    print("Testing the login...\n")
    credentials.forget()
    return run(["status"])


def cmd_remove(name: str) -> int:
    ctx = account._CTX
    if ctx is None or not callable(getattr(ctx, "set_config", None)):
        print("hermes sql remove must run inside Hermes (`hermes [-p <profile>] sql remove …`).", file=sys.stderr)
        return EXIT_CONFIG
    conns = _connections(ctx)
    key = next((k for k in conns if str(k).lower() == name.strip().lower()), None)
    if key is None:
        print(f"hermes sql remove: no connection named {name!r}", file=sys.stderr)
        return EXIT_USAGE
    del conns[key]
    _save_connections(ctx, conns)
    print(f"Removed the connection '{key}'. A password stored as {account.default_env(str(key))} stays in this "
          "profile's .env; delete it there if it is no longer needed.")
    return 0


def cmd_install_subagent_skill(dests: List[Path], force: bool = False) -> int:
    for dest in dests:
        target = dest.expanduser() / SUBAGENT_SKILL_NAME
        if target.exists():
            skill = target / "SKILL.md"
            ours = skill.exists() and _MARKER in skill.read_text(encoding="utf-8", errors="replace")
            if not ours and not force:
                print(f"{target} exists and was not installed by this plugin; leaving it alone "
                      "(re-run with --force to replace it)", file=sys.stderr)
                return EXIT_ERROR
            shutil.rmtree(target)
        shutil.copytree(SUBAGENT_SKILL_DIR, target)
        print(f"installed {target}")
    return 0
