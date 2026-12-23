"""SQL plugin for Hermes Agent: registration.

Gives each Hermes profile its own named connections to PostgreSQL, MySQL /
MariaDB and ClickHouse databases: agent tools to read schemas and run SQL, free
by default and narrowed per connection where wanted, with bounded results and an
audit log;
and ``hermes sql …`` for the operator and the agent's coding sub-agents.

Modules:
  * ``schemas``     — what the model reads about each tool
  * ``tools``       — the tool handlers
  * ``ops``         — operations with the plugin's rules (shared by tools and CLI)
  * ``sqlguard``    — the one-statement and read/write checks
  * ``drivers``     — one module per engine behind one interface
  * ``credentials`` — where a connection's password comes from (profile secret, Passbolt, …)
  * ``account``     — the active profile's connections and settings, through Hermes
  * ``cli``         — ``hermes sql …``
  * ``env_scrub``   — keeps passwords out of the agent's shell
  * ``old_instructions`` — points the agent here when an older skill uses that key
"""
from __future__ import annotations

import functools
import logging
from pathlib import Path
from typing import Any, Callable

try:  # keep passwords out of the agent's shell; never block loading
    from . import env_scrub as _env_scrub  # noqa: F401
except Exception:  # pragma: no cover
    pass

from . import account, cli, old_instructions, ops  # noqa: E402
from .schemas import SCHEMAS  # noqa: E402
from .tools import TOOLS, TOOLSET  # noqa: E402

logger = logging.getLogger(__name__)

PLUGIN_DIR = Path(__file__).resolve().parent
SKILL_PATH = PLUGIN_DIR / "skills" / "sql" / "SKILL.md"


def _with_session(handler: Callable[..., str]) -> Callable[..., str]:
    """Record the Hermes session of each call for the audit log."""

    @functools.wraps(handler)
    def call(args: Any, **kwargs: Any) -> str:
        token = ops.set_session(str(kwargs.get("session_id") or ""))
        try:
            return handler(args, **kwargs)
        finally:
            ops._SESSION.reset(token)

    return call


def register(ctx: Any) -> None:
    account.bind(ctx)
    try:
        old_instructions.register(ctx)
    except Exception:  # a missing note must not cost the tools
        logger.warning("sql: could not register the note for older skills", exc_info=True)
    for name, handler, available, emoji in TOOLS:
        schema = SCHEMAS[name]
        try:
            ctx.register_tool(name=name, toolset=TOOLSET, schema=schema, handler=_with_session(handler),
                              check_fn=available, description=schema["description"], emoji=emoji)
        except Exception:  # one tool failing must not take the others down
            logger.warning("sql: could not register %s", name, exc_info=True)
    if SKILL_PATH.exists():
        ctx.register_skill("sql", SKILL_PATH,
                           description="Answer questions from the team's databases with careful SQL.")
    ctx.register_cli_command(
        name="sql", help="This profile's database connections: add, status, and query commands for sub-agents",
        setup_fn=cli.build_parser, handler_fn=cli.handle,
        description="Each Hermes profile has its own database connections. Use `hermes -p <profile> sql …` for a "
                    "named profile.")


__all__ = ["register"]
