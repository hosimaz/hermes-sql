# Contributing

Thanks for helping. Bug reports, fixes and well-scoped features are welcome.

## Before you start

- For anything larger than a small fix, open an issue first so we can agree on
  the approach.
- **Free by default.** A connection without an `access` setting must let the
  agent do whatever its database user may. Do not add a check, prompt or limit
  to the `full` path; a new guardrail is an opt-in setting.
- **Read only means the database says no.** On an `access: read` connection a
  statement must run in the database's own read-only mode on every engine, and
  through `sqlguard.check_read` first.
  A change to either layer needs tests for what it lets through and what it
  refuses, and a run of `tests/test_drivers_live.py` against a real server: the
  fake driver models behaviour, it does not prove it.
- **One connection per call.** No pooling and no state kept between calls or
  profiles. A reading session takes exactly one statement.
- **Bounded.** A driver must hand rows out as they are asked for, never load a
  whole result, and must set a server-side statement timeout.
- **Zero core edits, documented routes only.** The plugin talks to Hermes through
  the plugin API (`ctx.register_tool`, `ctx.register_skill`,
  `ctx.register_cli_command`, `ctx.get_config`/`ctx.set_config`), reads secrets
  with `agent.secret_scope` and keeps data in `plugin_data_dir()`. It never
  reads `.env` or other credential files itself. The one exception is
  `env_scrub.py` (see its docstring), which must stay a silent no-op when Hermes
  changes.
- **Passwords stay out of everything.** No setting, tool result, log line,
  error, URL, command-line argument or audit entry may carry one.
- **Few dependencies.** `psycopg` and `PyMySQL` only, with upper bounds. A new
  engine should use the standard library where its protocol allows (as
  ClickHouse does over HTTP).

## Adding an engine or a credential provider

An engine is one module in `drivers/` that implements `base.Session` and
`base.Driver`, an entry in `drivers/__init__.py` and in `account.ENGINES`, and
its cases in `tests/test_drivers_live.py`. A credential provider is one function
in `credentials.py`, described at the top of that file.

## Running the tests

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest
```

The suite never touches the network. To run the real drivers too:

```bash
docker run -d --rm -e POSTGRES_PASSWORD=rootpw-12345 -p 127.0.0.1:55432:5432 postgres:16
HERMES_SQL_TEST_POSTGRES=127.0.0.1:55432 python -m pytest tests/test_drivers_live.py
```

and likewise `HERMES_SQL_TEST_MYSQL` and `HERMES_SQL_TEST_CLICKHOUSE` (with
`HERMES_SQL_TEST_ADMIN=user:password` when the admin user is not
`root:rootpw-12345`).

Before a release, also run Hermes' own checks against a Hermes install:

```bash
hermes plugins validate /path/to/hermes-sql
hermes plugins doctor sql --ci        # after installing it with its dependencies
```

Every behaviour change needs a test. A bug fix starts with a test that fails
without it.
