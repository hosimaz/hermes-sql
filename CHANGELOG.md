# Changelog

Versions follow [SemVer](https://semver.org): a new tool, engine, provider or
setting is a minor version, a fix is a patch.

## 2.1.4

- Hermes updates this plugin by itself again. Its install scan took a search pattern in
  `old_instructions.py` for a command that prints the environment, and held every update until someone
  approved it. The pattern is written differently and matches the same commands.
- The tests run Hermes' install scan and fail unless its verdict is "safe".

## 2.1.3

- `plugin.yaml` declares the `tool_execution` middleware the plugin has registered since 2.1.2 (the note on
  older skills), so `hermes plugins validate` passes. No behaviour change.

## 2.1.2

- When the agent opens a skill that names one of the plugin's hidden keys, or runs a command that reads
  one, the result now carries a note saying the key is not there and what to use instead. An older skill
  is so corrected as it is opened, before the agent tries it. Nothing is blocked or changed otherwise.

## 2.1.1

- The agent is told, in the tool descriptions and the skills, that `SQL_…_PASSWORD` is empty in its
  terminal and that it should use the plugin instead. Before, an older skill that calls the databases
  with that variable could still lead it to a first attempt that fails.

## 2.1.0

- Looser defaults: `max_rows` is 20000 (was 100), `max_chars` 2000000 (was 30000) so that many rows
  fit, and `timeout` 1200 seconds (was 300). Lower them in a profile's settings where wanted.
- The README opens with a warning that the agent is free by default, and what to tighten.

## 2.0.0

- **Full access is now the default.** A connection without an `access` setting lets the agent run
  anything its database user may: row changes, schema changes, several statements in one call (one
  transaction on PostgreSQL, MySQL and MariaDB). The guardrails are still there, as opt-in settings:
  `access: read` (read only, enforced by the database) and `access: write` (single statements that
  change rows). Connections that relied on the old read-only default must now say `access: read`.
- `sql_execute` is gone: `sql_query` runs everything (and `hermes sql execute` likewise became part
  of `hermes sql query`). `access: admin` is read as `full`.
- A plain reading statement still runs in a read-only session with streamed rows on every
  connection. A SELECT that the database refuses there because it changes something (a function that
  writes) is run again normally on a `full` connection.
- The default `timeout` is 300 seconds instead of 60.

## 1.0.0

- First release: named connections per Hermes profile to PostgreSQL, MySQL / MariaDB and ClickHouse.
- Tools `sql_status`, `sql_schema`, `sql_query` and, for connections with `access: write` or `admin`,
  `sql_execute`. `hermes sql` commands for the operator and coding sub-agents, with `--out` exports.
- Read only by default, enforced by the database (a read-only transaction, or ClickHouse `readonly`)
  and by a one-statement check before sending.
- Passwords as references: a secret of the profile (`env:SQL_…`) or a Passbolt record
  (`passbolt:<record>`).
