# Changelog

Versions follow [SemVer](https://semver.org): a new tool, engine, provider or
setting is a minor version, a fix is a patch.

## 1.0.0

- First release: named connections per Hermes profile to PostgreSQL, MySQL / MariaDB and ClickHouse.
- Tools `sql_status`, `sql_schema`, `sql_query` and, for connections with `access: write` or `admin`,
  `sql_execute`. `hermes sql` commands for the operator and coding sub-agents, with `--out` exports.
- Read only by default, enforced by the database (a read-only transaction, or ClickHouse `readonly`)
  and by a one-statement check before sending.
- Passwords as references: a secret of the profile (`env:SQL_…`) or a Passbolt record
  (`passbolt:<record>`).
