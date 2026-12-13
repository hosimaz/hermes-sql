# Security policy

This plugin holds database credentials and lets an AI agent run SQL on your
databases, so security reports are taken seriously.

## Reporting a vulnerability

Please report privately through GitHub's
[security advisory form](../../security/advisories/new) for this repository
rather than in a public issue. Include what an attacker can do, the steps that
reproduce it, and the Hermes and database versions.

You should get an acknowledgement within a week. Fixes are released as a patch
version with a CHANGELOG entry that credits the reporter, unless you prefer not
to be named.

## Scope

By default a connection has `access: full`: the agent may run whatever its
database user may. That is the intended behaviour, not a vulnerability.

In scope: on a connection with `access: read`, SQL that changes data, the
schema, or server or session state, for a database user that would be allowed
to; on a connection with `access: write`, a statement that changes the schema or
privileges or leaves a transaction or session change behind; anything that lets one Hermes profile use another profile's
connection or password; that exposes a password (tool results, command lines,
the agent's shell environment, errors, logs, the audit log, URLs, redirects);
or that makes the plugin connect to a host other than the configured one.

Out of scope: what the database user may do through functions or views the
check cannot see into (give the agent a user limited to what it should do, see
*Safe on production data* in the README); data the agent's database user is
allowed to read reaching the model; an agent with shell access reading its own
profile's files; and people who can talk to the agent asking it to use the
access it was given.
