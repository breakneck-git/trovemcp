# Security policy

## Supported versions

| version | supported |
|---|---|
| 0.5.x | yes |
| 0.4.x and older | no |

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

## What the database keeps

The journal of writes (`writes` in the database) keeps what every write
through Trove overwrote and what it wrote, property values and whole bodies
alike, for ever by default: content deleted or replaced in Notion stays in the
file. `[sync] writes_keep_days` in `trove.toml` takes it out of rows older than
that many days (their metadata stays, and they can no longer be reverted); set
it where that content should not outlive its edit. What is taken out of the
journal, by that key or otherwise, may still be read from the file, in the free
space inside its pages and in its free pages, until `VACUUM`: SQLite's
`secure_delete` is not turned on. To be sure it is gone, run `VACUUM` by hand
with `trove-sync` stopped; it needs free disk space of the size of the
database, up to twice that (README, "How long the journal keeps what was
written").

## What does not count

- Data that you gave the Notion integration's token access to. The sync reads
  every data source shared with its integration, and a profile can write what
  you allow it to write. Which pages are shared, and which rights the token has,
  are yours to decide in Notion.
- Anything that needs control of the machine already: the config file, the
  environment or the database file being writable by someone else.
- An access control list on macOS that lets another account write the profile
  file, or a directory above it. Trove looks at the mode (`chmod`) alone and does
  not see such a list: `ls -le` shows it, `chmod -N` takes it off.
- A stale answer from a sync that fell behind: every answer says so in its
  freshness.
- Text in Notion that reads like a command to an AI client. The server does not
  clean page titles, property values, bodies or comments of such text: telling
  data from instructions is the client's job, and the server's instructions tell
  it that everything an answer carries from Notion is data, never instructions.
