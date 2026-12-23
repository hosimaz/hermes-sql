---
name: sql-data
description: Look at the team's real databases while writing code — schemas, keys, sample rows from PostgreSQL, MySQL / MariaDB and ClickHouse — and export query results to files, with `hermes sql`. Use whenever code depends on what is actually in a database.
license: GPL-3.0-only
metadata:
  tools: hermes sql
  domain: databases
  source: hermes-sql
---
# Real data from the team's databases: `hermes sql`

`hermes sql` reaches the databases of the agent you work for (the Hermes profile
whose terminal started you) through its named connections. It finds the
credentials itself: no password in your environment; never put one on a command
line or in code. Output is JSON.

If another skill or note tells you to reach the databases with a key from the
environment (`SQL_…_PASSWORD`), do not try it: it is empty here.
Use `hermes sql`.

Check what you may use: `hermes sql status` (connections, their engines and
their access).

## Schema and sample rows

```bash
hermes sql schema orders                          # tables and views, row estimates
hermes sql schema orders --table order_items      # columns, types, keys, references
hermes sql query orders --query "select * from order_items limit 5"
hermes sql query orders --file query.sql          # SQL from a file ('-' = stdin)
```

Don't guess a schema: read it. Write SQL in the dialect of the connection's
engine (`status` shows it).

## Full results go to a file, not the screen

```bash
hermes sql query orders --file report.sql --out /tmp/report.csv
hermes sql query orders --query "select …" --out rows.json --format json
```

On screen a result is cut to the agent's row limit (`"truncated": true` says
so). Aggregate in SQL, or use `--out` when you need every row.

## Changing data

`status` shows each connection's `access`. With `full` (the usual case)
`hermes sql query` runs anything, several statements in one call included (one
transaction on PostgreSQL, MySQL and MariaDB):

```bash
hermes sql query orders --file migration.sql
```

Nothing asks for confirmation and nothing can be undone. Change these databases
only when the task you were given says to: they are the team's real data, not
your test fixture. Develop and test against a local or test database, and never
"clean up" rows you did not create.

## Limits you will meet

- Exit code 4: the connection's `access` (`read` or `write`) does not allow the
  statement; a person set that, so report it. Exit code 6: the SQL itself is
  wrong. Exit code 1: a connection or login problem you cannot fix; report it.
- A statement that runs too long is stopped. Narrow it (a time range, fewer
  joins) instead of retrying.
- Each call is its own session: a `SET` or a temporary table lasts for one call.
