# SQL databases plugin for Hermes Agent

Give your [Hermes](https://github.com/NousResearch/hermes-agent) AI agent its own connections to your **PostgreSQL**, **MySQL / MariaDB** and **ClickHouse** databases. The agent reads schemas, answers questions with real numbers and changes data and schemas, in the dialect of each database. It works freely by default: whatever its database user may do, it may do. Where you want limits, a connection can be narrowed to row changes only or to read only, which the database itself then enforces. The coding agents it starts (Claude Code, Codex) get the same access through `hermes sql` commands. Every Hermes profile has its **own** connections, database users and passwords.

> A community plugin, not affiliated with Nous Research or any database vendor.

> [!WARNING]
> **The agent is free and open by default.** Out of the box it may run any SQL its database user may, including changing and dropping data, and nothing asks for confirmation or can be undone. Results of up to 20,000 rows go into the conversation, and a statement may run for 20 minutes. We suggest you set tighter limits for your own setup: give each agent a database user with only the rights it needs, set `access: read` or `access: write` on connections that should not be changed freely, and lower `max_rows` and `timeout`. See [Guardrails](#guardrails-off-by-default) and [Settings](#settings).

Tested end to end against **PostgreSQL 16, MariaDB 10.11, MySQL 8.4 and ClickHouse 25.8**, and run in Hermes v1.0.2 with several profiles, both as separate processes and in one process serving them all. Needs Hermes **v1.0.2 or later** (the version it was tested on). Installs two Python packages into Hermes' environment (`psycopg` and `PyMySQL`); ClickHouse needs none.

**Contents**

- [What the agent gets](#what-the-agent-gets)
- [Set it up](#set-it-up)
- [Where passwords come from](#where-passwords-come-from)
- [Several agents on one machine (profiles)](#several-agents-on-one-machine-profiles)
- [Guardrails (off by default)](#guardrails-off-by-default)
- [Settings](#settings)
- [Troubleshooting](#troubleshooting)

---

## What the agent gets

**Tools** (toolset `sql`, on by default; switch it with `hermes tools`). One set of tools serves every engine: the agent names a connection, not a database type.

| Tool | Does |
|---|---|
| `sql_status` | The agent's connections: engine, host, database, access; configuration warnings. Can test a login. |
| `sql_schema` | Tables and views with row estimates; with `table`, columns, types, keys and references. |
| `sql_query` | Run SQL and return the rows, or how many rows changed. Anything the connection's access allows: by default, everything. |

**`hermes sql` commands**, for the agent's terminal and its coding sub-agents:

```bash
hermes sql schema orders --table order_items
hermes sql query orders --query "select status, count(*) from orders group by 1"
hermes sql query orders --file query.sql --out result.csv     # the full result, to a file
hermes sql query orders --file migration.sql                  # several statements, one transaction
```

**A skill** (`sql:sql`) that teaches the agent to read the schema first, write for the right dialect, mind cost on large tables, check a result before reporting it, and look before it changes anything. A second skill, for coding sub-agents, is installed with `hermes sql install-subagent-skill`.

## Set it up

### Step 1. Give the agent a database user of its own

Create a user per agent and grant it what that agent should be able to do. The plugin does not restrict the agent by default, so **this user is the limit**: an agent that manages a database gets a user that may; an agent that only answers questions gets `SELECT`:

```sql
-- PostgreSQL
create role agent_orders login password '…';
grant usage on schema public to agent_orders;
grant select on all tables in schema public to agent_orders;

-- MySQL / MariaDB
create user 'agent_orders'@'%' identified by '…';
grant select on shop.* to 'agent_orders'@'%';

-- ClickHouse
create user agent_events identified by '…' settings readonly = 2;
grant select on events.* to agent_events;
```

For a read-only ClickHouse user use `readonly = 2`, not `1`: both refuse every write, but with `1` the server also refuses the time and row limits the plugin sets, so a heavy query would keep running on the server. (`readonly = 1` together with a `max_execution_time` of the user's own is fine too. `hermes sql status` warns when neither is in place.)

To also limit an agent inside the plugin, see [Guardrails](#guardrails-off-by-default).

### Step 2. Install the plugin

```bash
hermes plugins install hosimaz/hermes-sql --enable
```

Hermes asks before it installs the two Python packages. On a server without a terminal to answer on, add `--yes-deps`. For a named profile, put `-p <profile>` after `hermes`.

### Step 3. Add a connection

```bash
hermes sql add
```

It asks for a name (for example `orders`), the engine, host, database, user, where the password comes from, and a short description for the agent. Then it tests the login. Repeat for each database. To script it, give everything as options and the password on stdin (never as an argument):

```bash
printf '%s\n' "$PASSWORD" | hermes -p ops sql add orders --engine postgres --host db.example.com \
  --database shop --user agent_orders --password-stdin --description "Orders replica, refreshed nightly"
```

The description matters: it is how the agent decides which connection to use for a question.

### Step 4. Let coding agents use it (optional)

```bash
hermes sql install-subagent-skill          # into ~/.claude/skills; --dest for another folder
```

### Step 5. Restart and try

Restart Hermes (or the gateway), then ask the agent something your data can answer. `hermes sql status` shows what it sees and tests each login.

## Where passwords come from

A connection's settings never hold a password. They hold a **reference** that is resolved when the plugin connects:

| Reference | The password is |
|---|---|
| `env:SQL_ORDERS_PASSWORD` | A secret of this Hermes profile: its `.env`, or any secret source Hermes is configured with (a vault, an OS keystore, a secret-source plugin). This is the default; `hermes sql add` stores a typed password this way. The name must start with `SQL_`. |
| `passbolt:<record id or exact name>` | A record of this profile's own [Passbolt](https://github.com/hosimaz/hermes-passbolt) account, fetched with `hermes passbolt get` when connecting. Nothing is written to disk. The value is kept in memory for ten minutes and fetched again when the database refuses it, so a rotated password is picked up without a restart. |

`user` may be a reference too: `passbolt:<record>#username` reads the user name from the same Passbolt record.

Passbolt is one provider, not a requirement. Because `env:` reads through Hermes, anything Hermes can use as a secret source already works with no code here. A new provider is one small function in [`credentials.py`](credentials.py), which says how to add it.

## Several agents on one machine (profiles)

Each Hermes profile has its own connection list, its own passwords and its own audit log. Install and configure per profile:

```bash
hermes -p echo  plugins install hosimaz/hermes-sql --enable --yes-deps
hermes -p echo  sql add orders …
hermes -p vesta sql add warehouse …
```

Two agents can use the same database with different users and rights, or see different databases entirely. On one gateway that serves several profiles, every call reads the settings and secrets of the profile it is served for; a profile never falls back to another profile's password or to one in the gateway's environment.

## Guardrails (off by default)

Out of the box the agent may run any SQL its database user may: reads, row changes, schema changes, several statements in one call. On PostgreSQL, MySQL and MariaDB several statements run as one transaction, so they take effect together or not at all (MySQL and MariaDB commit a schema change on its own). ClickHouse takes one statement per call. Every change is committed and cannot be undone.

To narrow a connection, set its `access` (`hermes sql add <name> --access read`):

| `access` | The agent may |
|---|---|
| `full` (default) | Run anything its database user may. No checks. |
| `write` | Read, and run single statements that change rows (INSERT, UPDATE, DELETE, MERGE). No schema changes, no GRANT or REVOKE, no transaction or session statements. |
| `read` | Read only. |

How `read` is enforced, from strongest to weakest:

1. **The database user.** Nothing the plugin does can exceed it. For an agent that should only read, also give it a user that may only read.
2. **The database's own read-only mode:** a read-only transaction on PostgreSQL, MySQL and MariaDB, `readonly` on ClickHouse. The server refuses the change, not the plugin.
3. **A check before sending.** One statement only, starting with SELECT, WITH, VALUES, TABLE, SHOW, DESCRIBE or EXPLAIN, with no keyword that writes or touches a transaction or the session, and no function that sleeps, reads files, reaches other servers or runs SQL given as text. It is conservative: a column called `comment` or `start` must be quoted.

Layers 2 and 3 cover each other. Verified on the real servers with a database user that *may* write: stacked statements, `COMMIT; DELETE …`, `SET TRANSACTION READ WRITE`, writing CTEs, `SELECT … INTO`, `EXPLAIN ANALYZE DELETE`, executable `/*! … */` comments, and ClickHouse `SETTINGS readonly = 0` all leave the data unchanged with layer 3 switched off.

What stays on for every connection, because it protects the agent's own working memory and the Hermes process rather than limiting what the agent may do:

- **Bounded results.** A result is cut to `max_rows` (20,000 by default) and `max_chars` and long values are shortened. The defaults are generous: a result that large costs the agent a lot of its working memory, so lower `max_rows` if your agents pull big tables. `--out` writes a full result to a file. A plain reading statement is streamed in a read-only session, so a huge table is never loaded.
- **A time limit.** The database stops a statement after `timeout` seconds (1200 by default, 20 minutes).
- **One connection per call.** Opened, used, closed. No pool, so no session state passes from one call or one profile to the next. A `SET` or a temporary table therefore lasts for one call: put statements that belong together in the same call.
- **Encrypted by default.** `tls` is `on` for any host other than this machine. `verify` also checks the server's certificate. `off` for a remote host is flagged as a warning in `sql_status`.
- **Audit log.** Every statement and export, with the profile and Hermes session, in the profile's `plugin-data/sql/audit.log`. Never a password.
- **Passwords stay out of the conversation and the shell.** They are not in settings, tool results, errors, logs or command lines, and their secret names are stripped from the environment of commands the agent runs. Skills from before the plugin that call the databases with `SQL_…_PASSWORD` from the terminal therefore fail. The plugin tells the agent so when it opens such a skill or runs such a command; to clean up for good, remove those skills from the profile's `skills/` folder, or point them at the `sql_*` tools.

## Settings

Per profile, in `config.yaml` under `plugins.entries.sql.settings` (`hermes plugins config sql`, or `hermes config set plugins.entries.sql.settings.<key> <value>`).

| Setting | Default | Meaning |
|---|---|---|
| `connections` | none | The list of named connections (below). `hermes sql add` and `hermes sql remove` write it. |
| `max_rows` | 20000 | Most rows returned to the agent at once. |
| `max_chars` | 2000000 | Most characters of a result returned at once. |
| `export_rows` | 100000 | Most rows `hermes sql query … --out` writes to a file. |
| `timeout` | 1200 | Seconds a statement may run before the database stops it. |
| `audit_log` | on | Log every statement in the profile's plugin-data folder. |

A connection:

```yaml
plugins:
  entries:
    sql:
      settings:
        connections:
          - name: orders
            engine: postgres            # postgres | mysql (also MariaDB) | clickhouse
            host: db.example.com
            port: 5432                  # optional: 5432, 3306, or 8443 / 8123 for ClickHouse
            database: shop              # optional for ClickHouse
            user: agent_orders
            password: env:SQL_ORDERS_PASSWORD   # or passbolt:<record>; this env name is the default
            tls: "on"                   # verify | on | off; default on, off for this machine
            ca_file: /etc/ssl/private-ca.pem    # optional, with tls: verify
            access: full                # full (default) | write | read
            description: Orders replica, refreshed nightly
```

ClickHouse is reached over its HTTP interface (port 8123, or 8443 with TLS), not the native port 9000.

## Troubleshooting

| You see | Cause and fix |
|---|---|
| `No database connection is configured for the Hermes profile …` | This profile has none. Run `hermes -p <profile> sql add`. |
| `… has no secret named SQL_…` | The password is not in this profile's `.env`. Run `hermes sql add <name>` again, or set it there. A value in the shell or in the gateway's environment is deliberately not used. |
| `the database refused the login` | Wrong user or password, or the server does not accept this host. `hermes sql status` tests each login. |
| `TLS problem: … server does not support SSL` | The server has no TLS. Enable it there, or set the connection's `tls` to `off` on a trusted private network. |
| A long ClickHouse query keeps running on the server | The database user has `readonly = 1` and no time limit of its own. Recreate it with `readonly = 2` (see step 1). |
| `only reading queries may be run here …` | The connection's `access` is `read` and the statement is not a single reading statement. If a column or table is merely named like a keyword, quote it: `"comment"`, or `` `comment` `` on MySQL and ClickHouse. |
| `the statement ran longer than 1200s` | Narrow the query, or raise `timeout`. |
| `the Python package 'PyMySQL' … is not installed` | The plugin was installed without its packages. Reinstall with `--yes-deps`, or run `hermes pm repair`. |
| `could not read the Passbolt record …` | The Passbolt plugin is not installed or set up for this profile, or the record is not shared with its Passbolt user. |
| The tools do not appear | The profile has no connection yet, or the `sql` toolset is off (`hermes tools`). Restart Hermes after installing. |

## Development

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest
```

The suite runs without a network. To also run the real drivers against real servers, give their addresses (see [`tests/test_drivers_live.py`](tests/test_drivers_live.py)); the CI workflow is set up to do this for each engine. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[GPL-3.0-only](LICENSE). The two Python packages Hermes installs for this plugin keep their own licenses: psycopg (LGPL-3.0) and PyMySQL (MIT). Neither is bundled here.
