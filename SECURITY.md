# Security policy

## Supported versions

| version | supported |
|---|---|
| 0.2.x | yes |
| 0.1.x | yes |
| older | no |

## Reporting a vulnerability

Please report it privately, not in a public issue: on the repository's
[Security tab](https://github.com/breakneck-git/trovemcp/security), choose
**Report a vulnerability** (GitHub private vulnerability reporting).

Say what you found, how to reproduce it, and which version. You can expect a
first answer within a week. A fix is released as a patch version of a supported
release, and the report is credited in the changelog unless you ask otherwise.

## What counts

Examples of what is in scope: the server writing, or making a network call,
where its documentation says it does not; a write made without the profile that
permits it; a secret read from the environment ending up in an answer, a log or
the database; a path or SQL injection through a tool argument or a config value.

## What does not count

- Data that you gave the Notion integration's token access to. The sync reads
  every data source shared with its integration, and a profile can write what
  you allow it to write. Which pages are shared, and which rights the token has,
  are yours to decide in Notion.
- Anything that needs control of the machine already: the config file, the
  environment or the database file being writable by someone else.
- A stale answer from a sync that fell behind: every answer says so in its
  freshness.
