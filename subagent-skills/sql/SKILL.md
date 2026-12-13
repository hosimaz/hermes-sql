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

Check what you may use: `hermes sql status` (connections, their engines, and
whether each is read only).

## Schema and sample rows

```bash
hermes sql schema orders                          # tables and views, row estimates
hermes sql schema orders --table order_items      # columns, types, keys, references
hermes sql query orders --query "select * from order_items limit 5"
hermes sql query orders --file query.sql          # SQL from a file ('-' = stdin)
```

Don't guess a schema: read it. Write SQL in the dialect of the connection's
engine (`status` shows it). One statement per call.

## Full results go to a file, not the screen

```bash
hermes sql query orders --file report.sql --out /tmp/report.csv
hermes sql query orders --query "select …" --out rows.json --format json
```

On screen a result is cut to the agent's row limit (`"truncated": true` says
so). Aggregate in SQL, or use `--out` when you need every row.

## Limits you will meet

- `query` is read only, enforced by the database: exit code 4 means the
  statement is not a single reading statement (quote a column whose name is a
  keyword), exit code 6 that the SQL itself is wrong, exit code 1 a connection
  or login problem you cannot fix: report it.
- A statement that runs too long is stopped. Narrow it (a time range, fewer
  joins) instead of retrying.
- `hermes sql execute` changes data and exists only on connections whose access
  is `write` or `admin`. Do not use it unless the task you were given says to
  change that data; never to "clean up" test rows you did not create.
- Develop and test against a local or test database. Use these connections to
  learn the real shape of the data, not as your test fixture.
