<img src="https://github.com/breakneck-git/trovemcp/raw/main/assets/mark.png" width="96" height="96" alt="">

# TroveMCP

<!-- mcp-name: io.github.breakneck-git/trovemcp -->

[![CI](https://github.com/breakneck-git/trovemcp/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/breakneck-git/trovemcp/actions/workflows/ci.yml)
[![CI (macOS)](https://github.com/breakneck-git/trovemcp/actions/workflows/ci-macos.yml/badge.svg?branch=main)](https://github.com/breakneck-git/trovemcp/actions/workflows/ci-macos.yml)
[![trovemcp MCP server](https://glama.ai/mcp/servers/breakneck-git/trovemcp/badges/score.svg)](https://glama.ai/mcp/servers/breakneck-git/trovemcp)

An MCP server that answers questions over a **local SQLite database** that a
sync keeps in step with a Notion workspace, instead of calling the Notion API for
every question. It is read-only unless given a write profile.

The server makes no network calls and needs no key. The sync (`trove-sync`) is
the only part that talks to Notion, and the only part that writes the database.

## Why

Some questions are about everything at once: what is overdue, a count by week,
"which imprints sign authors but have nothing in the works". One page does not answer
them, and neither does a part of the pages: the answer has to be computed over all of
them.

TroveMCP does that on a copy of your Notion databases that it keeps on your machine. A
query or a count runs over its whole copy of a database, not over a page of results, and
returns **the answer**, with how fresh the copy is. By default, queries, counts and
searches never call the Notion API, and they go on working while it is unreachable;
[a key of `trove.toml`](#reading-notion-when-you-ask) has questions look for edits first.

```
> which imprints sign authors but have nothing in the works?

Lantern Books    6 authors, 0 manuscripts in the works
Quayside Press   6 authors, 0 manuscripts in the works

(computed over 40 authors and 103 manuscripts in the works of 320, synced 4 minutes ago)
```

That is the demo below, asked in its own words. The client asks `aggregate` twice, for the
authors by `Imprint` and for the manuscripts by `Imprint` with `where`
`{"Stage": {"not_in": ["Printed", "Withdrawn"]}}`.

## Requirements

- Linux or macOS. Windows is not supported: writes reach `trove-sync` over a Unix
  domain socket, where the daemon learns who connected from the kernel's peer
  credentials, and the sync imports modules only Unix has
- Python 3.11 or newer
- to keep page bodies too (`[bodies]`, off by default): a Python whose SQLite is 3.43 or
  newer, for `trove-sync` and the server alike ([how to check](#sqlite-for-page-bodies))
- [uv](https://docs.astral.sh/uv/)
- for your own data: a Notion workspace where you may add an integration

## Quick start

To see it answer before you give it anything, take
[the demo](#try-it-without-any-data-of-your-own). With your own Notion:

1. **Make an integration and share databases with it**, as in steps 1 and 2 of
   [Pointing it at your own workspace](#pointing-it-at-your-own-workspace).
2. **Make two files** only you can read:

   ```bash
   (umask 077 && mkdir -p ~/.config/trove && touch ~/.config/trove/trove.toml ~/.config/trove/env)
   ```

   In `~/.config/trove/trove.toml`, where Trove looks by itself:

   ```toml
   [sync]
   db_path = "trove.db"             # beside this file
   ```

   In `~/.config/trove/env`, the secret of the integration:

   ```text
   TROVE_NOTION_TOKEN=your_token_here
   ```
3. **Start the sync** and leave it running:

   ```bash
   (set -a && . ~/.config/trove/env && uvx --from trovemcp@0.5.0 trove-sync)
   ```

   It works when the log of this first start has both of these for every database you
   shared:

   ```text
   discovered data source 00000000-0000-4000-8000-0000000000e1 as collection 'task_list'
   task_list: full pass done in 0.7 s, 2 requests
   ```

   The warning that the database is new is as it should be. With no `discovered` line and
   no other warning, nothing is shared with the integration yet.
4. **Add the server** to your client, here Claude Code, in another terminal:

   ```bash
   claude mcp add --scope user trove -- uvx trovemcp@0.5.0
   ```

   Other clients, and one that does not find `uvx`: [Connecting a client](#connecting-a-client).
5. **Ask** "what does trove hold?" in a new session. The answer names your databases.

Then [keep the sync running](#keeping-the-sync-running) without the terminal.

## Install

From PyPI, with nothing installed by hand — the command a client starts:

```bash
uvx trovemcp@0.5.0
```

and the sync, from the same package:

```bash
uvx --from trovemcp@0.5.0 trove-sync
```

**Keep the version in the command**, the same for the server and the sync. Without it
`uvx` takes a new release by itself, at a restart nobody planned: a new `trove-sync` may
move the database to its own schema, with no copy made before and no way back, and
a server of another version may refuse the database. With it, [upgrading](#upgrading)
is a step you choose.

Started by hand in a terminal before there is a `trove.toml`, the server says `no trove
config found` with the places it looked in, and ends. With the config and the database in
place it prints nothing and waits: it talks to a client over stdin. Do not shorten the
command to `uvx trove`: the package of that name on PyPI is another project.

Or clone the repository, at the latest release:

```bash
git clone https://github.com/breakneck-git/trovemcp.git
cd trovemcp
git checkout v0.5.0
uv sync
```

or let a client start it straight from git, with nothing installed by hand:

```bash
uvx --from git+https://github.com/breakneck-git/trovemcp@v0.5.0 trove
```

These commands come with it:

| command | does |
|---|---|
| `trove`, `trovemcp` | the MCP server over stdio; opens the database read-only, makes no network calls |
| `trove-sync` | the sync: reads Notion into the database, runs until SIGTERM or SIGINT |

## Try it without any data of your own

The repository can generate a synthetic sync database — a small publishing
house that does not exist — written through the sync's own functions, so it has
the shape a real one has. From the clone:

```bash
uv run python examples/make_demo_db.py        # writes examples/demo.db
```

The warning it prints, that the database is new and a journal of writes there before is
gone, is as it should be.

Add it to Claude Code (run in the clone, so `$PWD` is its root):

```bash
claude mcp add trove-demo \
  -e TROVE_CONFIG="$PWD/examples/demo.toml" \
  -- uv run --directory "$PWD" trove
```

Then open Claude Code in the clone too: added so, the server is there for that folder
alone. With `--scope user` after `add` it is there in every folder.

or, in any client that takes a JSON config (Claude Desktop's
`claude_desktop_config.json`, a project's `.mcp.json`):

```json
{
  "mcpServers": {
    "trove-demo": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/trovemcp", "trove"],
      "env": {
        "TROVE_CONFIG": "/path/to/trovemcp/examples/demo.toml"
      }
    }
  }
}
```

A relative path in a config (`db_path`, `[write]`) is read from
the folder of the config file, so the demo works wherever the client starts the
server; `~` is the home folder. `TROVE_DB`, being an environment variable, is
taken as the process sees it: relative to its working directory. The database is stamped
when it is generated, and no sync renews it: after 20 minutes the answers say that it is
stale. Generate it again to have it fresh.

The demo has four tools: `describe`, `query`, `aggregate` and `inspect_sync`. It keeps no
page bodies, so there is no `search`, and nothing can be written ([Tools](#tools)).

## Pointing it at your own workspace

1. **Make an integration.** In Notion, *Settings → Connections → Develop or
   manage integrations → New integration*, internal. To only read, it needs
   *Read content*, and *Read user information without email addresses*:
   without it Notion gives a mention of a person as `@Anonymous`, and the
   bodies Trove keeps say so, the people of an answer have no names, and a person is
   written by id alone, not by name. With the right to the addresses too it works
   the same: of a person Trove keeps the id, the name and whether it is a person or a
   bot, never the email address or the avatar (see *What is kept of a person*).
   Copy its secret. Give each installation an
   integration of its own: to Notion two programs on one token are one and the
   same.
2. **Share your databases with it.** On each database (or a page above them):
   *⋯ → Connections → your integration*. The sync reads every data source the
   integration can see.
3. **Write `trove.toml`.** The smallest one that works:

   ```toml
   [sync]
   db_path = "/absolute/path/to/trove.db"
   ```

   [`trove.example.toml`](https://github.com/breakneck-git/trovemcp/blob/main/trove.example.toml) shows every key with comments;
   copy it to `trove.toml` (git ignores that name) and replace its example
   `[[sources]]` entries with your own, or delete them.
4. **Run the sync**, with the secret in the environment (the variable is
   `TROVE_NOTION_TOKEN` unless `[sync] token_env` names another):

   ```bash
   export TROVE_NOTION_TOKEN=your_token_here
   TROVE_CONFIG=/path/to/trove.toml uv run trove-sync
   ```

   Installed from PyPI, the last word of that command is replaced:
   `uvx --from trovemcp@0.5.0 trove-sync` instead of `uv run trove-sync`. It keeps
   running and keeps the database in step; [run it as a
   service](#keeping-the-sync-running) to keep it going. One `trove-sync` works on a
   database at a time (see *One sync on a database*).
5. **Add the server** to your client: [Connecting a client](#connecting-a-client), with
   your `TROVE_CONFIG` and without `TROVE_DB`. From a clone the command is that of the demo.

### Connecting a client

Any client that can start a stdio server takes the same command: `uvx` with the argument
`trovemcp@0.5.0`. The server finds `~/.config/trove/trove.toml` by itself; for a file
elsewhere give it `TROVE_CONFIG`. It needs no token.

**Give the full path of `uvx`** to a client you do not start from a terminal, a desktop app
above all: it may not have the `PATH` of your shell, and then the server does not start
(`uvx: command not found`, or only that the server failed). This prints the path:

```bash
command -v uvx
```

In a client that takes JSON (Claude Desktop's `claude_desktop_config.json`, a project's
`.mcp.json`):

```json
{
  "mcpServers": {
    "trove": {
      "command": "/path/to/uvx",
      "args": ["trovemcp@0.5.0"]
    }
  }
}
```

**When the server does not start**, the client may say only that the connection closed or
timed out. The reason is one line on stderr: run the same command in a terminal, with the
same variables, and read it.

```bash
TROVE_CONFIG=/path/to/trove.toml /path/to/uvx trovemcp@0.5.0
```

A server that can start prints nothing there and waits: end it with Ctrl-D.

**Codex CLI:**

```bash
codex mcp add trove -- /path/to/uvx trovemcp@0.5.0
```

Put variables before the `--`, as in `codex mcp add --env TROVE_PROFILE=example-editor trove
-- …`. The command writes this to `~/.codex/config.toml`, where you can write it by hand
too:

```toml
[mcp_servers.trove]
command = "/path/to/uvx"
args = ["trovemcp@0.5.0"]

[mcp_servers.trove.env]                     # only if you need it
TROVE_PROFILE = "example-editor"
```

Codex (0.143.0) cuts the middle out of an answer longer than its limit. The end stays,
`next_offset` with it, so a model that reads on from there misses the items cut out, and the
mark Codex leaves does not say how many they are. Raise the limit in the same file, above
its first `[table]`:

```toml
tool_output_token_limit = 40000
```

or have the model ask for less at a time, with a smaller `limit`.

**Zed**, as its documentation has it: in `settings.json` (the command palette, `zed: open
settings file`):

```json
{
  "context_servers": {
    "trove": {
      "command": "/path/to/uvx",
      "args": ["trovemcp@0.5.0"],
      "env": {}
    }
  }
}
```

The settings of Zed list the server under *AI → MCP Servers*, with a green dot while it is
active.

### Keeping the sync running

Both examples start `trove-sync` when you log in and again whenever it ends, and read
`trove.toml` and `env` from `~/.config/trove`, as in the [quick start](#quick-start).
For `/path/to/uvx` put what `command -v uvx` prints: a service does not have the `PATH`
of your terminal. First stop a `trove-sync` you started by hand.

**macOS**, `~/Library/LaunchAgents/com.example.trove-sync.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.example.trove-sync</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/sh</string>
    <string>-c</string>
    <string>set -a; . "$HOME/.config/trove/env"; exec /path/to/uvx --from trovemcp@0.5.0 trove-sync 2&gt;&gt;"$HOME/Library/Logs/trove-sync.log"</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>30</integer>
</dict>
</plist>
```

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.trove-sync.plist
```

`launchctl bootout gui/$(id -u)/com.example.trove-sync` stops it. The log is
`~/Library/Logs/trove-sync.log`; Trove does not trim it.

**Linux**, `~/.config/systemd/user/trove-sync.service`:

```ini
[Unit]
Description=Trove sync

[Service]
EnvironmentFile=%h/.config/trove/env
ExecStart=/path/to/uvx --from trovemcp@0.5.0 trove-sync
Restart=always
RestartSec=30

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now trove-sync
```

`systemctl --user stop trove-sync` stops it, `journalctl --user -u trove-sync` shows the
log. To keep it going while you are logged out, run `loginctl enable-linger` once.

### SQLite for page bodies

`[bodies]` needs SQLite 3.43 or newer. Trove uses the SQLite of the Python it runs on, not
the `sqlite3` command, and `uvx` may take a Python the system has: that of Debian 12 is
3.11, with SQLite 3.40. See which SQLite `uvx` gives:

```bash
uvx python -c "import sqlite3; print(sqlite3.sqlite_version)"
```

Where it is older than 3.43, name a newer Python, which uv downloads if it is not there, and
ask again:

```bash
uvx --python 3.13 python -c "import sqlite3; print(sqlite3.sqlite_version)"
```

Then put the same `--python 3.13` right after `uvx` in **every** command that starts Trove,
that of the service and those of the clients:

```text
/path/to/uvx --python 3.13 --from trovemcp@0.5.0 trove-sync
/path/to/uvx --python 3.13 trovemcp@0.5.0
```

With an older SQLite `trove-sync` ends with 2 and says `[bodies] is on, and SQLite 3.40.1
cannot build the index of page bodies`. A server left on the older one starts, but refuses
questions about the text of bodies: `cannot be read: unrecognized option:
"contentless_delete"`. The database is not damaged: change the command of that client.

### The config

One TOML file describes the workspace, and **that file is the only thing that
changes between workspaces**. It holds:

- `[sync] db_path` — the database, the one key a file must have, and `[sync]
  token_env`, the **name** of the environment variable that holds the integration
  token. The token itself is never written in the file. Every machine that has a
  database of its own runs its own `trove-sync` and reads Notion itself: it has a file of
  its own, or the same one and its own `TROVE_DB`.
- `[hosts.<name>]` — what 0.3 had in place of these keys of `[sync]`. It is read as
  before, the one `TROVE_HOST` names or the only one there is, and the log says at
  each start what to write instead; 1.0 will refuse it. A key both in it and in
  `[sync]` is refused, and one in neither has its default ([below](#the-sync-keys)).
- nothing about which databases to read: the sync reads every data source
  shared with its integration, whole. Each one found is a collection named after
  its title (`Task list` → `task_list`), kept under that name if the database is
  renamed later. The letters `a` to `z` lose their accents in a name (`Café` → `cafe`),
  and Russian and Ukrainian ones are transliterated. A title with any other letter keeps
  all its letters as they are, in lower case: `日本` is `日本`, `Σχέδια 2026` is
  `σχέδια_2026`, `Straße` is `straße`. A title with no letter or digit gives `untitled`. A
  name already taken gets `_` and the last eight digits of the database's id. For another
  name give the database a `name` of your own in `[[sources]]`; one that an older version
  called `untitled` stays so until you do. `[sync] exclude = ["<data source id>", …]`
  leaves some out, and `"pages"` in that list the pages outside databases (below): Trove
  then makes no page under a page and moves none there (`unknown_collection`), and the
  profile file must not name `pages`, or no profile of it can be used.
  Pages outside databases (under another page, or in the workspace) are the
  collection `pages`, with the title alone: each tick reads the ones edited
  since the last, and once a day a sweep notices the ones that went. They are
  read only; a `[[sources]]` entry named `pages` takes `bodies` alone. A page under a row
  of a wiki database is in the collection of the wiki instead, while that is synced.
- `[[sources]]` — optional overrides of the data sources they name:
  `data_source_id`, the collection's `name` (lower-case letters and digits, of any script,
  and `_`), how far back to keep it (`window_field` and `window_days`,
  [below](#keeping-only-the-recent-part-of-a-database)), and the roles of
  their fields, addressed by property id so that a rename in Notion changes
  nothing here ([below](#the-roles-of-fields)).
- `[sync] timezone` — the zone in which `today` and the day words, date buckets
  (`day`, `hour`, `weekday`, …) and the first day a source with `window_days`
  keeps are counted: a fixed offset (`±HH:MM`, default `"+00:00"`, UTC) or a zone
  name such as `"Europe/Athens"`. With a name each date is read by the offset
  there on that date, summer time included; with an offset it is the same all
  year. Names come from the system's time zone database. Where there is none
  (some minimal container images) a name is refused at start until the
  Python package `tzdata` is installed beside Trove; an offset needs neither.

```toml
[[sources]]
name = "manuscripts"
data_source_id = "<the data source's id>"

[sources.relations]
"<property id>" = "authors"          # optional: a rollup of pages the schema does not lead to

[sources.date_fields]
"<property id>" = "end"              # optional: read this date by its end, not its start
```

[`examples/demo.toml`](https://github.com/breakneck-git/trovemcp/blob/main/examples/demo.toml) is the same shape over the demo.

The config is found via `TROVE_CONFIG`, else
`~/.config/trove/trove.toml`; the working directory is never read. Relative
paths in it start at its folder. `TROVE_DB` replaces its `db_path`.

### The roles of fields

With no `[[sources]]` at all, dates and relations work: Trove reads them from the
schema of each database, field by field.

- A date property is read by its start. A created or last edited time, a property
  or the page's own `created_time` and `last_edited_time`, is a date too.
- A relation is followed into the collection it points at, so it is compared, sorted,
  grouped and walked by the title of the page. Where Trove does not sync that database, or
  cannot read it, it is compared, sorted and grouped by page id: a condition by name is
  refused with the reason, and a `sort` gives it in `degraded`.
- A rollup that shows a relation of the related page (*Show original*) is read as that
  relation is, by title, where Trove syncs both databases: the one between and the one
  the pages are in. `describe` then gives it a `target`.

What `trove.toml` declares for a field wins over the schema, and the other fields are
still read from it. Declare a role only for what the schema does not say:

- `[sources.date_fields]`: `"end"` for a date to be read by its end. An item whose date
  has no end is then in no range, neither `before` nor `on_or_after`, and `aggregate`
  counts it in `without_value`; `{"exists": true}` still finds it, and `null` does not.
  The other values are `"start"` and, for a created or last edited time, `""`; any other
  is refused when the config is read.
- `[sources.relations]`: a rollup that holds pages and has no `target` in `describe`. The
  schema does not lead to their collection where the database between is not synced, where
  the rollup shows unique values, not the original ones, and where it shows another
  rollup. Undeclared, it is compared and grouped by page id, and a condition by name is
  refused.
  A relation needs no line here: the schema says where it points. One declared all the same
  is compared by the titles of the collection named here, while `target` in `describe` stays
  the one Notion gives, and `followed_into` beside it names the collection compared by.
- `window_field` with `window_days`: how far back to keep the database.

A formula or a rollup that gives a date is no date to Trove: a range on it is
refused, and so is a day or any other text. Compare the date property it is made from.
Where a formula gives a date on some pages and a text on others, a text is compared with
those texts, and only a month or a day, written as `2026-10` or `2026-10-10`, with a time or
without, is refused; `"today"` is a word there like any other.

A title, a text, a select or a formula that gives a text is compared as a date where it
is one, such as a title `2026-10-21`; where no page holds one, a range is refused, and
`{"contains": "2026-10"}` looks for a month in the text. A range on a status, a number or
another type that is never a date is always refused.

**Where the ids are.** The sync keeps the id of every property in the database. Let
`trove-sync` run once, then list them, each with its collection, name and type:

```bash
sqlite3 /path/to/trove.db "SELECT d.collection, p.key, json_extract(p.value, '$.id'), json_extract(p.value, '$.type') FROM data_sources d, json_each(d.schema_json, '$.properties') p ORDER BY 1, 2;"
```

```text
task_list|Done|edon|checkbox
task_list|Status|ests|select
```

Copy an id as it stands, `%` signs too. The `data_source_id` of a collection is in the
answer of `describe`, and in the `discovered data source` line of the sync's log.

### The `[sync]` keys

All but `db_path` are optional; list only the ones you change. A key the table lacks is
refused, and so is a value out of its range: a number is above 0 unless the row
says otherwise.

| key | default | what it sets |
|---|---|---|
| `db_path` | none | the path of the database, relative to the folder of the file; `TROVE_DB` replaces it |
| `incremental_interval_s` | `30` | seconds between the passes that read what was edited |
| `token_env` | `"TROVE_NOTION_TOKEN"` | the name of the environment variable that holds the integration token, never the token |
| `full_interval_s` | `900` | seconds after a full pass until the next one; the passes between read what was edited |
| `quiet_interval_s` | not set | seconds between the passes that read what was edited while nobody asks; set, a question over data older than `incremental_interval_s` has its collections checked first. It needs `[write]`, is not below `incremental_interval_s` and not above half of `stale_after_minutes`. Not set, a pass comes every `incremental_interval_s`, asked for or not |
| `overlap_s` | `120` | how many seconds before its last success an incremental pass starts reading edits; at least 60, as Notion dates edits to the minute. Where the clock of the host is ahead of Notion's by more than 30 s, or by more than the seconds over 60 here, it starts that much earlier by itself |
| `reverse_reread_max` | `25` | pages on the other side of changed relations that one pass reads again, the rest waiting for a full pass; a whole number, 0 reads none |
| `backoff_floor_s` | `120` | after a 429 the interval between passes doubles, to this many seconds at least |
| `backoff_cap_s` | `480` | ... and to this many at most, or to `incremental_interval_s` where that is more; not below `backoff_floor_s` |
| `backoff_recover_s` | `600` | seconds after the last 429 when the interval is `incremental_interval_s` again |
| `timezone` | `"+00:00"` | the zone days are counted in: an offset `±HH:MM` or a name such as `Europe/Athens` (above) |
| `stale_after_minutes` | `20` | the age of the data past which the server's answers say `stale` and warn of it; what else they warn of is in *Watching the sync* |
| `runs_keep_days` | `7` | days the passes stay in `sync_runs`, the last full pass of each collection that passed, and the last search for databases, for as long as it is the last; a whole number, at least 1 |
| `writes_keep_days` | not set | days the journal of writes keeps what each write overwrote and wrote; not set, it keeps it for ever (below, "How long the journal keeps what was written"); a whole number, at least 1 |
| `gone_check_max` | `25` | pages missing from a listing that one full pass (or the daily sweep of `pages`) reads by id to learn whether they were deleted, the rest waiting for the next, answered as live meanwhile and counted in `degraded` of the collection, as is a page Notion refuses to give; a whole number, 0 reads none |
| `relation_page_limit` | `25` | requests one cut relation, people or text property may take to be read whole; past it the value stays cut and is flagged; a whole number, at least 1 |
| `rps` | `3.0` | requests to Notion a second at most; below 1 a large read or edit may take longer than the 180 s its answer is waited for |
| `notion_version` | `"2026-03-11"` | the `Notion-Version` header the sync sends, a date |
| `exclude` | `[]` | ids of data sources the sync leaves out though the integration sees them; `"pages"` leaves out the pages outside databases |

One setting of the sync is an environment variable: `TROVE_SYNC_VERSION` is the
version it records of itself (`sync_version`). Without it that is the short git
sha of the package's checkout, else `unknown`.

### Reading Notion when you ask

As it comes, `trove-sync` asks Notion for edits every `incremental_interval_s`, day and
night, whether anybody reads the answers or not. With `quiet_interval_s` it asks that
rarely, and once more when a question comes:

```toml
[sync]
incremental_interval_s = 60    # data older than this are checked before an answer
quiet_interval_s = 600         # nobody asks: a pass for edits every ten minutes
```

`query`, `aggregate`, `search` in the collections it names, and `read_body` then look how
old the data are that they read. Younger than `incremental_interval_s`, they answer at
once. Older, they have `trove-sync` read the edits of those collections, usually one
request each, wait two and a half seconds at most, and answer.

Where that was not done, the answer comes from the copy as it is, with `checked: false` in
`freshness` beside the age of the data: Notion or `trove-sync` did not answer in time, a
full pass of a collection is under way, the last check of it failed or Notion asked for
fewer requests a moment ago, the question is of more than three collections, `search`
names none, or it is of the pages outside databases, which no check reads. `read_body`
reads the page in Notion instead, and gives its copy, with `body_stale: true` and the
reason in `warning`, where that fails too, unless Notion refuses the page or a block in it
(403 or 404); for one in the trash the copy answers, unless that read meets a 403 for a page
above it.

After a pass that Notion did not serve (no network, a 5xx, a 429) the next one does not
wait for `quiet_interval_s`: it comes as without the key, until one goes through. So does
one after page bodies that Notion did not serve, to tell whether it is down.

What it changes besides:

- It needs `[write]`, whose socket the question goes through: without it neither
  `trove-sync` nor the server starts with the key.
- What only a full pass sees, a page deleted in Notion or a formula that changed with no
  edit of its page, comes with the full pass as before, checked or not.
- Whoever reads the database by another way than these tools, a script with `sqlite3` or a
  report, asks for no check: its data are up to `quiet_interval_s` old.
- A server of a version without the key does not start with it, and one that was already
  running asks for no check: restart `trove-sync` and the servers of sessions already open
  once the key is in.

### A field new in Notion

A question over a field the copy does not know has the schema of that database read first,
where `trove-sync` has [`[write]`](#writing-by-profile), with `quiet_interval_s` or without.
It waits two and a half seconds at most: a field added or renamed in Notion since the last
full pass is known at once. The schema of a database is read so once an
`incremental_interval_s` at most. The values of the field come with the full pass that
follows, and `freshness` says so until then. Without `[write]` such a field is refused until
the next full pass (`full_interval_s`).

### Keeping only the recent part of a database

Every database is kept whole. For one that grows without end, a log for instance,
name a date of it and how many days back to keep:

```toml
[[sources]]
name = "example_log"
data_source_id = "<the data source's id>"
window_field = "<property id>"       # the date the age of a page is counted by
window_days = 90                     # keep the last 90 days, and today
```

Both keys or neither: with one alone, neither `trove-sync` nor the server starts.
`window_field` is a property of type date; `window_days` is a whole number from 1 to
36500, and each source has its own. A page dated before the first day kept is left
out of the local database, one without the date stays, and nothing changes in Notion.
Answers from such a collection say `coverage: window`, with `window_start`. A write to
a page left out is refused `outside_window`.

`trove.toml` is read at the start: after a change of these keys restart `trove-sync`,
and the MCP clients, so that they start the server anew. With a longer window, or none,
the older pages come with a full pass, the second pass after the start at the latest;
it does not wait for `full_interval_s`. Until that pass has read the whole collection,
answers give the old `window_start`. With a shorter window the same pass takes the
older pages out of the local database. With a first window on a database that was kept
whole, answers say `coverage: window` at once, with a null `window_start` until that
pass ends: the older pages are still there.

With `[bodies]` on, the bodies of the pages that came back are read little by little,
between the passes and the last edited first. A body takes a request for each 100 of its
blocks, and as much again for every block that has others in it: at the default `rpm` of
60 that is up to about 60 short flat bodies a minute, and fewer the more nested blocks
they have. The bodies get a stretch after every pass, however long the pass took: up to
one `incremental_interval_s` worth of `rpm` requests, sent at `[sync] rps`. So a pass
can start late by that long and one request more: with `rpm` 60, an interval of 60 s and
`rps` 3, by 20 s. Later still when a body read empty has its page and the pages and
databases above it checked for the trash (up to 16 requests), and, out of it, is asked for
once more. A 429 on a body request
slows the sync as one on a pass does: the interval grows, once for a pass and the bodies
read after it, and the next pass begins no sooner than Notion asked (a wait of up to
300 s is kept). So a 429 late in a pause makes it longer, by one such wait at most. When
Notion answers 429, no body is read until the wait it asked for is over. In a pause
longer than the interval, as the one after a 429, the bodies get a new stretch every
interval, and go on at up to `rpm`. A body Notion refuses is tried again after 60 s,
then after twice as long each time, up to 6 hours, and the others are read meanwhile. So
is one it answers with a 5xx, with no JSON or not in time (10 s with no byte of it, or
30 s in all, three times), while the passes go through, but after 30 minutes at most,
for that may pass; where no pass of the last tick went through, or on a second page in a
row, that is taken for Notion being down, and the bodies wait for the next stretch. If
Notion then answers for another body, or none is left to ask for while the passes go
through, each of those pages is one it does not serve, and waits as such; not so where no
pass went through meanwhile. A connection that fails ends the stretch, for it may be the
network. Where it fails a second time in a row on the same page, with no more of the body
read in between and the passes going through, the page waits as after a 5xx. After a read
that failed no failed body is tried again for three times as long as its requests took,
or as `rpm` earns them in where that is longer: all the tries again take a quarter of
the time at most, and the rest is for the other bodies. Not so where connections fail:
the first failure of a page, one at another place of its body than the last, and the
first after an edit, a failure of another kind, a restart or an outage are not counted,
and what was left of the stretch is lost; any other at the same place as the last counts
at once, and the stretch goes on. A
sleep of the host, or hours with no network, are not counted. So where many pages are
not served each is tried less often, 70 of them about every three hours; a page edited
since is read without that wait. A
page that does not answer in time may hold the next pass by about half a minute (a
minute and a half where its answers come bit by bit), one page a pass at most. When the
passes themselves take longer than the interval, the bodies go slower than `rpm`: about
one stretch of them is read a pass. For the full `rpm`, set `incremental_interval_s` no
shorter than a pass and its stretch together; the stretch grows with the interval, so at
`rpm` 60 and `rps` 3 that is one and a half times the pass.

### Large databases, and many pages

Notion gives at most 10,000 rows to one query. A larger database is read whole all
the same, by several queries one after another, in the order its rows were created.
Two things to know of one:

- **More than 10,000 rows created in the same minute**, as an import may make them,
  cannot all be had: Notion gives no way to the rest of them. The other rows are
  read, but each full pass of that database ends in an error that names the minute
  (`full_error` in `inspect_sync`), and pages deleted from it are not noticed. Edits to
  the rows that can be read come with the full passes alone, every `full_interval_s`. A
  row of that minute past the first 10,000 is missing; one read before the minute had so
  many stays as it was then, and its edits do not come. For as long as that lasts, answers
  that read the database say `stale: true`, and `warning` says why. A window
  ([above](#keeping-only-the-recent-part-of-a-database)) that leaves fewer than 10,000
  rows of that minute lets the pass through.
- **A full pass of it takes long**: about 2 minutes for 10,000 rows. That is an
  estimate from the passes of one database, not a promise for yours; `started_at` and
  `finished_at` of its `full` rows in the table `sync_runs` give your own figure
  (`inspect_sync` shows the last ten rows of all).
  Databases are read one at a time, so the others get no edits meanwhile, and at the
  default `full_interval_s` (900) a database of some 75,000 rows would have full
  passes run one after another. For such a one raise `full_interval_s` (deletions are
  then noticed later), or give it a window.

The pages outside databases (`pages`) are found by Notion's search, which lists every
page the integration sees, the rows of databases too, and may cut a list at 10,000 as
well. The daily sweep then searches from both ends, the last edited and the first
edited. With more than about 20,000 pages in all the two do not meet, and the middle
of the list is not read:

- on a new installation the pages outside databases that lie there are missing from
  `pages` until someone edits them;
- later edits are read as usual, unless more pages than one search gives were edited
  since the last pass, as after a long time down: those in the middle are then missed
  until the next edit;
- a page deleted there is noticed late: at most `gone_check_max` (25) of the pages a
  sweep did not meet are asked about a day (`degraded` of `pages` counts the rest).

`full_error` of `pages` in `inspect_sync` says so and names the edit times between which
pages are not read. Where the page the first search ended at was edited or deleted before
the second came to it, `full_error` says instead that whether the two met is not known:
the list may have been read whole, and the next day's sweep looks again. Either way the
sweep's `full` row in `sync_runs` is not `ok`, and
`full_success_at` stays where it was. The databases themselves are not affected: their
rows are read by queries. To have the list whole, share less with the integration;
`[sync] exclude` does not shorten it.

`full_error` of `pages` may also say that new or edited pages are not read, for neither they
nor the page above can be read by id: the page above went from the answers, and Notion refuses
to give it and the pages under it, or fails on each read. Those pages, or their last edits,
are in no answer until it gives them. The error says how many they are and names one by its
id: see that it is shared with the integration, or move it from under that page. Trove looks
for them again after `full_interval_s`, then after twice as long each time, a day at most
(or `full_interval_s`, where that is longer). A page Notion gives again comes with the next
such look, as long as Notion answers fewer than five of those pages with an error of its own
(HTTP 5xx), no more than 25 are to be read by id, and neither a 429, nor the network, nor
anything else that is not of one page breaks the look off; otherwise it comes when its turn
does, with no term to it.
`stale` is not true for it; where it lasts for more than two days, the `warning` of an answer
from `pages` says too that no full pass has passed, and why.

A page outside databases goes with what is above it late, and comes back with it late.
Read by id, Notion serves a page under a row in the trash while the row is; whether search
lists it so has not been checked, and Trove takes what search lists, so it learns that the
page went from the row: once the row is marked gone in the trash (a full pass of the
database finds it there, or a `trash_page` of Trove's sent it), the next sweep of the
pages outside databases marks the pages under it gone. That sweep waits a minute after the
row was found gone (search lists the change only some seconds later) and `full_interval_s`
after the last sweep, longer after failed ones, and as long, up to a day, while the pages
of the paragraph above cannot be read; a restart of `trove-sync` in between leaves it to
the daily sweep, unless Trove itself sent the row to the trash. Until then those pages are
answered as live.

The pages under a page outside databases and those in blocks of a body go and come back
with a sweep as soon as that where Trove itself wrote it: a `trash_page`, a
`restore_page`, a `delete_blocks` of a page or a database, or the `revert` of one, its
answer lost too, and with `trove-sync` restarted since. So do those under the rows of a
whole database after a `trash_database` or a `restore_database`, if Notion serves them in
the trash with it: that was checked on a wiki database. Where a person trashed the page
above in Notion, they go at the daily sweep instead, a day after the last one and longer
after failed ones: search does not list them again, and that sweep finds the page above in
the trash and marks the pages under it in the same pass.

One sweep reads by id at most `gone_check_max` (25) of the pages search did not give it.
Where more than that went at once, the rest are answered as live until the daily sweeps
after it have read them.

A page moved in Notion into a database Trove has not found yet, one made since the last
full pass, may be in no answer for a time: Trove learns that the page left its old place
before it knows of the new one. The next full pass (`full_interval_s`, 15 minutes by
default) finds the database and gives the page there. `read_body` says of such a page that
it may have been moved where the sync does not read.

### Watching the sync

Trove sends no signal of its own. Whether the sync works is told in three places.

**In every answer from the copy**, in `freshness`. `stale` is true when the last pass of
a collection the answer reads failed, or its data is older than `[sync]
stale_after_minutes`, and `warning` says why; a database confirmed gone is not counted
([how](#four-things-it-refuses-to-fake)). `full_error` is why the last full pass failed:
edits may come in all the same, so `stale` can be false beside it, but what was deleted
is not noticed. Where Notion refused the database itself, as one in the trash, and has
answered for its edits since, `full_error` is empty again before the next full pass. Where it
answered between two full passes it refused, the refusal may be of the full pass alone, and
`full_error` stays until one passes. So it does where that is not known: `trove-sync` keeps
one record an hour (UTC) of its passes that found no edits, and such a pass before the last
refusal and another after it, in the same hour, are one record.
A sync that works makes `stale` true too, and `warning` says so: after the properties of a
database change (`schema changed at`), and for a database new to the sync (`no successful
sync pass yet`), until a full pass has read all its pages. That pass is under way or the
next to begin, so this lasts about as long as your full passes take.

`checked: false` is there only with [`quiet_interval_s`](#reading-notion-when-you-ask), in an
answer whose data were due a check and got none. `inspect_sync` asks for no check: with that key
its `freshness` may be up to `quiet_interval_s` old, and a pass more, in a healthy sync.

**In `inspect_sync`**, for a check that runs by itself: a script of yours that is an MCP
client calls it every few minutes and raises the alarm when `freshness.stale` stays true
for some minutes longer than your full passes take, when `freshness.full_error` is set,
when `problems` names something new, or when the call is refused or not answered. A
database put in the trash, or no longer shared, keeps `stale` true until it is confirmed
gone ([when](#four-things-it-refuses-to-fake)), which may be longer than that and raise
the alarm. The `freshness` of `inspect_sync` is that of the databases. The pages outside
databases have theirs in `sync_state`, under `pages`: `attempt_error` and `full_error`.
While no sweep of them has passed yet they are not read at all, and after one that
failed the next is due in `full_interval_s`, doubled for each failed one in a row, an
hour at most.

Where the sync keeps page bodies (`[bodies]`), `sync_state` of each collection also says
how they stand: `bodies_pending` is how many pages wait for theirs to be read,
`bodies_first_done_at` when none was left to be read a first time, and `bodies_sweep_at` when
the weekly sweep last queued any. All three are `null` until its bodies were first queued.

**In the service manager**, whether the process runs and how often it was started again:

```bash
launchctl print gui/$(id -u)/com.example.trove-sync
```

```bash
systemctl --user show trove-sync -p ActiveState,NRestarts,ExecMainStatus
```

The first shows `state`, `runs` and `last exit code`. A `trove-sync` that ends at every
start is seen here, and in its log with the reason.

A `trove-sync` that failed or was killed is told in `warning` of every answer from the copy
and in `problems` of `inspect_sync` at once, with the reason where it could leave one: the
first since it last worked, and the last if that is another. The reason names no path and
quotes nothing the database holds: `internal error` with a kind of error means that the rest
is in the log alone. The line goes once the sync, started again, has gone through a whole
round, the page bodies read in it included; if it was asked to stop before that, the line
says that too. `stale` stays false until the data is older than `stale_after_minutes`.

One failure `freshness` does not tell, for the databases known already are read as before:
the search for new ones, made at the start and at each full pass. While the last search
is a failed one, `problems` in `inspect_sync` has a line for it, with the time and the error,
and a database shared with the integration since is not synced. The line goes with the
next search that goes through. Where the sync has no database to read and the pages
outside databases are left out, `inspect_sync`, `describe`, `search` and `list_writes` are
refused, and the refusal names that error.

**When Notion no longer accepts the token**, revoked or replaced in Notion, the answers from
the copy go on, with `stale` true, and what is read or written in Notion is refused
`notion_error`, but for a body the sync keeps: `read_body` without `with_ids` gives that copy,
marked `body_stale`. `warning`, those refusals and the log of `trove-sync` say `401` and what to
do: check the secret of the integration, put a valid one in the variable `[sync] token_env`
names (`TROVE_NOTION_TOKEN` by default), where the service of `trove-sync` takes its
environment from, and restart `trove-sync`. It reads the token only as it starts. The server
needs no restart. Once Notion has accepted a token, an answer that still quotes the `401`, as
those of `pages` may until the pages outside databases are searched again, says so in place
of what to do.

**How old the data of a healthy sync may get.** After a 429 the passes begin twice as
far apart, 120 s at the least, and twice that after each round of them that meets
another, up to 480 s (`backoff_floor_s`, `backoff_cap_s`) but never closer than
`incremental_interval_s`, and `incremental_interval_s` apart again 600 s after the last
429. With `[bodies]` on, a 429 late in such a pause adds the wait Notion asked for, up to
300 s: about 780 s in all, more where `incremental_interval_s` is over 480, and the next
pass on top of it, with waits of its own if it meets a 429. So keep
`stale_after_minutes`, and any limit of your own, at 15 minutes at the least, and higher
by as much as your full pass takes over two minutes. A full pass makes a request for each
100 pages, more where values are long, and no more than `rps` a second: at 3 a second,
30,000 pages are 100 seconds at the least, and longer where Notion answers slowly. The
log says how long yours takes (`full pass done`).

### One sync on a database

A second `trove-sync` on a database another one works on is refused before it touches
it, by whatever path or symbolic link it was given:

```text
trove-sync: another trove-sync (pid 4242) is at work on /path/to/trove.db; stop it first
```

The first goes on. The lock is on a file beside the database, `trove.db-sync.lock`, and
ends with the process that took it, a `kill -9` included: the file stays, holds nobody
up, and is not to be deleted while a sync runs. A sync whose lock file was deleted ends
with 2 before its next round, or once asked to stop, for another may have begun: started
again, it takes the lock, or says who has it. Until then the two work side by side, for a
pass and the pause after it at the most (*Watching the sync*, "How old the data of a
healthy sync may get").

Clients and the server never meet the lock. Beside it lies `trove.db-sync.state`, by which the
answers tell whether the sync runs and why it last failed. It has the mode and the group
of the database, but is never open to all, and is always 4,096 bytes, so that a full
disk takes it.

Two things the lock does not stop:

- a `trove-sync` of 0.3.2 or older, which knows no lock: stop it before you start
  another;
- the `sqlite3` command line tool: stop the sync before you change the database by hand.

A database whose file has another name too, a hard link, is refused by either name: the
lock goes by the name. Find the names, from the top of the volume the database is on, by
the path the refusal gives: `find` may not follow a `db_path` that is a symbolic link.

```bash
find /path/to/volume -samefile /path/to/trove.db
```

Stop every `trove-sync` and the clients, and copy the file and each `-wal` beside its
names to another directory. Then see which `-wal` holds anything. One of 0 bytes counts
for nothing: a client that only reads leaves it.

```bash
ls -l /path/to/trove.db-wal /path/to/other.db-wal
```

- **None does, or the one beside the name in `db_path` alone:** leave the file that name,
  and delete the others. With only another name left the sync finds no database, and makes
  a new one, without the journal of writes.
- **One beside another name alone** (`other.db-wal`): a sync that worked by that name was
  killed, and its last writes are in there. Leave the file that name, with its `-wal`, put
  it into `db_path`, and delete the others.
- **More than one:** each has the last writes of a sync of its own, and they cannot be put
  together. For each such name put a copy of the file and of that `-wal` into a directory
  of their own, under that name, and ask it:

  ```bash
  sqlite3 /path/to/copy/other.db "PRAGMA integrity_check; SELECT count(*), max(created_at) FROM writes;"
  ```

  Leave the file the name whose copy says `ok` and has the later writes, with its `-wal`,
  as above; keep the copies, for the last writes of the other are there alone. If none says
  `ok`, go by [A damaged database](#a-damaged-database).

A hard link is no copy, for the sync changes the file under both names: make a copy with
`.backup` of `sqlite3`.

With `[write]` it holds a lock on a file beside the socket too, `<socket>-sync.lock`:
a sync whose socket is taken by another, or cannot be made, does not start. Both locks
are the account's that first ran the sync, and no other's to open, and the state is no
other's to write: when the sync is to run as another account, stop it, then give that
account the three files, or delete them.

`trove-sync` ends with one of these codes:

| code | why | what it says |
|---|---|---|
| 0 | asked to stop (SIGTERM, SIGINT) | |
| 1 | it failed: SQLite did (damage, no space left to write the database, an error of reading or writing, another program that kept the database locked for over 5 s), or an error nobody foresaw | a traceback |
| 2 | the config, the database, the write socket or the SQLite it runs on did not let it begin: a key it does not take, no directory for the database, a directory or a symbolic link to no file in its place, a database file with a hard link, no right to it or to its lock file, a disk too full to make the lock file, a newer schema, a damaged version of the schema or a table lost, the database of another program, a file system with no locks, another `trove-sync` at work; a `[write] socket` that another `trove-sync` takes writes on, or that cannot be made; `[bodies]` on with a SQLite that cannot build their index (before 3.43); or the lock file of the database was deleted as it worked | one line, after what it logged before |

Asked to stop, it gives up the request to Notion it waits for, but for a write it has
sent: that one has 10 s more for its answer, and may have landed if none comes
(`outcome_unknown`). So give it 20 s to end before it is killed, as launchd does by itself.

The server, `trove`, ends with 2 too when it cannot begin, and says why in one line on
stderr: no config, a key it does not take, no database.

Let the service manager start `trove-sync` again after 1 and 2 alike: a volume that was not
mounted yet is a 2 as well.

### Backing up

The pages in the database can be read from Notion again. The journal of writes is nowhere
else, and without it `revert` cannot undo what was written. So back up the database if you
write through Trove. `trove-sync` may go on meanwhile:

```bash
(umask 077 && sqlite3 /path/to/trove.db ".backup '/path/to/trove-backup.db'")
```

```bash
sqlite3 /path/to/trove-backup.db "PRAGMA integrity_check; SELECT value FROM sync_meta WHERE key = 'db_schema';"
```

The second prints `ok` and the schema. `no such table: sync_meta` means that the first was
given a wrong path.

**Do not copy the file with `cp`** while `trove-sync` runs: what it wrote last lies in
`trove.db-wal`, and the copy of `trove.db` alone may be an empty database. `trove-sync`
starts on such a copy as on a new one, with one warning in its log, and the journal is gone.

The copy is as large as the database and as private: only your account can read it. Keep
with it:

- `trove.toml` and the profile file;
- the file of the service, and the settings of your clients;
- the secret of the integration, in a place for secrets.

Leave out `trove.db-wal`, `trove.db-shm`, `trove.db-sync.lock`, `trove.db-sync.state`, the
write socket and its `-sync.lock`: Trove makes them anew.

**To put a copy back**, stop `trove-sync` and the clients first:

```bash
sqlite3 /path/to/trove.db ".restore '/path/to/trove-backup.db'"
```

`sqlite3` does this under a `trove-sync` that runs too, and does not warn: a write under way
then is left with no row in the journal. Then start `trove-sync`: it reads from Notion what
was edited since the copy. What was written through Trove after it stays in Notion, but its
rows are gone: `revert` cannot undo it, and a repeat with its `idempotency_key` may make a
second page or comment. New writes take the numbers of those rows: do not `revert` by a
`write_id` noted after the copy was made.

### Moving to another machine

**Let one machine alone go on with the database.** Two that work on copies of it grow apart:
the same `write_id` is then one write here and another there, so a `revert` may undo the
wrong one, and a repeat with an `idempotency_key` the other machine used may make a second
page. For a second machine beside the first, do not copy the database: give it an
integration of its own and let it read Notion from the start.

1. **On the old machine stop `trove-sync` and the clients**, and take the service off, so
   that it does not start again at the next login: `launchctl bootout
   gui/$(id -u)/com.example.trove-sync` and delete its `.plist`, or `systemctl --user
   disable --now trove-sync`.
2. **Make a copy** of the database and of what goes with it ([Backing up](#backing-up)).
   Made before the stop, it may lack the last writes.
3. **On the new machine** make the directory and `env`, as in step 2 of the
   [quick start](#quick-start). Put the copy where `db_path` says, under that name, and
   `trove.toml` and the profile file in their places. Keep the same integration and its
   secret: Trove knows by it which pages it made itself.
4. **Set right what names the old machine:**
   - in `trove.toml`: `db_path`, `[write] socket` and `profiles`, where they are absolute,
     and the names of accounts in `[write.accounts]`;
   - in the profile file: `roots` and `upload_from`;
   - in the service and the clients: the path of `uvx`, `TROVE_CONFIG` and `TROVE_DB`.
5. **Start `trove-sync`**, see `full pass done` in its log, then
   [add the server](#connecting-a-client) to the clients. `list_writes` shows the writes
   made on the old machine, and `revert` undoes them as before.
6. Once all works, delete the database, `env` and the copy of step 2 on the old machine, and
   that copy wherever else you put it on the way: they hold the same private data.

## A damaged database

`cannot be read` alone does not mean damage. In two cases the database is whole, and is not
to be moved or made anew:

- `unrecognized option: "contentless_delete"`: the server runs on a SQLite older than 3.43
  ([SQLite for page bodies](#sqlite-for-page-bodies));
- `disk I/O error`, with `trove-sync` ended and the disk full: free some space, and start
  `trove-sync` if the service manager does not.

The log of `trove-sync` ends with `database disk image is malformed` or `file is
not a database`, it ends with 1 at every start, and calls of the server are
refused with `cannot be read`, the same words and `it is damaged` once they read a damaged
place. Or it ends with 2 and says `it is damaged`, where the version of the schema or a
whole table is lost.

The pages and their bodies are a copy of what is in Notion, and the sync reads them
anew. The journal of writes is nowhere else: without it `revert` cannot undo an
earlier write, and a repeat with its `idempotency_key` is not recognised and may make
a second page or comment. `/path/to/trove.db` is your database; run the commands as
the account that runs `trove-sync`.

1. **Stop `trove-sync`** and the clients, and look. A whole database answers `ok`,
   and then it is not the file that is at fault, unless `trove-sync` said `it is
   damaged`: this looks neither at the version nor for a lost table, so go on:

   ```bash
   sqlite3 /path/to/trove.db "PRAGMA integrity_check;"
   ```

2. **Move it aside**, with the two files that may lie beside it. They belong
   together, and it is as private as before. Delete nothing yet:

   ```bash
   (umask 077 && mkdir /path/to/damaged && for f in /path/to/trove.db /path/to/trove.db-wal /path/to/trove.db-shm; do [ ! -e "$f" ] || mv "$f" /path/to/damaged/; done)
   ```

3. **Put a new one in its place.** First an empty file with the mode and the group of
   the one before, or an account that reads the database by its group (a client that
   runs as another user) no longer can. `cp` copies the whole file before it is
   emptied, so the disk needs as much free space as the damaged database takes:

   ```bash
   (umask 077 && cp -p /path/to/damaged/trove.db /path/to/trove.db && : > /path/to/trove.db)
   ```

   If you have a copy made by `.backup` with the version you run or an older one, put
   it back; the sync then reads what was edited since:

   ```bash
   sqlite3 /path/to/trove.db ".restore '/path/to/your-copy.db'"
   ```

   With no copy leave the file empty: the sync makes a new database in it.
4. **Start `trove-sync`** alone, and wait until its log says `full pass done` for
   each database of yours (the pages outside databases, `pages`, may be read whole
   only the next day). If you use no writes, start the clients: you are done.
5. **Take the journal out of the damaged file**, with `trove-sync` stopped again:

   ```bash
   (umask 077 && sqlite3 /path/to/damaged/trove.db .recover | sqlite3 /path/to/damaged/recovered.db)
   ```

   It may print `defensive off`: that is a setting of `sqlite3`, not an error.

   ```bash
   sqlite3 /path/to/damaged/recovered.db "SELECT count(*), min(created_at), max(created_at) FROM writes;"
   ```

   `no such table: writes` means that nothing can be read out of it (its first page
   is gone, say): the journal is lost. Otherwise see how many of the rows
   have a number (`id`) or an `idempotency_key` that a row of the new database has too:

   ```bash
   sqlite3 /path/to/trove.db "ATTACH '/path/to/damaged/recovered.db' AS old; SELECT count(*), min(o.id), max(o.id) FROM old.writes o WHERE EXISTS (SELECT 1 FROM writes n WHERE n.id = o.id OR n.idempotency_key = o.idempotency_key);"
   ```

   If it says `0||`, none has: copy them. This copies all or, with
   `UNIQUE constraint failed`, none:

   ```bash
   sqlite3 /path/to/trove.db "ATTACH '/path/to/damaged/recovered.db' AS old; INSERT INTO writes SELECT * FROM old.writes; SELECT count(*) FROM writes;"
   ```

   If it says any other number, that many are in the new database already (they came
   with your copy, or you have run this step before), or it has taken other writes since.
   See which: a row this lists is another write under an old number.

   ```bash
   sqlite3 /path/to/trove.db "ATTACH '/path/to/damaged/recovered.db' AS old; SELECT o.id, o.created_at, o.op, o.target_id FROM old.writes o WHERE EXISTS (SELECT 1 FROM writes n WHERE (n.id = o.id OR n.idempotency_key = o.idempotency_key) AND (n.id, n.created_at, n.op, n.target_id) IS NOT (o.id, o.created_at, o.op, o.target_id));"
   ```

   **The rows it lists cannot be copied, and must not be reverted by these numbers**: a
   `revert` of such a number undoes the new write that has it now. Keep the list. The
   rest are copied by:

   ```bash
   sqlite3 /path/to/trove.db "ATTACH '/path/to/damaged/recovered.db' AS old; INSERT OR IGNORE INTO writes SELECT * FROM old.writes; SELECT count(*) FROM writes;"
   ```

   Take nothing else from `recovered.db`: what it lost would go unnoticed, and the
   sync has read the rest from Notion.
6. **Start `trove-sync`** and the clients. For seven days `problems` of `inspect_sync`
   says that the database was made anew. Delete the damaged file once you need it
   no more: it holds the same private data.

## What stays stable

From 1.0 on, Trove follows [Semantic Versioning](https://semver.org/) for what is
listed here. Everything else may change in any release.

**Covered:**

- **Tools**: their names, the names and meaning of their arguments, and the keys of their
  answers, those of the rows of `sync_state`, `sync_runs` and `writes` too.
- **Config**: the keys of `trove.toml` and of the profile file, their meaning and defaults,
  the place of `trove.toml` where `TROVE_CONFIG` is not set (`~/.config/trove/trove.toml`),
  and the environment variables `TROVE_CONFIG`, `TROVE_DB`, `TROVE_NOTION_TOKEN`,
  `TROVE_PROFILE`, `TROVE_CALLER` and `TROVE_SYNC_VERSION`.
- **Items**: the keys `query` gives every item beside its properties (`id`, `url`,
  `created_time`, `last_edited_time`, `archived`, `version`; where `fields` is given, `id`,
  `version` and, of those it names, `icon` and `parent` among them, the ones Trove has read
  for the item), and the form of a value for
  each type of property.
- **Refusal codes**: those in [the table](#refusal-codes).
- **Commands**: `trove`, `trovemcp` and `trove-sync`, their options and exit codes.

**Not covered:**

- Text written for people: `warning`, `degraded`, the message after a refusal code, the
  descriptions of tools, the log.
- The tables of the database, and what `trove` and `trove-sync` say to each other over the
  socket. Read the data through the tools, and run both programs at one version. The commands
  over the file that this README gives are right for its own version.
- What `sync_meta` in `inspect_sync` holds, but for `sync_version`, the version `TROVE_SYNC_VERSION`
  gives: that key stays.
- The default of `[sync] notion_version`: it goes with the version of the Notion API that
  Trove is written for.
- What belongs to Notion: the names of your properties and options, and what its API gives or
  refuses.
- What is inside `notion_request`, the request a `dry_run` shows: it goes with the version of
  the Notion API.
- The keys inside `api_limits` of `describe`: each names something the Notion API cannot do,
  and goes when the API can.
- `[hosts.<name>]` and `TROVE_HOST`, the form of 0.3: 1.0 will refuse the table
  ([above](#the-config)).

**What counts as breaking**: something covered is removed, renamed or given another meaning;
a value changes its type; a default changes so that the same config or call does something
else; an optional argument becomes required.

**What does not**: a new tool, optional argument, answer key, config key, option of a command
or refusal code. So pass over keys you do not know, and treat a code you do not know as a
refusal. A config with a new key does not start an older version.

**Deprecation.** An old name or setting works beside the new one for at least one minor
release, and the changelog marks it **Deprecated** there. It is removed only in a major
release.

**The exception is security.** A fix for a security hole may break any of this at once, in any
release. The changelog says so, marked **Breaking**.

**The database** only moves forward: a newer `trove-sync` takes the database of any older
version. The way back is a copy made before the upgrade ([below](#going-back)).

## Upgrading

A newer `trove-sync` moves the database to its schema when it starts, and
nothing moves it back: the way back is a copy made before. Below, from `v0.1.0`
(schema 10) to `v0.5.0` (schema 13); `/path/to/trove.db` is your
database, your `db_path` (`TROVE_DB`, if you set it). The copy takes
the `sqlite3` command line tool.

1. **Read the [changelog](https://github.com/breakneck-git/trovemcp/blob/main/CHANGELOG.md) first**: every entry marked
   **Breaking** between your version and the new one. In 0.2.0:
   - without a `[write.accounts]` table only the account that owns the profile
     file writes. If another account writes through the socket, add the table
     (see *Writing, by profile*), but only once the new version is installed
     (step 3): with that table in `trove.toml` neither the `trove-sync` nor the
     `trove` of 0.1.0 starts. With the table, only the accounts it names write,
     including the owner of the profile file: name that one too if it writes;
   - `trove-sync` with `[write]` does not start on a system whose kernel cannot
     tell which account connected (neither `LOCAL_PEERCRED` nor
     `SO_PEERCRED`);
   - a `revert` that would trash a page is refused `version_conflict` if its
     fields or body changed after the write, and always for a page made from a
     template or a `create_page` or `restore_page` made before the upgrade: use
     `trash_page`;
   - a `revert` that would restore a page is refused `version_conflict` if its
     fields changed in the trash: use `restore_page`;
   - a value on `id` (`eq`, `in`, `not`, `not_in`) that is no page id is
     refused.

   In 0.2.1:
   - `trove-sync` with `[write]` does not start on a system other than Linux and
     Android whose only way to ask who connected is `SO_PEERCRED` (OpenBSD among
     them). To keep the sync running there, take `[write]` (and
     `[write.accounts]`) out of `trove.toml`: without it the sync runs as before.
     A client that sets `TROVE_PROFILE` has to stop setting it then, or its
     server does not start.

   In 0.2.3:
   - `coverage` and `[sync] window_days` are no keys any more: neither `trove-sync`
     nor `trove` starts with them in `trove.toml`, and the message says what to write
     for each source. A source that had `coverage = "window"` takes `window_days` of
     its own beside its `window_field`, the number that stood in `[sync] window_days`,
     or 7 if none did; or delete `window_field` too, and it is kept whole. Delete
     `coverage = "full"` and `[sync] window_days` wherever they stand, and a
     `window_field` in a source that was kept whole. The changelog has the table.
     Put `window_days` into a source only once the new version is installed (step 3):
     the older one does not start with it.

   In 0.3.0:
   - the server reads only a database at schema 13: start `trove-sync` (step 4)
     before the clients. It then reads every page body again, at the pace of
     `[bodies]`;
   - a `data_source_id` or an `exclude` entry that is no Notion id is refused: neither
     `trove-sync` nor `trove` starts with it;
   - `[sync] writes_keep_days` is a new key. Put it in only once the new version
     is installed (step 3): neither `trove-sync` nor `trove` of 0.2.5 starts with it.

   In 0.3.2, with no key of `trove.toml` changed:
   - `aggregate` by a relation into a database Trove syncs that `[sources.relations]`
     does not name gives the titles of the related pages as group keys, where it gave
     their ids;
   - some questions that were answered with nothing, or by the raw text, are refused
     with the reason: a range of dates on a path, or on a field that is no date and
     holds an object or a list; a name on a relation into a database Trove does not
     sync; a lone value on a date, and two dates in `group_by` with a `bucket`,
     where `trove.toml` does not declare the date.

   In 0.4.0:
   - before you delete anything from `trove.toml`, as several of the points below ask,
     keep a copy of it for the way back:

     ```bash
     cp -p /path/to/trove.toml /path/to/trove-before-upgrade.toml
     ```

   - a rollup that shows a relation of another page is read by title with nothing in
     `[sources.relations]`, where Trove syncs both databases: a condition on it takes a
     title, and `aggregate` gives titles. Where the collection of the pages is not known, a
     condition by name is refused, where it found nothing, and `aggregate` gives page ids.
     What `[sources.relations]` declares still wins
     ([The roles of fields](#the-roles-of-fields));
   - a condition on who created or last edited a page takes a name, and its `contains` a
     part of the name or a whole id, not a part of one. A rollup of people is compared by
     id alone: a name there is refused, where it found nothing. Give the id, or, where Trove
     syncs the database the rollup reads, ask the people property there by a path through
     the relation: `{"Place.Owner": "Ada Corran"}`;
   - of a person or a bot Trove keeps and answers `object`, `id`, `name` and `type` alone:
     the avatar, the email address and what Notion says of a bot's owner, their address
     too, are gone from `verified_by` of a verification and from `before` and `after` of
     `list_writes`. They are also gone from the `notion_request` that `revert(dry_run=true)`
     shows where it puts back a text, or the title or the description of a database, with a
     mention of a person or a bot. The first start of
     `trove-sync` takes them out of the rows already written, which may take a minute on a
     large database. If you read the address there, take it from a property of the type
     email, which is kept as it is, or ask the Notion API for the user by the id, with an
     integration that has the right to read email addresses
     ([What is kept of a person](#how-writes-behave));
   - the tools `project_dossier` and `briefing` are gone: delete `[dossier]`,
     `[briefing]` and every `[[briefing.sections]]` from `trove.toml` before you start
     the new version, for with any of them neither `trove-sync` nor `trove` starts; the
     refusal names `[dossier]` and `[briefing]`, and not the sections, which are to go
     with `[briefing]`. For the first, [ask what points at a
     page](#what-points-at-a-page). For the second, keep the sections as calls in the
     prompt or the skill that asked for the briefing: a section with a `group_by` is one
     call of `aggregate`, any other one of `query`. The arguments are the keys of the
     section, but for `title` and `state`, and beside a `group_by` for `fields`, `sort` and
     `limit` too: the briefing did not read them there, and `aggregate` does not take them.
     In place of `state = "active"` or `"closed"` put [a condition of your
     own](#live-items-and-finished-ones) into `where`; `"any"` just goes. In place of
     `"$today"`, or of your own text where the file set `[briefing] today_token`, write
     `"today"` in a condition on a date, and the date itself, such as `"2026-10-21"`, in
     one on a text, where `"today"` is a word like any other. A section took any
     `limit`, and gave every item without one: `query` takes 0 to 1,000, 50 without it,
     and pages on with `offset`;
   - Trove writes no files any more, and the command `trove-export-check` is gone: delete
     `export_dir` from every `[hosts.<name>]`, `export` from every `[[sources]]` entry, the
     one of `pages` too, and the table `[export]` before you start the new version, for
     neither `trove-sync` nor `trove` starts with any of them. The folder stays on the disk
     as the last export left it: **a program that goes on reading it gets old data with no
     word of it**, so move the program first, then delete the folder. Let a script of
     yours that is an MCP client ask `query` for each collection the program reads: an answer
     has at most 1000 items and stops at 100,000 characters (its first item comes whatever
     its size), so go on with `offset` until
     it has `count` of them. A file was of one moment, the parts need not be:
     [Tools](#tools) says how to tell;
   - the sync sends no heartbeat any more: delete `heartbeat_interval_s` from `[sync]`
     before you start the new version, for neither `trove-sync` nor `trove` starts with
     it. `TROVE_HEARTBEAT_URL` does nothing, and the log says so at each start. **A
     monitor that waited for the signal calls the sync down from then on**: put a check of
     your own in its place first ([Watching the sync](#watching-the-sync)), then unset the
     variable;
   - null among the values of `in` and `not_in` finds or leaves out the items with no
     value: a condition that has it may select other items than before. On `id` it is
     refused, as before: every page has one;
   - an empty test of a field, such as `{"Name": {}}`, is refused: leave the field out,
     or write `{"exists": true}`;
   - a condition that no value of its field can meet is refused, where it answered 0 or, with
     `not` and `not_in`, every item: `true` or `"5"` on a number, `1` on a checkbox, `contains`
     on either, a number or `true` on a text, a text on a place or on a date that a formula
     gives, a day with `eq` on `created_time`. The refusal says what to use;
   - `not` and `not_in` with an ID, such as `TK-10`, or with the name of a file leave those items
     out, where they kept every one;
   - `sort` by an ID, by a date that a formula or a rollup gives, by a relation, by people or by
     a rollup of several numbers has another order: read again from `offset` 0;
   - `aggregate` by `count` with a `value_field` is refused: leave the field out;
   - a range of dates on a field that is no date, such as a status, a number or a rollup,
     or a title or a text whose values hold no date, is refused: compare a date property,
     or look for a month in a text with `{"contains": "2026-10"}`. A title or a text with
     no value on any page answers 0, as before;
   - `state` of `query` and `aggregate` is gone, and with it `status_field`,
     `closed_status`, `archived_fields` and `archived_rollup` of `[[sources]]`. Delete the
     four from every source before you start the new version, `archived_fields = []` too:
     with one of them left nothing starts, as with the tables above. A call with `state`
     is refused, `invalid_value: query takes no state`. Ask by the fields themselves, and
     [write the condition down](#live-items-and-finished-ones) in the prompt or the skill
     that asks;
   - the sync fills no completion dates: delete `[sources.writeback]` and `[sync]
     writeback_max_per_pass` before you start the new version, for it does not start with
     them either. The changelog says what to do instead;
   - `db_path`, `incremental_interval_s` and `token_env` stand in `[sync]`, and
     `[hosts.<name>]` goes in 1.0. **Until you are sure that you will not go back to
     0.3.2, keep the file as it was**: 0.3.2 does not start with the new form, and the new
     version reads the old one, with a warning in the log at each start. Then turn

     ```toml
     [hosts.laptop]
     role = "primary"
     db_path = "trove.db"
     incremental_interval_s = 30
     integration = "Example"
     ```

     into

     ```toml
     [sync]
     db_path = "trove.db"
     ```

     and unset `TROVE_HOST`. If the file has a `[sync]` already, put the key there: TOML
     takes a table once. `incremental_interval_s` moves with it only if yours is not 30,
     and `token_env` if you have one. `role` and `integration` go: they do nothing. With several
     hosts, give each machine a file of its own;
   - a value of `[sources.date_fields]` other than `"start"`, `"end"` and `""` is refused:
     neither `trove-sync` nor `trove` starts with it in `trove.toml`;
   - a second `trove-sync` on a database is refused, with or without `[write]`: if you
     run two on one, keep one (see *One sync on a database*). It makes the lock file
     beside the database, so its account needs the right to make files there;
   - `trove-sync` ends with 2, not 1, when its database cannot be opened, or when
     `[bodies]` is on and its SQLite is older than 3.43: a service manager told to start
     it again after 1 alone has to be told 2 as well. For the second, run it on a Python
     whose `sqlite3.sqlite_version` is 3.43 or newer, or turn `[bodies]` off, which is
     enough where no newer SQLite has begun the index in this database;
   - `trove` ends with 2, not 1, when it cannot begin: no config, one it cannot take, no
     database, or with `TROVE_PROFILE` a profile file it cannot use;
   - the `revert` of a `create_view` is refused `version_conflict` where someone changed the view
     since: `delete_view` deletes it all the same;
   - an empty line inside a block of a body is refused, where it was written: take it out, or
     begin a new block. A block with more text than one write carries, as a person may make in
     Notion, is not written over by `replace_body` and `update_block`: edit it in Notion
     ([How writes behave](#how-writes-behave));
   - with `[bodies]` on, the sync builds the index of bodies again by itself (step 4), and
     `degraded` says so until it is done;
   - two keys are new, and 0.3.2 and older do not know them: `upload_from` of a profile, for
     `attach_file`, and `[sync] quiet_interval_s`, for
     [Reading Notion when you ask](#reading-notion-when-you-ask). Install the new version for
     `trove-sync` and the server (step 3), restart both, the servers of sessions already open
     too (step 4), and only then put the keys in. With `upload_from` in the profile file an older
     version takes the file for a broken one: every write is refused, and a server with
     `TROVE_PROFILE` does not start. With `quiet_interval_s` neither its `trove-sync` nor its
     server starts.

   In 0.5.0:
   - three tools have new names: `status` is `inspect_sync`, `writes` is `list_writes`,
     `comments` is `list_comments`. The old names are gone: change them in scripts, agents
     and permission rules. Their arguments are the same;
   - `list_writes` is offered only with a `[write]` table in `trove.toml`, and `search` only
     with `[bodies] enabled = true`. A rule or a script that names a tool which is not offered
     finds none;
   - some calls that 0.4.0 took are refused: a condition on `archived` that no page meets, such
     as `{"archived": true}`; a week with no day, such as `2026-W03`, as a date in a condition,
     in `since` of `list_writes` or in a write; a path of `attach_file` that leads into a folder
     of `upload_from` by a link outside it; an empty title of a database, in `update_database`
     and `set_title`; a name that another change of the same `update_schema` frees. The
     changelog has the rarer ones;
   - update `trove-sync` and the server together, and restart both, the servers of sessions
     already open too: between 0.4.0 and 0.5.0 the comments of a page are refused, and a 0.5.0
     server sends no file through a 0.4.0 `trove-sync`
     ([When the versions differ](#when-the-versions-differ));
   - `trove-sync` does not start on a database whose file has another name, a hard link: leave
     it one name ([One sync on a database](#one-sync-on-a-database));
   - the schema stays 13 and nothing is migrated. `trove.toml` and the profile file need no
     change, and have no new key;
   - with `[bodies]` on, `trove-sync` reads some bodies from Notion again, once: those with a
     numbered list, with a block shown as `<!-- notion:… -->` alone, or of a few rarer kinds
     the changelog names. They go between the passes, at `[bodies] rpm` at most: 1,000 flat
     bodies take about 17 minutes at the default of 60, nested ones longer. Until a body is
     read, `read_body` reads it from Notion where `trove-sync` has `[write]`, and otherwise
     gives the copy with `body_stale: true`;
   - with `[bodies]` on, it also builds the index of bodies again, with no request to Notion.
     The index before answers until then, and `degraded` says so. The database file may grow
     by that;
   - a file of 4 KiB, `<database>-sync.state`, appears beside the database: `trove-sync` says
     there why it stopped. It needs no copy and no care;
   - a write that 0.4.0 or older made is reverted as before, but for a few cases. Some that
     were refused still are, and some are refused now where the revert could take an edit of
     a person with it: the changelog names them.
2. **Stop `trove-sync`**, and see that it has ended before you start another: 0.3.2 and
   older know no lock, so the old one and the new one would both work on the database.
   Copy the database, as the account that runs it:

   ```bash
   (umask 077 && sqlite3 /path/to/trove.db ".backup '/path/to/trove-before-upgrade.db'")
   ```

   ```bash
   sqlite3 /path/to/trove-before-upgrade.db "PRAGMA integrity_check; SELECT value FROM sync_meta WHERE key = 'db_schema';"
   ```

   It prints `ok` and the schema, `10` for 0.1.0. `no such table: sync_meta`
   means the first command was given a wrong path: `sqlite3` takes a missing
   file for an empty database. The copy holds all the database holds; keep it
   as private.
3. **Install the new version for the server and the sync alike.** In a clone:

   ```bash
   git fetch --tags
   git checkout v0.5.0
   uv sync
   ```

   From PyPI, put the new version in every command that starts Trove, the clients' and
   the service's: `trovemcp@0.5.0`. A command with no version may have taken the new
   release already: give it one. Straight from git, put the tag there:
   `git+https://github.com/breakneck-git/trovemcp@v0.5.0`.
4. **Start `trove-sync`**, and restart the clients so that they start the new
   server.

### When the versions differ

- A server reads a database of schema 13 or later, as long as the sync that
  wrote it says a reader of the server's own schema is enough. So the server of
  0.1.0 reads a database that a later sync has migrated; a server that reads
  schema 13 (the icon and parent of each page) needs its own `trove-sync` to have
  started once on the database first.
- Otherwise it refuses: `sync database … has schema N, this server reads schemas
  A to B`, then what to do (start the sync of this version, or update the
  server). The server starts, and every call is answered so, with
  `TROVE_PROFILE` set too.
- An older `trove-sync` does not start on a database a newer one has migrated:
  `database schema 13 is newer than this code (11)`.
- 0.4.0 and 0.5.0 read each other's database: the schema is the same. What does not work
  while one of the two programs is still 0.4.0:
  - `list_comments` of a 0.5.0 server with a 0.4.0 `trove-sync`, and `comments` the other way
    round, are refused;
  - `attach_file` of a 0.5.0 server with a 0.4.0 `trove-sync` is refused `invalid_value`, which
    says that `trove-sync` is older; no byte of the file is sent;
  - with `[bodies]` on, a server takes no body the other version made for current: it reads
    the page from Notion, or gives the copy with `body_stale: true`, and `degraded` says that
    the index is not of its version yet.

### Going back

**To 0.4.0, leave the database as it is**, and `trove.toml` and the profile file too: the
schema is 13 there, and both files are read as they are. First undo with 0.5.0 what you want
undone of its writes: 0.4.0 may refuse the `revert` of some. Then stop `trove-sync` and the
clients, and go on to step 4: steps 1 to 3 are for older versions. Put the old names of the
three tools back in your scripts and rules. With `[bodies]` on, 0.4.0 reads every body from
Notion again, at `[bodies] rpm`, and builds its index again; until then `read_body` and
`search` answer as they do after an upgrade. Nothing reads `<database>-sync.state` there:
delete it or leave it.

1. First `revert`, with the version you have, what you want undone of an `attach_file`, of
   an `update_page` that wrote a list with a file Notion hosts, or of a write to a body with
   a numbered list that starts elsewhere than at 1 or is not counted in numbers: 0.3.2 and
   older refuse the revert of all three. Then stop `trove-sync` and the clients that run
   the server. 0.3.2 and older know no lock: see that the newer one has ended before you
   start one of them.
2. Make `trove.toml` one the older version reads, or it does not start. To the version
   you came from, put back the copy you made before you upgraded, and into it what you
   have changed since, but for `quiet_interval_s`:

   ```bash
   cp -p /path/to/trove-before-upgrade.toml /path/to/trove.toml
   ```

   With it 0.3.2 has again what 0.4.0 took out: `state`, the sections of
   `briefing`, `project_dossier`, the export and the completion dates, and the heartbeat
   once `TROVE_HEARTBEAT_URL` is set again. Set `TROVE_HOST` again too, if you unset it.

   With no copy, change the file by hand. 0.3.2 then starts, but without all of these
   until you write their keys anew: it offers neither tool, and `state="active"` gives
   the finished items too. Before 0.2.0, take `[write.accounts]` out, if you added it.
   Before 0.2.3, take `window_days` out of every source that has it, put `coverage =
   "window"` there beside its `window_field`, and the number into `[sync] window_days`.
   That is one number for all such sources, 7 without it: where theirs differ, take the
   largest, so that none loses pages it kept. Before 0.2.4, put in what may be left out
   since: `archived_fields` in every source but `pages` (`[]` if it has none),
   `integration` in every host (any label), and `TROVE_HOST` in the environment of the
   sync and of the server, with one host too; and in `[sync] timezone` write an offset
   such as `"+02:00"` in place of a zone name. Before 0.3.0, take `writes_keep_days` out
   of `[sync]`. For 0.3.2 or older, put `db_path`, `incremental_interval_s` and
   `token_env`, if you have it, out of `[sync]` into a `[hosts.<name>]`, the first two
   of which it must have, and `role = "primary"` beside them; with several hosts, `role
   = "replica"` into every other. Give every `[[sources]]` entry a `name` of `a-z`,
   `0-9` and `_` alone too, in the relations that point at it and in the profile file as
   well, and take `quiet_interval_s` out of `[sync]`.

   With the copy or without it, take `upload_from` out of every profile in the profile file
   for 0.3.2 or older, or it refuses every write, and its server does not start with
   `TROVE_PROFILE`.
3. **To 0.3.0, 0.3.1 or 0.3.2, leave the database as it is and go on to step 4.** Its
   schema is 13 there too: they open it, and the journal keeps every write, with its
   `revert` but for the three of step 1, which is refused and writes nothing. An
   `attach_file` that the newer version was killed in is `unknown` there, though its file
   may be on no page. A copy put back would only lose the writes made after it. The names
   `trove-sync` gave stay in it, `日本` too, and the profile file may go on naming them.

   To a version older than 0.3.0, put the copy of the database back, as the account that
   runs `trove-sync`:

   ```bash
   sqlite3 /path/to/trove.db ".restore '/path/to/trove-before-upgrade.db'"
   ```

   ```bash
   sqlite3 /path/to/trove.db "PRAGMA integrity_check; SELECT value FROM sync_meta WHERE key = 'db_schema';"
   ```

   Use `.restore`, not `cp`: `trove.db-wal` may still lie beside the database,
   and a file copied over it would be read together with it. See that `trove-sync` has
   ended first: `.restore` does not warn of one that runs, and a write under way then is
   left with no row in the journal.

   A database found since the copy is not in it, and the older version names it anew, in
   `a-z`, `0-9` and `_` alone: `日本` becomes `untitled`. Take such a name out of the profile
   file, from `create_options` too, or write the new one: while the file names what is no
   collection, it is refused whole, and no profile of it can write.
4. Install the version you came from (`git checkout v0.1.0`, `uv sync`; or its
   version or tag in every `uvx` command; PyPI has 0.2.2 and later) and start
   `trove-sync`. It reads from Notion what was edited since the copy, or since the
   newer one stopped.

0.1.0 does not check which account connected: back on it, whoever can open the
write socket writes again, with any profile of the file.

Where the copy of the database is put back, the journal (`writes`) goes back with it:
what was written through Trove after the copy stays in Notion, but its rows are gone, so
`revert` cannot undo it, and a repeat with its `idempotency_key` is not recognised and
may make a second page or comment.

## Tools

Which tools a client sees depends on the config: by default only the read
tools; the rest appear only when you allow them.

| tool | answers | offered |
|---|---|---|
| `describe` | what collections exist, their fields and types, what is truncated, what could not be read; per collection the Notion `data_source_id`, `schema_hash` and `properties` (type, the `options` of a select, multi-select or status, the `target` of a relation and of a rollup that shows one) for writing; `api_limits`, what the Notion API cannot do at any level (a write that asks for it is refused `api_unsupported`) | always |
| `query` | items from one collection, filtered, sorted, sliced; the page's own `icon` and `parent` when `fields` names them; the names of the people in them, in `people` | always |
| `search` | pages found by a text in their title or body across collections at once, each with a fragment of the text as it is read, without the signs of markdown; `window_start` names the collections kept only from a date on (`window_days`), whose older pages may be missing | with `[bodies]` |
| `aggregate` | the whole collection grouped and measured — counts, sums, extremes; the names of the people it is grouped by, in `people` | always |
| `inspect_sync` | how far behind the database is and what the last sync passes did | always |
| `list_writes` | the journal of writes made through Trove: one row a call that reached `trove-sync`, refusals and dry runs included. A call the server refuses before that has no row: arguments the tool's schema does not take, a tool not offered, no profile to write by (`forbidden`), a broken profile file (`config_invalid`), a daemon that cannot be reached (`sync_down`), a file `attach_file` may not or cannot send (outside the folders, hidden, a link, not there, empty, over 20 MiB, of an extension Notion does not list). What `trove-sync` itself refuses has a row, `forbidden` for a collection the profile may not write, or for an account the profile is not given to, included. A row keeps the `caller` the client names and the uid of the account that connected (`peer_uid`, as the kernel told it) | with `[write]` |
| `read_body` | the body of one page as markdown: the sync's copy while it is current (with `[bodies]` on), else read live from Notion (with `[write]`; without it only the copy answers); `with_ids` reads it live alone, refused `sync_down` without `[write]` or with the daemon down, and `body_not_kept` while the sync holds the body (the page or one above it is in the trash); a body read live while the page, or a page or a database above it, is in the trash, where Notion gives it empty, in part or not at all, is refused `body_not_kept`, naming what to restore, unless the sync keeps a copy of it, not one stopped too large: that copy answers, an empty one too, marked `body_stale`, and `with_ids` is refused `body_not_kept`. Where that live read meets a 403 for a page above, the call is refused `notion_error` instead: with a copy, without one and `with_ids` alike | with `[write]` or `[bodies]` |
| `list_comments` | the unresolved comments on one page, read live | with `[write]` |
| `list_templates` | the templates of one collection, read live | with `[write]` |
| `update_page`, `update_page_destructive` | changes properties or the icon of a page; the second may lose files Notion hosts, which the first keeps ([Files in a property](#files-in-a-property)) | profile: `write` |
| `create_page` | creates a page in a collection, with properties and a body | profile: `write` |
| `append_body`, `replace_body` | adds to or replaces a page's body from markdown | profile: `write` |
| `update_block` | makes one block of a page's body, as `read_body` with `with_ids` names it, the given markdown, and reads the body before the write only; a block inside a copy of a synced block belongs to the original's page and is refused, by `delete_blocks` too | profile: `write` |
| `delete_blocks` | sends blocks of a page's body, named as `update_block` names one, to Notion's trash with their children | profile: `write`, and `delete` where a block is or holds a page, `admin` where a block is or holds a database |
| `apply_template`, `apply_template_destructive` | adds a template's content to a page of a collection; the second erases the body first | profile: `write` |
| `attach_file` | puts a file of this machine at the end of a page's body, or last in a files property of it; at most 20 MiB, or what the Notion plan of the workspace takes where that is less ([Files from this machine](#files-from-this-machine)) | profile: `write`, with `upload_from` |
| `add_comment` | comments on a page or answers a thread | profile: `comment` (or `write`, `admin`) |
| `trash_page`, `restore_page` | moves a page to Notion's trash and back | profile: `delete` |
| `revert` | undoes one write from the journal ([What a revert does](#what-a-revert-does)) | profile: `write`, `delete` or `admin` |
| `update_schema`, `update_schema_destructive` | changes a collection's properties; the second may lose values, and names the files Notion hosts it loses | profile: `admin` |
| `update_database`, `create_database`, `trash_database`, `restore_database` | a database's title, description, icon and cover; a new one; to the trash and back | profile: `admin` |
| `list_views`, `create_view`, `update_view`, `delete_view` | the views of a collection | profile: `admin` |
| `move_page` | moves a page into another collection or under another page. Into a collection the properties it has that the collection lacks are added to that collection's schema unless `missing_properties` is `"omit"`; `dry_run` lists them (`adds_to_schema`, with the options of a select) | profile: `admin` where it is and where it goes |

`list_writes` is offered with `[write]` alone, though the database may hold a journal
without it. To read that journal from a server that does not write, add the table
([below](#writing-by-profile)): where the profile file it names is not there, the server
still only reads, and the socket need not be there either. `read_body`, `list_comments` and
`list_templates` are then offered too; what they read live is refused `sync_down` while no
`trove-sync` listens at the socket.

Answers from the copy carry an envelope: when the sync last succeeded, how old that
makes the data, and a warning once it has fallen behind, or the sync failed or is not
running. The block of each collection
has `degraded`, a list of what in it cannot be relied on: what a change of its schema took,
and how many pages missing from Notion the sync could not confirm as deleted.

A person in an item or a group is an id: in a people property, in who created or last
edited a page, and in a rollup of these. Beside the block of the collection `people`
says who they are:

```json
"people": {
  "<user id>": {"name": "Ada Corran", "type": "person"},
  "<group id>": {"name": "Editors", "type": "group"}
}
```

`query` and `aggregate` have it, with the people of the items or the groups they answer
and no others; an answer that holds no person has no such key.
`type` is `person`, `bot` or `group`, and `null` where Notion gave the id alone. The
names are those Notion gave with the pages, so guests and groups have theirs too; where
pages differ, the one read last stands, and a person renamed in Notion has the new name
after the next full pass. `name` is `null` where Notion gave none: the integration needs
*Read user information without email addresses*. `people` comes on top of the 100,000
characters the items of `query` stop at.

A condition of `query` or `aggregate` names a person either way, by the name or by the id:

```json
{"Owner": "Ada Corran"}
```

It works on a people property, on who created or last edited a page, and at the end of a
path (`Place.Owner`), with every operator a relation takes: `contains` finds a part of the
name, ignoring case, or a whole id, the others compare the whole name as it is written. A
group is found by its name too. A name that several people have finds the items of all of
them; the id finds one. The names are those of `people` above, so of one person renamed
the name read last is found, not the one before. An item that `not` or `not_in` keeps
though a person in it has no name is named in `undetermined`. Where Notion gave the
name of no person in the field, a condition by name, that of a group too, is refused and
says which right is missing; one by id is answered. A rollup of people is compared by id
alone, and a name there is refused.

`sort` by a relation goes by the titles of its pages, and by people by their names. The
names in one item are taken in the order of the alphabet, whatever the `order`. An item of
which no name is known comes after those with one, and an item with no value last, `asc`
and `desc` alike. Where the field has no names at all the items are in the order of the ids,
and `degraded` says why. A value left from before the field held ids, on a page not read
since, has no name: such an item stands after those with ids there too.

What a call may ask for is bounded, and past a bound it is refused with
`invalid_value` naming the bound: the text `search` looks for, and a
`{"body": {"contains": ...}}` in `query`, is 3 to 256 characters (the index
reads a text trigram by trigram, so a longer one takes longer in every
collection); `limit` of `query` is 0 to 1000 and of `search` 1 to 1000 (page
on with `offset`). Arguments of the wrong type are refused with
`invalid_value` too, naming the argument and why. A refusal repeats at most
the first 100 characters of a text the call sent.

What an answer carries is bounded too, and past a bound it says so rather than
refusing: the items of `query` and the rows of `list_writes` stop at 100,000
characters of JSON, sooner than `limit`, with `cut: "chars"` and where to page
on (`next_offset` for `query`, `next_before_id` to pass as `before_id` for
`list_writes`); the first item comes whatever its size. In the list of `list_writes` a
`before` or `after` of more than 2,000 characters is `null`, with
`before_cut`/`after_cut` and its length in `before_chars`/`after_chars`, and `after` of a
`replace_body`, or of a `revert` that wrote a body back, has `written_ids_cut` in place of
`written_ids`, the ids of the blocks it wrote at the top level;
`list_writes(id=...)` answers that row with both whole. One stored as more than 100,000
characters is not read for the list: it is `null` with `before_cut` whatever it would show, and
`before_chars` is the length of what is stored. One that is spoiled in the database, so
that it cannot be read, is missing from the row; one so long is `null` in the list with
`before_cut` all the same, and missing by `id`. Once a start of `trove-sync` has dropped it, it
is `null`, as where the write kept nothing.

A collection read in parts by `offset` may change between two of them: then an item is
missed or comes twice. To know that the parts are of one set, ask `inspect_sync` before the first
and after the last, and compare `data_rev` in `sync_state` of the collection: every change
of its items moves it. The same number, and nothing changed; another, and read again from
`offset` 0. Where the condition goes through a relation, by a title or a path, or `sort` is
by a relation, compare the number of the collection it leads to as well. The number does not tell of a body read
anew, which a condition on `body` may find or lose, nor of midnight, past which a day word
such as `"today"` is another day: read again from `offset` 0 then too.

### What a condition takes

`where` of `query` and `aggregate` maps a field to a test, and all of them must hold. A test
is a value or an object of operators, and of several operators all must hold too. A
condition that cannot work is refused, and the refusal says what to write instead; a
misspelt value finds nothing. The rest is read so:

**A value** alone, or under `eq`, is compared whole, case included: `{"Stage": "Printed"}`. It
is of the field's own type: a number for a number, `true` or `false` for a checkbox, a text
for a title, a text, a select or a tag, and for a formula or a rollup what the pages hold
there. One of another type is refused. A letter is one letter however it is typed (é as one
character or as two).

- An ID is written as Notion shows it, `{"Ticket": "TK-10"}`; one with no prefix by its number
  too.
- A file goes by its name, and `contains` takes the whole of it:
  `{"Files": {"contains": "plan.pdf"}}`.
- A verification goes by its state, `verified`, `expired` or `unverified`:
  `{"Verification": "verified"}`. A part is looked for in it as in any text, so
  `{"contains": "verified"}` finds `unverified` too. Who verified the page, and until when, no
  condition asks. A verification expires by the clock, which is no edit of the page: until the
  next full pass (`full_interval_s`), or an edit, the page is found as `verified` still.
- A value that is no one text, such as a place or a date that a formula or a rollup gives,
  takes `exists`, `null` and the whole object as the items give it. Write the object under an
  operator, `eq` or `in`: alone, its keys are read as operators and refused.
- `id` is the page's id, with dashes or without, in either case, in braces or after
  `urn:uuid:`. What is no page id is refused.

**No value** is `null`, `{"eq": null}` or `{"exists": false}`, and an empty text is no value
either; `{"not": null}` and `{"exists": true}` find the rest. In the list of `in` or `not_in`
`null` means the same: `{"in": [null, "Open"]}`. A list, such as tags, takes `exists` in place
of a `null` alone; a relation takes both.

**`not` and `not_in`** are the opposites of a value and of `in`. An item with no value passes
them. They compare whole values: a part of a title that `contains` finds passes `not`. On a
list they keep an item none of whose elements is that value.

**`contains`** finds a part of a text, ignoring case. On a list, such as tags, it takes one
whole element, case included. On a relation it takes a part of the title of a related page,
or a whole id. It is refused on a number and on a checkbox.

**A list** refuses a value alone, which would find nothing: use `contains`, or `in` for any one
of several. A list of tags, or of the ids of a relation or of people, given whole finds
the items that hold just those, in any order.

**Dates** take `before`, `after`, `on_or_before` and `on_or_after`, with a date, a time, or a day
counted from today: `today`, `today+7d`, `today-30d`, `start_of_week` (Monday), `start_of_month`,
`start_of_quarter`.

- Days are those of the sync timezone. A stored time is compared with a day as the day it
  falls on there, by the offset on that date: 23:30Z is the next day at +02:00. Two times
  are compared as instants, and a stored day is compared with a time as the start of that day
  there.
- The four are refused on what is no date, a number or a status for example, and on a date
  that a formula or a rollup gives: compare the property it is made from. A title, a text, a
  select or a text that a formula gives is compared where it is a date such as `2026-10-21`.
  Where pages hold values there and none is a date it is refused, and
  `{"contains": "2026-10"}` looks for a month; where no page has a value the answer is 0.
- Where a formula gives a date on some pages and a text or a number on others, the texts and
  the numbers are compared, and a month or a day written as `2026-10` or `2026-10-10` is
  refused.
- `created_time` and `last_edited_time` equal only a whole time, as the items give it. For a day
  use `{"on_or_after": "2026-10-21", "on_or_before": "2026-10-21"}`. `contains` looks for a part
  of its text, which is in UTC: where `[sync] timezone` is another, `degraded` says so.
- `archived` is `false` on every page, for one in the trash is in no answer. A test that no page
  meets, such as `{"archived": true}`, is refused: its 0 would read as an empty trash.

**A relation** is compared by the titles of its pages as well as by their ids, with every
operator but those of dates: `{"Author": {"in": ["Ada Corran", "Hal Brierley"]}}`.

- The id may be spelled in any way `id` takes; a text that is no id is compared as it is. A
  text of 32 hex digits that is the title of one page and the id of another finds both, and
  `not` leaves both out.
- A relation into a database Trove does not sync has no titles here: it takes ids, `null`
  and `exists`, and a name is refused.
- A rollup that shows a relation is read as one: by title where `describe` gives its
  `target`, else by id alone.
- People are compared by name in the same way ([above](#tools)).

**A path**, relations joined by dots, reads a field of the related pages: on reviews
`{"Manuscript.Author": "Ada Corran"}` is the author of the reviewed manuscript, and
`Manuscript.Author.Imprint` that author's imprint. It works in `where` and `group_by` only.

- A path reaches a set of values, for a manuscript may have several authors, and is read as a
  list, except that `contains` takes each value as the field at the end takes it: a part of a
  title, a text or a select, one whole element of a multi-select, a number or a checkbox whole.
- One that ends in a relation is compared as a relation is. A whole list is there the list of
  the titles or of the ids in the order the path meets them, those of each relation on the way
  in the order `query` gives them: a title once, and the id of a missing page after the titles.
- A date at the end of a path cannot be compared. A created or last edited time there is read
  as text: `contains` with a day in UTC, `eq` and `in` with a whole time.
- A page the database lacks hides what lies behind it, and its own id is no value of the path.

**`any_of`** keeps the items that meet any one of its conditions, and inside one all must hold:
`{"any_of": [{"Stage": "Printed"}, {"Author": null}]}`. It stands beside other fields, which must
hold too.

**`{"body": {"contains": "text"}}`** keeps the pages whose title or body holds the text, ignoring
case, where the sync keeps bodies (`[bodies]`) and their index is built; elsewhere it is
refused. No other operator is taken. The body is searched as it is read: give the words as they
are seen, not with the marks and backslashes of `read_body`. The text of a synced block, the
original or a copy, is not searched. A page whose body the sync has not read yet is not found,
not even by its title, and `degraded` counts it (`body_unread`); `contains` on the title finds it.
A page edited since its body was read is searched by the text of before, and `degraded` counts
those the condition may judge otherwise by the new one (`body_behind`). `body` is always the body:
a property of that name stays in the items, and `degraded` names it.

**`undetermined`**, there only when it is needed, names the items kept in doubt. A negation, or
`{"exists": true}` on a path, keeps an item though a link of it leads to a page the database
lacks, or a person in it has no name to compare: whether it meets the condition is not known.
`fields` are those of the condition it hangs on, `count` is of all such items, `ids` a sample of
them, and `truncated` says whether it is one. The id of a missing page or of a person with no
name is known all the same, so a negation of ids written as the items give them leaves no doubt
over it.

**`sort`** takes a field, not a path. A date goes by the date itself, one that a formula or a
rollup gives too, and an ID by its number; several dates or numbers of a rollup go by the
first, then by the next. Relations and people go by title and by name ([above](#tools)).

**`fields`** names what to give of each item. A field of a type Trove does not read is named,
with the reason, in `fields_not_returned`, and the others are answered; in a condition or in
`sort` such a field is refused.

**`icon` and `parent`**, the page's own, are given when `fields` names them, and are refused
everywhere else.

- `icon` is `null` where the page has none, else `{type: emoji, emoji}`, `{type: external, url}`,
  `{type: file or file_upload, url: null}` (Notion hosts the file, and its signed link is not
  given), `{type: custom_emoji, id, name}`, `{type: icon, name, color}` (one of Notion's own), or
  `{type}` alone for a kind Trove does not know.
- `parent` is `{type: data_source_id, id, database_id}` (`database_id` is `null` where Notion does
  not say it), `{type: database_id, id}` (a row of a wiki database), `{type: page_id or block_id,
  id}` or `{type: workspace}`.
- They are as the sync last read the page. A new icon comes with the next pass, and a new parent
  may come only with the next full pass, for pages outside databases with the daily sweep. A
  page whose icon or parent is not read yet has no such key, and `truncated` names the field.
- Where a collection has a property named `icon` or `parent` the property is given, and
  `degraded` says so.

### How aggregate counts

`item_count` is how many items the condition kept. What the groups leave out or count twice is
said beside it:

- `without_value`: items with nothing in the field, or in one of the two fields of a pair.
- `unresolved`: items whose links all lead to pages the database lacks. In a pair one such field
  is enough, and the item is not counted in `without_value` too.
- `partly_unresolved`, there only when it is not 0: items that have such a link beside one that
  leads somewhere. They stay in their groups.
- `counted_in_several_groups`, there only when it is not 0: items that a path put in more than one
  group, such as a review of a manuscript with two authors. A relation or a multi-select of the
  collection itself puts an item in several groups too, and has no such key.
- `undetermined`: as in `query`, items that a negation in `where` kept though a link of theirs
  leads to a missing page, or a person in them has no name.

`include_empty` adds the items of `without_value` and `unresolved` as one group with the key
`null`; the two counts tell them apart. With two fields there may be several such groups: in the
key of each `null` stands only for the field that is empty or leads to a missing page.

`group_by` takes a path of any length: on reviews `Manuscript.Author.Imprint` groups by the imprint
of the author of the reviewed manuscript. A path that ends in a date takes a `bucket`.

Pages of one title are one group. To tell them apart, ask for each by its id in `where`.
Every group is in the answer: a field with a value of its own on each page gives as many groups
as there are pages.

### What points at a page

Everything that points at one page, the requests and the log of a place for example, is
one `query` a collection, by the id of the page:

1. `describe` names in `properties` the relations of each collection, and in `target` the
   collection each points at: `Place` of `example_db` has `example_places` there.
   A rollup with a `target` points there too, through another page.
2. For each such relation ask its collection: `query` of `example_db` with `where`
   `{"Place": {"contains": "<page id>"}}` and `limit` 25. To leave the finished ones out
   add [a condition of your own](#live-items-and-finished-ones); where two of its
   relations lead there, put a condition for each into `any_of`.

A page that points at itself, a task that blocks itself say, is in the answer too.

`count` is of all that matched, and `limit` 0 gives it alone.

### Live items and finished ones

Trove does not know which items are finished: that is a workspace's own rule, and a
condition says it. In a database where a status, a checkbox and a rollup of a checkbox of
the related pages each finish an item, these are the live ones, then the finished:

```json
{"Status": {"not_in": ["Resolved", "Dropped"]}, "Shelved": {"not": true}, "Place closed": {"not": true}}
```

```json
{"any_of": [{"Status": {"in": ["Resolved", "Dropped"]}}, {"Shelved": true}, {"Place closed": {"contains": true}}]}
```

An item with no status, or whose rollup is empty, is live: `not_in` and `not` keep an item
with no value. `false` would not: a page not read since the checkbox was added has no value
there. An item is in neither answer while its status is still of the type the property had
before: `degraded` counts such values until the sync has read the pages again.
In place of the rollup a path does, with no property made for it:
`{"Place.Closed": {"not": true}}`. The two differ where the related page is not in the
database: the rollup still has its checkbox, and the path keeps the item and names it in
`undetermined`.

A formula finishes an item by what it gives, the live ones first again: a checkbox by
`{"not": true}` and `true`, as above; a text or a date, where any at all finishes the item,
by `{"exists": false}` and `{"exists": true}`; a number, where any but 0 does, by
`{"in": [null, 0]}` and `{"not_in": [null, 0]}`.

To put such a condition beside one you have, where both test one field give it both tests:
`{"Status": {"in": ["Open", "Resolved"], "not_in": ["Resolved"]}}`. Where both have an
`any_of`, put the whole of yours into each alternative of the other.

## Writing, by profile

By default Trove only reads: a session with no profile offers no write tool at
all, and the sync writes nothing to Notion of its own. Writing takes three things
you add yourself:

```toml
# trove.toml
[write]
socket   = "/path/to/write.sock"      # the sync daemon takes writes here; at most 103 bytes
profiles = "/path/to/profiles.toml"

[write.accounts]                      # optional: which account writes with which profiles
alice = ["example-editor"]            # a system account = the profiles it writes with
bob   = ["*"]                         # every profile of the file, those added later too
carol = []                            # reads only
```

```toml
# profiles.toml
[profiles.example-editor]
write = ["example_db"]                # collections whose pages it may change and comment on
delete = ["example_db"]               # ... and move to the trash and back
upload_from = ["~/reports"]           # folders attach_file may send files from; without it, none

[profiles.example-reviewer]
comment = ["*"]                       # comments only: a person decides on each
```

Levels: `comment` comments and changes nothing; `write` changes pages and
comments too; `delete` moves pages to the trash and back and nothing else;
`admin` holds them all, and the schema, the database, the views and moves
of pages besides.

`create_options = ["example_db.Status"]` in a profile names the select and multi-select fields
where its writes of pages may make an option the field lacks; anywhere else such a value is
refused `unknown_option`. Write the field as Notion spells it: `problems` in `inspect_sync` names
one the collection does not have.

What a level is given on:

- `"example_db"`, a collection: its rows, with their bodies and comments. Not the pages
  under a row;
- `"pages"`: every page outside databases, one under a row of a database too;
- `"page:<id>"`: the page of that id and every page under it, down to 16 levels, by
  where Notion has them now, through the rows of databases between them too: each block,
  data source and database on the way is a level, as each page is. Pages outside databases
  alone: never a row. Each page and database on the way up must be shared with the
  integration;
- `"*"`: all of these.

A wiki database lists the pages under its rows among its own, with its properties, so
`query` of its collection gives them. They are still pages under a page: a profile with
that collection alone writes its rows, not them, and is refused `forbidden`. One with
`pages`, or `page:<id>` of the row, writes them, the properties of the wiki too, where
Notion takes them.

The third thing is the profile a session writes by, given in one of two ways:

- `TROVE_PROFILE=example-editor` in the `env` of the `trove` server: every
  session that server starts in writes by it;
- or `roots` in the profile — the directories whose sessions write by it:

  ```toml
  [profiles.example-editor]
  write = ["example_db"]
  roots = ["/path/to/project", "~/project-clone"]
  ```

  Each write call asks the client for its directories (MCP roots) — from
  protocol 2026-07-28 on inside the call, as a round of `input_required`;
  before it, by a `roots/list` of the server's own; a read asks nothing. A
  client that declares no roots is taken to work in the server's working
  directory. A directory takes the profile whose root it lies in, the longest
  root winning (`/path/to/project/worktrees/x` lies in
  `/path/to/project`; `/path/to/project-2` does not), symlinks resolved. A
  directory under no profile's root is left out. So is a root that is not a
  `file:` URI, but only up to protocol 2025-11-25: from 2026-07-28 on the MCP
  SDK refuses the whole call over it (`-32602`) before trove sees the roots.
  Directories under two
  profiles or none under any leave that call with no profile: it is refused
  `forbidden`, with the reason. So are roots that do not come, up to protocol
  2025-11-25 (an error, or no answer within 5 seconds), and the server logs
  it. From 2026-07-28 on the server cannot see that and so says nothing: the
  round fails inside the client, which gets its own error; nothing is written,
  and trove neither refuses nor logs the call. One directory belongs to one
  profile. The tool list offers the most the profiles with `roots` allow; with none of
  them, and no `TROVE_PROFILE`, it offers no write tool. `TROVE_PROFILE`,
  when set, wins over `roots`. `inspect_sync` says whether the profile is the
  launcher's (`env`), chosen per call (`per_call`) or neither, with no profile
  that has `roots` (`no_match`); the journal (`list_writes`) says which a call
  took. When the profile file cannot be used, or lacks the launcher's
  profile, `inspect_sync` says why in `access.detail`. `access.roots` is always `null`
  there: roots come only with a write.

A server with `TROVE_PROFILE` set exits at start when the profile file cannot
be used or lacks that profile. It cannot check the file's collections while it
does not read the database — the sync does not hold it open, it is busy, or its
schema is one the server does not read — so then it starts, as it does without
a profile, and every call is answered with that refusal. What is wrong in the
file is said by the calls made once the database is read; a file that is not
there stops the server all the same. A database file that is no database stops a
server with `TROVE_PROFILE` at start, while one without a profile starts.

`TROVE_CALLER` names who asks; the journal records it as it is. Without it the
journal records the profile's name, `@`, and the session's directory, so
sessions under one profile stay apart.
The integration then needs the Notion
capabilities its writes use: *Update content*, *Insert content*, and for
comments *Read comments* and *Insert comments*. The server holds no token: it passes a write
to `trove-sync`, which checks the profile, the page's version and the value
against the schema, writes to Notion, puts the fresh page into the database at
once and journals the call. An edit of the profile file takes effect without a
restart, and the server tells the client its tools changed. A write whose turn has come goes on
to its end by the profile as it was then, all the requests of a `replace_body` or a `revert` too:
only an `attach_file` is stopped on its way ([below](#files-from-this-machine)).

### Files from this machine

`attach_file` sends a file of this machine to Notion and puts it at the end of a page's body
or, with `property`, last in a files property, where the files already there stay. No file is
sent until you allow it: the tool is offered only to a profile that names folders in
`upload_from` and holds `write`, and each call needs `write` on its page. The integration needs
*Insert content*, and *Update content* for a property.

What can be sent:

- a file in one of those folders, or in a folder under one. Write a folder as an absolute path
  or from `~/`. `/`, your home folder and any folder that holds it are not taken: with one of
  them in the list the profile sends nothing. `problems` in `inspect_sync` names such a folder,
  and one that is not there now or cannot be looked at: that may change, so none stops the
  server. Give the path of a file through the folder, as it is written there or as it lies: a path
  by a link elsewhere that leads into the folder is not taken;
- under a name whose extension is in [Notion's
  list](https://developers.notion.com/guides/data-apis/working-with-files-and-media), up to 900
  bytes long, or 100 characters in a property, an emoji counted as two. On an exFAT or FAT32
  disk under macOS the name may go in the case the call gave it, not the one on the disk: so
  `A.TXT` and `a.txt`, one file there, may become two in Notion;
- of at most 20 MiB, or what your Notion plan takes if that is less: 5 MiB on the free one. A
  property holds at most 100 files.

A property keeps the name as it is, and so does the body of a page. Two names in a body Notion
changes, a blank to `_`, with `#`, `%`, emoji and accented letters left out: one of more than 100
characters, an emoji counted as two, and that of an image, a PDF, a sound or a video. `a #1.png`
is `a_1.png` there. The file is the same, and Trove knows it when you send it again or `revert`
its write.

A block whose name Notion changed, one of a long name or one an earlier version of Trove put
there, is known by the name Notion gives of its upload. It was seen to give that two days after;
whether it does later is not known, and without it such a `revert` is refused. If the answers of
two files were both lost, one of them such a file, and their names differ in no letter or digit
of ASCII, `.` or `-`, Trove may not choose between them, though the other is a new one that kept
its name: sending it again says `outcome_unknown`. Two names like `①.txt` and `②.txt` have no
such letter or digit to differ in.

Refused even there: a file whose name, or that of a folder between it and the one you named,
begins with a dot; a symbolic link that leads out of the folders; one of several hard links to a
file.

**What `upload_from` does not stop.** An agent with a shell can copy any file into such a
folder, or add a folder to a profile file it may write. A secret with an ordinary extension,
such as `credentials.json`, is sent like any other file. Whoever can put a symbolic link in
place of the folder chooses what is sent. So name a folder kept for sending, not one you work
in. The folder is looked for in the profile again once the file is uploaded, before it is put on
the page, and again where Notion asks to wait with that: a file on its way is stopped by taking
its folder or `write` out of the profile, or naming another folder in place of that one.

**In Notion** whoever can see the page can open the file. Notion's API deletes no file from its
storage: `revert` takes it off the page and no more.

**The same file again.** Sent again to the same place, the body of a page or one property of it, a
file of the same name and content is not put there twice: the answer has `created: false`. Trove
knows it by its link, so a caption, a new name in a property or a move within the page changes
nothing. One that a person or a `revert` took off is put there anew, and so is one whose block was
taken to another page. The call is refused `version_conflict`, with nothing written, where that
cannot be told: someone put another file in the block, or the property holds one of that name that
Trove does not know. So it is where Notion changed the path of the link and a `delete_blocks` went
to the page since, though it took other blocks. Look there, and if the file is not there send it
under another name. A `warning` says that a `revert` of the file, its outcome not known, may still
take it off.
`not_as_asked` in an answer names the files the property does not hold as sent: a person may have
changed it meanwhile.

**After `outcome_unknown`** send the same file again: Trove looks for it before it puts it there.
Where it cannot tell, the answer is `outcome_unknown` again and says why; with the page or one
above it in the trash it names what to restore first. A block that someone
moved into another block is not looked for, and one that appeared more than two minutes after the
answer was lost is not taken for the file: the answer stays `outcome_unknown`. So it does in a
body, where Notion says that the file was attached, after a later `delete_blocks` on the page,
whose `revert` would hide that a person had changed the block; one refused before Trove sent Notion
a request to delete hides nothing. Look at the page; to send the file again, give it another name.
Look at the page whatever the second answer was, for the first request may still land:

- in a body the file may then be there twice. Trove looks for a block of its kind made since with
  the same token. Where its own is gone and another program put one there, it takes that one for
  the file, and `revert` would take it off;
- in a property the late request may take out other files ([below](#files-in-a-property)). A file
  found there after a lost answer is known by its name alone, and a person may have put it there.
  The answer says so in `warning`, and `revert` refuses that write with `version_conflict`: take
  the file out by hand.

**`revert`** of an `attach_file` needs `write`, and no `upload_from`:

- from a body it sends the block of the file to the trash, with the comments people left on it, as
  `delete_blocks` does. It is refused `version_conflict` where the block has a caption or blocks
  under it by now, where someone else edited it, moved it or took it to another page, and where
  its file is not known by its link to be the one put there;
- from a property it takes out that file alone, and `not_as_asked` names any other that is gone
  too. It is refused `version_conflict` where the file was renamed, or cannot be told from another
  of its name;
- a file no longer there is `invalid_value`: there is nothing to revert;
- after `outcome_unknown` revert it again: Trove looks first whether the file is gone. For one in
  a property see [below](#files-in-a-property) too.

To put the file back, call `attach_file` again.

### Files in a property

`update_page` replaces the list of a files property whole, in the order you give. A link is
`{"name": "Plan", "url": "https://…"}`. A file Notion hosts is `{"name": "q3.pdf", "url": null}`,
as `query` shows it: that keeps the one the property holds. So links are added and taken out, and
the files put in another order, with the files Notion hosts left there.

- A name that the property holds no such file under is `api_unsupported`: a new file is put there
  by `attach_file`, and none is renamed.
- Of several files of one name name them all, as many times as there are, or none. Fewer is
  `invalid_value`, in `update_page_destructive` too: which one to keep cannot be told. Take one
  out in Notion.
- A write that leaves a file out loses it: `update_page` refuses it and names the file, and
  `update_page_destructive`, which a person confirms, loses only what the list does not name.
  That has no `revert`.
- The `revert` of an `update_page` gives back the links and the order. The files Notion hosts are
  those the property holds by then: one that a person put in place of another of the same name
  stays.
- Where Notion's answer to such a list is lost and the page does not hold what was sent, or held
  it all before the write too, the call is `outcome_unknown` and the list is not sent again.
- One case Trove cannot tell: Notion's answer was lost, the write did not land, and a person
  brought the property to just what was sent. The call then says it is done.
- A property is written as a whole list, by `attach_file` and by `revert` too. A list whose answer
  was lost may land late, and it takes out the files added since it was made: after
  `outcome_unknown` see that all of them are there.
- Notion takes a name of at most 100 characters in a property, an emoji counted as two. If one
  there is longer, Notion may
  refuse the whole list, and nothing on the page changes. A property of a hundred files, the most
  a write takes, goes back in one request.

### Refusal codes

| Code | Means |
|---|---|
| `ambiguous_retry` | a repeat with an `idempotency_key` found a page or comment that may be someone else's; nothing was made |
| `api_unsupported` | the Notion API cannot do this at any level |
| `body_not_kept` | Trove has no body of this page to answer with, or none with the ids asked for; of a write, a `revert` or a call for comments, the page or one above it is in the trash, or went there while its body was read: restore it and call again. Where the page left what the profile of a write, a `revert` or an `add_comment` holds as well, the refusal is `forbidden` and says nothing of the trash. A page that goes to the trash, comes back and goes there again, all while one call reads its body, is not told from an empty one: the `revert` of a `create_page` may then send it to the trash with the text someone wrote in it |
| `body_too_large` | the body takes more blocks, requests or time than one call has, the reads of where the page is and of the pages above it and the parse of the markdown among them, or one block of it more bytes than one request: made again, the call is refused again |
| `busy` | the call's time went on what goes before its read of the body (its turn, the parse of the markdown, the reads of where the page is and of what a write before it left), on reads that took longer than reckoned, on a wait Notion asked for before the first block of a `delete_blocks` was brought back, or on the upload of a file, or an `update_block` had to wait too long to be sent; nothing was written: call again. Or `trove-sync` had 64 calls under way, or the system gave it no thread for the call: nothing was read or written |
| `config_invalid` | the profile file cannot be used |
| `forbidden` | the profile, or the account that connected, may not do this, or the call has no profile |
| `idempotency_mismatch` | the `idempotency_key` was already used for another request |
| `internal_error` | Trove itself failed before anything was written |
| `invalid_value` | an argument or a value cannot be taken as given. Or the page that a write is to change, or to put something under, is in the trash: bring it back with `restore_page` and call again; if it went there with a page or a database above it, restore that one, a database with `restore_database`. A write that reads the body first is refused `body_not_kept`, which names the one to restore |
| `notion_error` | Notion refused the request, did not give a usable answer, or asked for a wait too long for the call |
| `outcome_unknown` | the write was sent and may have landed; look before you repeat it |
| `outside_window` | the page is older than what its collection keeps |
| `partial_write` | a part of the write landed |
| `read_only_property` | Notion computes this property |
| `sync_down` | `trove-sync` cannot be reached, is stopping, or did not answer a read or a dry run |
| `too_many_comments` | the comments of one page or block take more requests than one call has |
| `unknown_collection` | Trove has no such collection, the page is in none, or Trove has not read the page yet |
| `unknown_option` | the property has no such option |
| `unknown_property` | the collection has no such property |
| `unsupported_type` | Trove does not write properties of this type, or the call needs a schema and `pages` has none |
| `version_conflict` | it changed since you read it; read it again |

A refusal with a code begins with it: `<code>: <what is wrong>`. Some refusals of
`query`, `aggregate` and the other reading tools have no code, only text for people. Nor
has a write refused because the server cannot read the database. Nor has a call of a tool that
is not offered: it is answered `Unknown tool: <name>`, as a name Trove never had; a write tool
alone is refused with a code while the profile file cannot be used: `config_invalid` under
`TROVE_PROFILE`, `forbidden` without it. New codes may come: take one you do not know for a
refusal.

`outside_window`: the page is older than the window of its collection
(`window_days`), so Trove does not hold it, and nothing was written. The message names
the collection, the days it keeps and the date of the page. To write the page through
Trove, raise `window_days` of that source, or delete `window_days` and `window_field`
to keep it whole, then restart `trove-sync` and the server and wait for the pass that
brings the page ([above](#keeping-only-the-recent-part-of-a-database)). A page or a
database to be made under such a page is refused so too, and so are a page to be
moved under it and a `revert` on it.
`partial_write`: the write stopped part-way: what landed is in the answer and in
`list_writes`; read the body before writing the rest. It names the reason, an
`internal error: <type>` when the daemon itself failed. `internal_error`: the daemon
itself failed before any request of the write was sent — in its first look at the page,
its place or what else the write goes by, or anywhere before — or as it looked at the page
again, before a request was sent again after a 429 or sent the first time once a read of
the call had to wait; nothing was written, the row in `list_writes` is `failed` with the type
of the error, and the error is in its log. Where the database itself failed the answer has
its words (`database or disk is full`), and `list_writes` may have no row of the call, or one
left `pending`. A call with an `idempotency_key` that failed before it looked for an earlier
one says that the earlier one may have landed: retry with the same key. `outcome_unknown`
says an answer was lost after the write was sent — Notion's to the daemon, or
the daemon's to the server (it closed the connection, the answer did not come
in time or is not one) — or the daemon failed after a request of the write
was sent, as when its database had no space left to say how it ended; the write may have landed: look at `list_writes`
before calling again, as a retry may do it twice. Only `create_page` (with a collection
parent) and `add_comment` take an `idempotency_key`, by which a retry finds what the first
call made. It looks for a page in the collection that has the name now: where the config gave
that name to another collection since the first call, the page is not found and a second one is
made. It is found however far the clock of the host is from Notion's, and where the clock was set
between the calls: the daemon goes by the time in Notion's answers. Where that leaves open
whether another call that lost its answer made what is found, or another program with the same
token before the call, the retry is refused `ambiguous_retry`, and nothing is made. So while the
clock is off, or once it was set, a retry may be refused for a page or comment that such a
program made in as many minutes before the call as the clock was off. What is left:

- a clock that was set after the last answer of Notion's before the call, and set again before the
  retry: a second one may be made. Set again or not, one that such a program made in as many
  minutes before the call as the clock was set by may be answered as this one's;
- one that such a program made in those minutes with all that the call asked, where the clock
  has been set ahead since the call: it is taken for the one the call made. The `revert` of such a
  page does not trash it, for it may be the other program's: `version_conflict`. So is the `revert`
  of the page the call did make, where the clock was ahead and no answer of Notion's had told of
  it before the call. Look at the page: `trash_page` with `expected_version` trashes it;
- where the call made none, one that such a program made in the two minutes before it, or as
  many more as the clock was behind then and is no longer, or after it until two minutes past
  the lost answer: it is taken too, and the answer names what differs
  ([below](#how-writes-behave)).

An `attach_file` needs none: call it again with the same file, and it looks for
that file first ([above](#files-from-this-machine)). Where
Notion's answer was lost the daemon reads what the write changes, and gives this code
too if that holds neither what was there before nor what was sent: someone edited it
meanwhile, so read it before writing it again.
The server waits up to 180 s for the daemon's answer to a call, and an edit of a large body
can take most of that while other calls write too. A client that itself waits less for a
tool loses the answer of such an edit, though the edit goes on: look at `list_writes` then,
before calling again.
Where Notion asks for a wait after which that answer would come too late, or a request that
hung left no time for the write, the call is refused `notion_error` at once: it wrote nothing,
call again. Once a part of the write landed, or may have, it goes on to its end. A call that
takes nearly all of the 180 s with no wait at all is not refused for a short one, or it would be
each time: its answer may come after the 180 s, the write done. While Notion is
slow throughout, 2 s to a read, the answer about a page whose long lists take 30 requests may
still come after the 180 s, the write done, and a write to one whose lists take 80 is refused so
each time. With `[sync] rps` below 1, a write to a page with long lists may be refused so each
time until the pass of the sync that is running ends, for its requests go in between.
`sync_down` says that the call wrote nothing: the daemon cannot be reached, or is stopping. A
read whose answer is lost, or that failed in the daemon, is `sync_down` too: nothing was
read. So is a dry run whose answer is lost: nothing was written. A file on its way to Notion as
the daemon stopped is on no page.

### How writes behave

Writes through Trove wait for each other in two lines, one write of each at a time, and
reads wait for neither. A write by an account that may not write, or by a profile the profile
file does not give, is refused at once. One the profile has no right to make there waits for
its turn like any other, and may be refused `busy` before it is refused `forbidden`. The lines
are:

- writes of a body: `append_body`, `replace_body`, `update_block`, `delete_blocks`, and
  `attach_file` into a body;
- writes of the rest: properties, `attach_file` into one among them, comments, a page made in
  a collection, schemas and views.

So an `update_page` or an `add_comment` does not wait while a large body is edited, which
may take over a minute. It does wait for a page being made, its body with it, and for a
write that stands in both lines. A write that changes a body and more stands in both:
`apply_template`, a page or a database made under a page, `move_page`, and a page or a
database sent to the trash or brought back. A `revert` stands where the write it makes
would. A write kept waiting a minute, in both lines together, is refused `busy`, with
nothing written: call again. The refusal names the last operation it waited for, though
others may have gone before that one. An edit of a body whose read went so slowly that
the answer would come too late is refused `busy` too, before anything is written, and
the refusal says why: the requests of others went between its own, or some were sent
again (after a 429 or a 529, another 5xx, a network error). A `delete_blocks`, and a
`revert` that only sends blocks to the trash, are not refused for that: they stop when the
time of the call is out, and name the blocks they left in `left`.

`trove-sync` carries out 64 calls at once at most, reads through it and those kept waiting
counted. One more is refused `busy` at once: nothing was read or written, call again.
`read_body` answers then from the copy, where Trove keeps one, as it does while `trove-sync`
is down. A connection that is open and says nothing counts too, for up to 10 seconds; only the
account that runs `trove-sync` and the group of its socket can open one.

An `attach_file` uploads its file before it stands in its line, so the upload holds up no write
but the next `attach_file`: files go one at a time. It may wait up to a minute for the file
before it, and up to another in its line.

A write whose answer was lost may land late, after the last time the daemon looked for
it: the answer then says it failed (it "did not land when last read"), has no known
outcome or left a block, though it lands a moment later. The next call that names the version read before it is refused
`version_conflict` and asks to read the page or its body again, and the new read shows
whether the first write is there. A call made again before the first write lands is not
refused: an `append_body` repeated so may be there twice. A copy of the body the sync
keeps is not that new read: refused for a changed body, `read_body` reads it live until
the sync has read it anew. Only where Trove's database was locked at the refusal, which
the log of the sync says, may the old copy answer until the sync sees the edit itself.

A block sent to the trash takes the pages and databases in it along, so
`delete_blocks` needs more than `write` there: `delete` too where a block is
or holds a page, `admin` where a block is or holds a database, under however
many blocks it lies. What is inside such a page goes with the page and is not
looked at: a database in it takes no `admin`. The level is the one on the page whose
body holds the block, never on the page or database the block is: a database inline
in a page's body goes to the trash by `delete_blocks` at `admin` on that page, or with
the page by `trash_page` at `delete`, while `trash_database` asks `admin` on its own
collections. The `revert` of a `delete_blocks`,
which brings them back, needs the same; so does the `revert` of an
`append_body` whose blocks hold one by then. A `delete_blocks` journaled by a
version that did not keep what its blocks held is reverted at `admin` alone.

A people property takes ids, names, or both: `{"Owner": ["Ada Corran"]}` in `create_page`,
`update_page` and `update_page_destructive`. A name is looked for, whatever its case and the
spaces around it, among the users of the workspace and the people and groups in the pages
Trove holds, for Notion lists neither guests nor groups among the users. The one who bears it
goes to Notion as an id, which `dry_run` shows. Where no one does, or more than one, the write
is refused `invalid_value` before anything is sent, and the refusal lists up to ten who may be
meant, each with the type and the id. It asks for the id too where the integration has no
right to read the users, or where the workspace has more than 2,000 of them. A write by ids
alone does not read the users.

The answer of `create_page` says in `parent` where the page was made, in the form Notion takes
it: `{"data_source_id": ...}` for a collection, `{"page_id": ...}` for a page. Its `dry_run`
shows the same in `notion_request`.

`create_page` (with a collection parent) and `add_comment` take an
`idempotency_key`: a repeat of the same request with it returns what the first
made (`created: false`) instead of a second one, even after a lost answer — the
pages or comments the integration made since that no other write made are
looked through, by their author. A person the first call found by name stays the same in a
repeat of the request, though the name is another's by then. A comment resolved in the
meantime is not listed by Notion, so it is not found.

The one page or comment found is then held to what was asked: a page's fields, its
icon, no icon and no cover where none was asked (but for a page made from a
template), and the type and plain text of each block of its body; a comment's plain
text. One that holds all of it is taken as before. One that does not may still be
the one made — a person may have edited it since — and is taken too, its answer
naming what differs (`not_as_asked`, say `["Name", "body"]`, or `["text"]`); a
page's revert does not trash it (`version_conflict`, with `trash_page` as the way).
One that does not and was made more than two minutes after the answer was lost is
another's: the call is refused `ambiguous_retry`, nothing is made, and a new key
makes it. One that by the clock may be of before the call is refused so too
([above](#refusal-codes)): look at it before you use a new key. `not_as_asked` also names a field of the page that the call did not set and that
is filled in by then, whenever the page was made: that alone does not make it another's.
Where Notion's answer came, it names a relation or a people list of 25 or more alone: the
answer holds 25 of it, and a person may have edited it before Trove read the rest. One whose rest
Notion did not give is not named, for what it holds is not known, and the `revert` of the page
is refused. A relation that lacks only pages in the trash is as asked, and not named.
A value that an automation of the Notion database, not a person, gave the new page cannot
be told from an edit: after a lost answer, or where `trove-sync` stopped before the write
was done, the revert of that page is refused too, with the same way. Two installs that
share one token and make the same page or comment
(same values, same text) in one place within those minutes cannot be told apart:
the second may answer with the first's, and a revert of its page trash it. Only an
integration of its own for each install rules that out.

A key repeated with another request — a client that retries may regenerate its
text — is taken the same way by both. Its write done or failed: refused
`idempotency_mismatch`. One that Notion refused, or whose connection was never made,
leaves its key free for another request. Left without an outcome: once Notion lists one
that fresh, what the earlier request asked is looked for; found, the answer is that page or
comment with `input_differed: true`, and a page's revert is refused `version_conflict`, for
the journal does not keep the body it was asked with; none, it did not land, and the key
goes to the new request. A row that keeps no request, and a comment on another page than the
earlier one, are refused `idempotency_mismatch`.

**How long the journal keeps what was written.** A row of `writes` holds what the write overwrote
and what it wrote (`before`, `after`): property values, or the markdown of a whole body for a body
write. By default the journal keeps every row whole for ever, and the database grows by each write;
a row of two 1,000-character values takes about 4 KB of the file. `[sync] writes_keep_days` limits
it: once a tick that reads the collections whole, `trove-sync` takes `before` and `after` out of
every row whose write began and ended more than that many days ago (a repeat may end one left
without an outcome long before), and that row keeps its metadata (id, op, profile, caller,
`peer_uid`, target, state, times, `reverts` and `reverted_by`) and the ids a repeat with its
`idempotency_key` answers, with `after` saying `{"past_writes_keep_days": "<when>"}`, and
`"unsent": true` where the row said before that no request of the write went (rows that 0.4.0 or
older took them out of do not say it). A `revert` of such a row is refused `invalid_value`: what it
overwrote is no longer kept. So is the `revert` of a revert that went in several calls, once the
first of them is such a row: that one held the body to bring back. One that had written that body
back before then still goes on, called again: it only trashes what is left. The key is how far back
a revert reaches. A row left `pending` or `unknown` keeps everything, however old, and so does a
row with an `idempotency_key` that is not `done`: a repeat with its key takes it up again. The row
of an `attach_file` keeps past its days what the same file is known by when it is sent again: its
name, its `upload_id`, the block or the property it is in, `path_hash`, a hash of the path of its
link, whether its block was sent with that name, and one hash of the page, the place on it, the
name of the file and its content. `list_writes` answers `path_hash` in no row, nor `namesakes`, the
hashes of the files of the same name that a row holds while its outcome is not known: a repeat
alone reads them.

Taking values out does not shrink the file, and does not always stop it growing.
A row shorter than a page of SQLite (4 KB) lies inside a page of the table;
values taken out of it leave their space in that page, and new rows, which go at the
end of the table, do not take it: the file grows on with each write. A longer row
lies partly in the table and partly in pages of its own; taken out, those go to the
file's free list and new values reuse them, but the part in the table stays, and the
file grows on by up to a page (4 KB) a row: little beside a whole body.
Measured: 300,000 rows of two 1,000-character values made a file of 1,203 MB, the same
after `writes_keep_days` took them out, and 1,323 MB after 30,000 rows more; 60,000 rows of two
8,000-character values made 989 MB, the same after they were taken out, and 1,241 MB
after as many were written again.

The space comes back only by `VACUUM`, run by hand with `trove-sync` stopped. It
writes a copy of the database first, so it needs free disk space of the size of
the database, up to twice that:

1. Stop `trove-sync`.
2. Run `VACUUM`, the index of page bodies dropped first:

   ```bash
   sqlite3 /path/to/trove.db "DROP TABLE IF EXISTS body_search; DROP TABLE IF EXISTS body_search_next; VACUUM;"
   ```

   The first two drop the index of page bodies, which `VACUUM` may leave pointing at
   other pages. With `[bodies]` on, `trove-sync` builds it again after its start, with
   no request to Notion; until it is whole there is no search by the text of a body.
   With `[bodies]` off nothing reads it.

   To drop that index, `sqlite3` must be 3.43 or newer and have FTS5. One that is not
   ends with `no such module: fts5` or `unrecognized option: "contentless_delete"` and
   leaves the database as it was, `VACUUM` not run. Run the command by the full path of
   another: `which -a sqlite3` lists those in your `PATH`. The one in Android SDK
   Platform-Tools has no FTS5; the one of macOS, `/usr/bin/sqlite3`, has it.

3. Start `trove-sync` again.

**What is kept of a person.** Where Notion gives a person or a bot (a people
property, who made or last edited a page, a mention in a text, who verified a page,
a rollup of these), the database, the journal of writes and the answers
have `object`, `id`, `name` and `type`, and nothing else Notion puts there: no email
address, no avatar. A property of the type email is your data and is kept as it is,
and so is an address written in a text or in the name of a person. Rows
an older version wrote are cleaned when `trove-sync` starts, after a downgrade and an
upgrade again too. What was taken out may still be read in the free pages of the
database file until `VACUUM` (above), in the copies of the database made before, and in
the files an `export_dir` of 0.3.2 or older holds: delete those you do not need.

**Who may write is decided by the account that connected.** The daemon asks
the kernel for the uid of the account on the other end of each connection,
before it reads the request, and keeps it in the call's row of the journal
(`peer_uid` in `list_writes`; no field of a request can set it). A call that goes on with the
row of an earlier one, by its `idempotency_key` or with the same file, puts its own account,
`caller` and profile there where its own write made it, or may have, its answer lost; where it
only finds what the earlier call made, or Notion refused its write, the row stays that one's.
An account writes
only with the profiles `[write.accounts]` gives it — an empty table gives none,
so nobody writes; with no such table, only
the account that owns the profile file writes — it could give itself any
profile by editing that file anyway — and the others only read. Anyone else
is refused `forbidden`, with a row in the journal (but for `list_views`, which only
reads and never has one) and nothing sent to Notion;
so is a connection whose account the kernel did not tell. `trove-sync` checks
the account before the profile: one that may not write is `forbidden` whatever
the file holds, and a broken file or an unknown profile is `config_invalid` for
one that may (and, with no table, for any account when there is no file to have
an owner). A profile file its group or all may write, or in a directory its group
or all may write that has no sticky bit, counts as broken: whoever may write it, or
put another in its place, gives themself any profile. Every directory of its path
is looked at: the path is walked from the root down one link at a time, as ssh
does, and a symbolic link on the way is walked on from its target, so the
directory of every link passed through counts too (more than 40 links on the way
is a loop, and broken). One its group or all may write with the sticky bit is fine
only where what lies in it belongs to root, to the account the process that reads it runs
as or to that directory's owner, as ssh's StrictModes has it. `trove-sync` and the server
each read the file; where they run as two accounts, give it to root or to the owner of the
directory, or keep it in a directory nobody else may write. Give it away only with
`[write.accounts]` filled in: with no such table its new owner is the only account that
writes. The refusal names the file
or the directory and its mode; `chmod g-w,o-w` on it mends it. Trove goes by the mode alone: an
access control list of macOS that opens the file to others is not seen (`ls -le` shows one,
`chmod -N` takes it off). A group may read it
(0640 on the file, 0750 on its directory). The server looks at the profile file before it calls `trove-sync` at
all, and then refuses a write itself, whatever the account and with no row in
the journal: under `TROVE_PROFILE`, while the file cannot be used or lacks that
profile, with `config_invalid`; without it, while the file cannot be used or
names one directory in two profiles, with `forbidden`. `trove-sync` turns the
names into uids when it starts and does not start with a name the system does
not know, or two names of one account; a change to the table takes a restart
of `trove-sync`, while the profile file is read again on its own. The uid is read
by `LOCAL_PEERCRED`, as on macOS, or by `SO_PEERCRED` on Linux; on any other
system, OpenBSD among them, `trove-sync` with `[write]` does not start.

Reads through the socket (`read_body`, `list_comments`, `list_templates`) are not
checked: who may open the socket may read. The daemon makes the socket `0660`:
its owner and group can connect, where the socket's directory lets them
through to it — give the group, and the directory, only to accounts that may
read all that the integration sees. Within one account a profile is no
boundary against code with a shell: it may name any profile the account is
given. The profile is named by the client (`TROVE_PROFILE` in the server's
environment, or the roots its client names); `roots` choose a profile and
check no identity: any client of that account that is started in such a
directory, or names it, may write by the profile that has it.

An older version, the server and the sync alike, refuses a `[write]` table with
`accounts` in it and does not start: install the new version first, then add the
table before `trove-sync` restarts.

A level is checked on the page a call writes, not on the pages Notion changes
because of it. Writing a two-way relation makes Notion change the pages on its
other side too, and those may lie in a collection the profile holds no level
on. Trove reads up to `[sync] reverse_reread_max` of those it holds into the
database at once; the rest wait for a full pass, and one outside the synced
collections or their windows is not read. A revert of the write moves them
back. A profile that may write a two-way relation may change its other side
that way.

The schema is the exception: a two-way relation that `update_schema`,
`update_schema_destructive`, `create_database` or the `revert` of an
`update_schema` asks for adds the property of its other side to the target's
schema, so the profile needs the level `admin` on the target collection as well,
and a target that is not a collection Trove syncs is refused (`forbidden`). A
change that takes the other side of a two-way relation away — pointing it
elsewhere, making it one-way, deleting it or changing its type — needs `admin`
on the collection it leaves, on the same terms. A relation is taken for two-way
unless its config says `single_property`; one into its own collection needs the
level on that collection only, and a one-way relation, which changes no other
schema, needs no level on its target. Every config of a relation names its target by
`data_source_id`, that of one which keeps it too: Notion takes none without.

Every write tool takes `dry_run`: it checks everything and returns the request
it would send, without sending it (the first one for `append_body` and `replace_body`;
counts or names in its place for `delete_blocks`, for `attach_file` and its `revert`,
and, as a rule, for the `revert` of a write of a body but `update_block`). The check is
the daemon's, so a dry run needs `trove-sync` running too; without it the answer is
`sync_down`. With an `idempotency_key` an earlier write holds, the dry run says what the call
would: `created: false` with what that write made, and no request; `idempotency_mismatch`,
where it was another request; or the request, with a `warning` that what the earlier write
may have made is looked for before it is sent. A comment whose text is refused now shows no
request then: the `warning` says why it is refused where that look finds none. That look is not
taken, and the key stays with its write. The socket path
must fit a unix socket — at most 103 bytes — or the config is refused.

Nothing deletes a page for good: `trash_page` moves it to Notion's trash,
which keeps it 30 days. `revert` takes a `write_id` from `list_writes` and does the
reverse — the values before an update, formatting included, if the page has
not changed since; a restore for a trash, if its fields have not changed in
the trash; a trash for a create or a restore, if neither the page's fields nor
its body have changed since. Where the journal has no version of that body (a
page made from a template, or a body that could not be read after the write), such
a revert is refused: use `trash_page`. So is one of a page with a relation or a
people list of 25 or more, or a text with 25 page or user mentions, that Notion did
not give whole after the write, or refuses to give at the revert: whether someone
edited it is not known, and the refusal names it. `trash_page` with `expected_version`
trashes such a page. Where Notion gave the list at one of the two and not at the
other, that call may be refused too until a full pass of the sync has read the page
again (`full_interval_s`): call it after that, with the version `query` gives then. A
list Notion gave after the write and does not give at the revert, with no refusal of
that page (it is busy or down, does not accept the token, or answers with a list Trove
cannot read), fails the revert with `notion_error`: call it again once that has
passed. A list longer than `relation_page_limit` lets Trove read both after the write
and at the revert does not stop it: Trove does not see an edit of such a list, and the
edit goes to the trash with the page. One that Trove read after the write and that has
grown past that limit since is an edit, and stops the revert.

The `revert` of a `create_view` deletes the view, which nothing brings back. So it does only
while the collection it shows, the name, the type, the filter, the sorts, the quick filters
and the configuration are as the view was made: one that someone changed since is refused
`version_conflict`, with what changed, by a `dry_run` too. `delete_view` deletes it all the
same.

The configuration of a view names a property by its id, not by its name. The answer of
`list_views` gives the ids in `property_ids`, by the name of each property.

Notion gives the views of a collection one request each. One it refuses to give by itself, such
as a view of a type its API does not support, is in `unread` with its `id` and Notion's reason,
and the others come as they are. A call of `list_views` reads views for up to 30 seconds, about
90 of them at the default pace, or up to 100,000 characters of them: where more are left, the
answer has `next`, and the call made again with it as `after` goes on.

A `list_views` holds up no write, but its requests go before those of the sync. Several
such calls at once can nearly stop the sync for as long as they last, and slow an edit of a
large body down until it is refused `busy`, as several `read_body` of large bodies read live
can. Make them one after another.

The `revert` of a `create_database` or a `restore_database` sends the database to the trash
with every row in it, those that people made since too. Its answer, and that of its
`dry_run`, says how many in `rows`, asked of Notion then. Only the first hundred are counted:
where there are more, `rows` is 100 and `rows_more` is true. `rows` is null where Notion did
not say, or where the database holds more than three data sources: the database goes to the
trash all the same, and `warning` says that the number is not known. The `revert` of that
`revert` brings the database back with its rows. `trash_database` itself does not count them.
Nor does `trash_page` name the pages inside the page.

`expected_version` is not a lock. `update_page`, and the `revert` of one, look at
the page before each time the request is sent, and write nothing if its
properties have changed (for a `revert`, [but for one that came or
left](#what-a-revert-does)); but Notion takes no condition on a write: an edit made
in Notion at the same moment, after the daemon's last look, to a field the call
writes is written over. The body, the cover and comments are not compared, nor is
the icon, except that an `update_page` that writes it does not replace one Notion
hosts, and the `revert` of one is refused where the icon is not the one it left. The
`revert` of a `create_page` or a `restore_page`, which sends the page to the trash,
compares the body, the icon and the cover with those the write left: it is refused
`version_conflict`, with `trash_page` as the way, where someone changed one since, and
where the icon or the cover is a file Notion hosts, which does not tell. A custom emoji
is compared by its id, not by its name or link. A link to a page in the trash that someone takes
out of a relation in Notion is no edit: neither the version Trove holds nor that of the page as
Notion has it changes. A relation or people list of 25 or more, or a
title or text with 25 page or user mentions (Notion gives no more in a page), that
cannot be read whole at that look stops only a write that sends it (`notion_error`):
a write of other fields goes on, the list held as cut on both sides, if the call
names the version Trove holds for the page and the rest of the page is at it; the
version in the answer marks the list cut, as `query` shows it then.

Trove reads the page once more after an `update_page` or the `revert` of one. A property that
does not hold then what the write set is named in `not_as_asked`: a person may have changed it in
those seconds, or an automation of the Notion database, which cannot be told from a person.
`page` in the answer shows what it holds now, and `diff` what the write asked for. The `revert`
of such a write is refused `version_conflict` whole, with nothing written, so that it does not
erase the edit: to undo the write by hand, use `update_page` with the values you want. A relation
to a page in the trash is not named: Notion takes it, shows the relation without that page, and
shows the page there again once it is restored. (One whose database, or a page above it, is in
the trash is shown.) For each page a relation lacks Trove asks Notion whether it is in the trash,
one request a page, while the call has time for it; where Notion does not tell, the relation is
named. Another order of the pages, people or options of a list is not named, nor are blanks at the
ends of a text.

A list written to a relation takes the place of all it held. Notion shows no page in the trash
there, and neither does `query`, so a list made from what `query` shows leaves such a page out:
its link is lost, and the page is not in the relation once it is restored. The `revert` of that write
puts the link back only where `warning` named it as taken out: no `revert` brings back one it did not
name, or named as not known, nor one an `update_page_destructive` took out, for that has no `revert`.
Nor does it where that `revert` is sure to be refused: where the answer has `not_as_asked`, where
someone uploaded an icon as the write set one, where the page had no such property before the write,
or where what it held is more than one request takes, of 500 KB, of a text or of a relation.
`warning` says then that no revert brings the link back, and so does `dry_run` of all that the page
tells before the write. To put it back by hand, write the list with the ids in `lost_links` beside
those of `before` (`list_writes`).
Before an `update_page`, an `update_page_destructive` or the `revert` of an
`update_page` writes a two-way relation, Trove looks in its database for the pages whose other side
of the relation holds this one and that the list leaves out, and asks Notion about each, one request
a page, ten at most in a call. `warning` names those in the trash whose link the list takes out,
those Notion did not tell of, those it was not asked about because the call had no time left or a
request before failed, and how many more there are past the ten. The write is not stopped:
`dry_run` gives the same `warning` with nothing written, and to keep a link, add the id of the page
to the list. `lost_links` in `after` of the write (`list_writes`) keeps the ids, by the id of the
property. Where no page may be linked so, Notion is asked for nothing more. No `warning` does not
promise that no link is lost. Trove does not see one

- of a one-way relation, which has no other side;
- to a page of a database that is not synced, or outside its window, or closed to the integration;
- to a page whose own list was too long to be read whole when the sync read it;
- made after the sync last read the database of the other page.

Those an `update_page`, or the `revert` of one, sets itself to a page in the trash are known:
`warning` names them as kept, and the `revert` of that write asks Notion about each
([What a revert does](#what-a-revert-does)).

`update_page`, `add_comment`, `apply_template`, `apply_template_destructive`,
`move_page`, `trash_page`, `restore_page` and the `revert` of a write of a page look at
the place of the page and the rights there before their first request, and again before a
request is sent again, or sent the first time once a read of the call had to wait (a 429,
a 5xx, a network error). `apply_template_destructive`, and `add_comment` on a block or in a
discussion, read the page once more right before their first request. The `revert` of an
`update_page`, and the write itself, that asked Notion about pages in the trash looks at the page
again after the last of them, before its first request, and so does its `dry_run`. With the place they look at
what else the write goes by: the version of the page, where the write names one, the body to
erase, the place a page is moved to, the block a comment is on. What changed meanwhile stops
the write. A look that had to wait itself is taken anew, three times in all at most, then the
write stops. So it is for
`create_page`, with the place the page is made in, and for the writes of level `admin`,
with the schema, the database and every data source in it, the view, or the place a
database is made in. With `[bodies]` on, a write that makes a page or a database, moves it, puts
it in the trash, takes it out or gives it another title, and one that changes the title of a
collection, first reads which page it is under where it stands in a block, up to 16 blocks
up: after those reads, too, all this is looked at again before the first request. Found
moved by such a look, it is looked for once more, where it is then.

For a right of `page:<id>` the pages above a page are read one by one, and the page itself once
more after them: an edit or a move of the page made meanwhile stops the write as above. That a
page above it was moved meanwhile, once it was read, is not seen: this is not a lock on the
place either.

The way to the trash is not a lock either. Comments and the pages inside the page are not
compared (nor, by `trash_page` with `expected_version`, are the body, the icon and the cover),
and an edit made in Notion at the same moment, after the daemon's last look, goes to
the trash with the page.
`restore_page` brings it back.

A write of a body is not a lock either. `delete_blocks`, `replace_body`,
`update_block` and the `revert` of an `append_body` or a `replace_body` read the body
once, before
their first request, and again before a request is sent again (after a 429, or a
lost answer), or sent the first time once a read had to wait (a 429, a 5xx, a network
error) or the answer to the request before it was lost, though that one landed: blocks
changed meanwhile are left as they are, and the write stops. Where a block to be sent to the
trash holds a page or a database, and pages above the page are read for the right to that, the
page and its body are read once more before the first request, too: one such `delete_blocks`
works on a body of some 55 requests to read with 4 pages read above, and of some 40 with 15,
where without them it is about 125, and is refused `body_too_large` past that. One that deletes
the original of a synced block and leaves a copy of it on the page reads the body once more after,
and works on one of some 60 requests to read: past that, delete the copies in the same call or
before it. Where a block would be left with nothing in it, that takes the second read too:
delete that block in place of what is in it. The refusal names them. Every write of a
body looks at the place of the page and the rights there at the same moments, and reads the page
once more right before its first request: a page moved or put in the trash meanwhile gets nothing
more. A look that had to wait itself is taken anew, three times in all at most, then the write
stops.
An edit made in Notion while the call runs with no such wait, or after its last
look, goes to the trash with the block, or is written over by `update_block`.
So does an old block moved to another page while `replace_body` runs with no such wait,
or after its last look: it is erased by its id, and goes to the trash from the page it
was moved to.
`apply_template_destructive` reads the body before its one request, and again before that
is sent again after a 429: an edit made in Notion after the last look is erased with the
body, and there is no revert.
Blocks nested deep, or more than 100 in one block, are written under the new block that
holds them by requests of their own. Such a block is found by its place, and must be
there as it was sent, its type and its text: where another stands there, a sub-page put
before it say, the write stops; two new blocks side by side that are the same are not
told apart. After any such wait each new block still to be written under must also be in
the body of the page, and the write stops at one that is not; with no such wait since the
block was made this is not looked at, and a block moved to another page meanwhile gets
the rest there.

No text of a body is left out of a write with an `ok` and no `warning`: of the characters
Notion does not keep, named below where `revert` is told of, the `warning` gives the line of
the block and the code of each. A link of `file:`, `javascript:`,
`vbscript:` or `data:` (an image's `data:` of a GIF, PNG, JPEG or WebP aside), or one
longer than 2000 signs, is refused before any request that writes, by its line, in a
comment too, and so is an empty line inside a block (one of spaces, or of signs Notion does
not keep, a zero-width space say: a `revert` could not put it back), and a block nested
deeper than 39 levels: Notion holds no more. A block of the top level is 1, and one of any
type counts, a paragraph or code under a list item too. A body that holds one of these reads
as `lossless: false`, and `replace_body` does not take it.
A level takes requests of its own: 39 fit one call to an empty page, and may not where
the body has many blocks with children (20, say): that is `body_too_large`, nothing
written. A `revert` there goes in parts, as told below.

Notion takes at most 500 KB in one request and counts bytes, not letters: a Cyrillic letter
is two, a Chinese one three. A longer body goes in several requests, as many as one call has
time for, by `append_body`, `replace_body` and `revert`. One block does not go in parts: one
of more than 500 KB by itself is refused `body_too_large`, named by its number (the blocks
under others count too), before anything is written, and has to be split into shorter ones.
So is an `update_block` of that size. A block a person made may hold more than one write
carries, those 500 KB or 100 texts of their own marks or link, of 2000 signs each: such a
body reads as `lossless: false`, and `replace_body` and `update_block` do not write over the
block, for their `revert` could not put it back. A comment, the fields of a page, a schema, a
database or a view of more than 500 KB is refused `invalid_value` before it is sent. So is a
`url` of more than 2000 characters, and an `email`, a `phone_number` or the name of a link in a
files property of more than 100, an emoji counted as two.
`create_page` sends the page and its body in one request, and refuses more: create the page
without the body, then `append_body` it.

Some things are written otherwise than the markdown says, and the answer's `warning`
names each by the first line of the paragraph or other block it is in, that of a `dry_run`
too. Code in a language Notion does not have
is written as plain text: `append_body`, `replace_body`, `create_page`, `update_block`
and a `revert` that writes markdown back say so. Words after the language on the line that
opens the code (`title="a.py"`, say) are not written, and the same tools say so. Trove does not
put them in the caption: a caption shows on the page, and a body with one reads as
`lossless: false`. A character Notion does not keep is left out, and the same tools say so;
`add_comment` says it of the comment by its first line, and refuses as empty a comment with
nothing else in it, unless its `idempotency_key` finds the one an earlier version made of it;
`create_page`, `update_page` and `update_page_destructive` say it of a title, a text, a `url`,
an `email`, a `phone_number` or the name of a link in a files property, by the name of the
property; `attach_file` says it of the name of the file. So it is with the title and the
description of a database. Of a `url`, an `email` and a `phone_number` Notion was seen to leave
out U+0007, U+200B and U+2029; that it leaves out the others there too is taken from what it
does with a text. The name of a property, of an option and of a view Notion keeps as sent. A
blank outside the first and the last `|` of the row of a table, a U+00A0 say, is in no cell:
`update_block` says that it is not kept. A numbered list that starts elsewhere
than 1 does not keep its start, for Notion's API takes none: it is numbered from 1, or
on from the numbered items right before it. A list that starts at 1 right after another
numbered list goes on with its count too, and so does one that `append_body` puts right
after a numbered item of the page. What `append_body` puts before a numbered list of the
page, or among its items, changes the numbers of those after it: its `warning` says so
where it does. All of this is told by the same tools, but for
`update_block`, which writes one item where it stands and leaves its number alone. Of
more than ten such changes the first ten are named and the rest counted. A body with
code in a language the API does not take reads as `lossless: false`, and `replace_body`
does not take it.

So it is with a body that holds a numbered list set in Notion to start elsewhere than 1,
or to count in letters or roman numerals: `read_body` gives each of its items as `1.`, and
no write puts the start or the format back. Setting either in Notion is an edit like that of
the text: `body_version` moves, and a write by the one read before, or the `revert` of an
earlier write, is refused `version_conflict`. `replace_body` and `apply_template_destructive`
refuse such a body, as any with `lossless: false`, and name the first block of it markdown
does not carry; a `revert` refuses to erase such a list. All do so before any request that
writes. `append_body`, `update_block` and `delete_blocks` go on beside it; `delete_blocks`
of an item takes it away, as asked.

The `revert` of an `append_body`, an `update_block` or a `delete_blocks` made by 0.3.2 or older
beside such a list is refused `version_conflict` at every call, though nobody edited the body:
those versions did not hold the start and the format in `body_version`. The refusal says that
the body is as it was but for these. Set the list to start at
1 in numbers in Notion, `revert`, and set it back.

The `revert` of an `append_body` or a `replace_body` goes in parts where one call does
not hold it. That of an append sends its blocks to the trash; the `revert` of that
revert puts back only those blocks, where they stood, by one append, the blocks around
them left as they are, and its own `revert` sends to the trash the blocks it made. That of a
replace brings back the body before it: where the replace stopped with none
of the old blocks in the trash, only its own blocks go there and the old ones keep their ids;
otherwise the body before is written anew at the end, as new blocks, and read back, and only
then the blocks that stood before it go to the trash. A call trashes as many blocks as it has
time for and names the rest in `left`: call `revert` on the same `write_id` again until `left`
is empty. Between the calls the page holds both bodies. Where such a `revert`, stopped before
`left` was empty, was itself reverted to the end, `left` empty, that of the write starts anew. Where
that was not carried to its end, or was itself reverted, that of the write is refused
`invalid_value` and names the writes to `revert` first, in their order; one that is not made yet is
named by the answer that will hold its `write_id`. The `revert` of an earlier call of a `revert`
made in several is refused so too: the later call is the one to `revert`, which undoes both. A
`revert` that does not go on says
what to do instead. A body before that one call does not write back (`body_too_large`)
is in `before` of the write in `list_writes`: `append_body` it at the end, in pieces, then
`delete_blocks` the blocks that stood before it, those the write itself and a `revert` wrote
among them, but not those that someone else edited, themselves or a block inside them, or added once
the write the refusal names began. The refusal says what tells the blocks of the write: their ids,
`made` in `after` of an `append_body`, `written_ids` in that of a `replace_body`, which
`list_writes(id=...)` shows; their text, in `before` of a `revert` that found the body as a
`replace_body` left it; or only the page history in Notion, and then a block in doubt stays. Where a
`revert` wrote blocks, or may have, the refusal names the writes whose `after` has their ids, in
`written_ids` too, and those whose `before` holds their text, and says so where `list_writes` no
longer holds it. By the ids a block that someone added with the same text is told apart. A row has
none to go by where it was written by an older version, or where Trove does not know all of the ids:
an answer of Notion was lost or listed another number of blocks (`written_whole` is then false), or
`trove-sync` stopped or failed as it wrote. `made` too holds only the blocks of the requests Notion
answered, and `made_whole` speaks of those answers alone: the refusal then names the blocks in
`made` of an `append_body`, and those of a request with no answer only the page history in Notion
tells. Else it goes by the text, where the journal holds it, and a block someone added with the same
text only the page history in Notion tells apart. Do not go by
`before` of any other write: one made after an edit holds the edit too. Where `append_body` refuses
even the smallest piece of it with `body_too_large`, only the page history in Notion brings it back.
Where Notion refuses to take the body before (HTTP 400) in words Trove does not
know, the refusal names both: `revert` again, and, refused so again, the same way by hand. An
`append_body` refused `body_too_large` says itself
what is next: to append less in one call while a smaller piece still fits (a piece is
blocks of the top level, each whole with what is under it), or that it refuses even the
smallest piece, which is then added by hand in Notion. Blocks left after an edit between the
calls (`version_conflict`) are named in the refusal: `read_body`, then `delete_blocks`
those nobody edited, themselves or a block inside them. Of an `append_body` that did not get the
answer to one of its requests the refusal says that the blocks of that request may stand there too:
no row names them, and only the page history in Notion tells which they are. A `revert` broken
off while it wrote the body before back leaves a part of it at the end of the page, or all of it
where only the read of it back failed; where it
was writing the first block alone, the others having stayed, it leaves that at the start.
Where only reading it back failed, call `revert` again: it checks the body and trashes what
is left, without writing the body again. Where the body was edited after that
(`version_conflict`), the refusal says which, and where it stands, and names the same way by hand,
what was left trashed with the other blocks that stood there. Where the body was edited since and nothing was left so, by blocks or by a part, the refusal of a `revert` that puts a body back names the write whose `before`
holds it: `read_body`, then `replace_body` with that, the edit carried over into it, or, where
`replace_body` refuses it (a long body, a block markdown does not carry), the same way in
pieces, the edit left where it stands: above the body put back. Of blocks an `append_body` made
and a `revert` took out it names that write, to append them again; of a block, the write whose
`before` holds its text, for `update_block`, or for `append_body` where the block is no longer in
the body; of a `delete_blocks`, the blocks still in the trash, which only the page history in Notion brings back then. Where all that was changed is
where a numbered list starts or what it is counted in, it says to set the list back for the call
instead. A body one call does not read comes back only from the page history in Notion.

Where the answer to the request that trashes a block is lost, or `trove-sync` stops as it goes,
the request may land later, and take with the block an edit someone made of it meanwhile. The call
that finds the block in the trash, the one that lost the answer itself or the next `revert`, goes
on, and its `warning` names each such block that someone edited, put blocks in or moved to another
page first: the page history in Notion has the edit. Of a block with
blocks in it, unless it was edited itself, `warning` says that whether someone edited one of those is not
known: Notion lists none of them once the block is in the trash. It says so too where the block
cannot be read, and of one a version before this one sent there. A refusal says the same in its
text, as that of the `revert` after `trove-sync` stopped with some of the blocks trashed and others
not, and so does each call after, the one refused because the write is already reverted among
them. Some cases say less. Where `trove-sync` stopped as a `replace_body` trashed the blocks before
the write, the `revert` is refused. It names the blocks found in the trash before that, where there
is such a thing to say of them; of the one it stopped at it says only that an edit may have gone to
the trash. It says only that, too, after a `revert` of an `append_body` or a `replace_body` in which
`trove-sync` stopped, where the journal does not tell which block that one was at. Of a block a
version before this one sent there, which the row does not name, the first `revert` alone tells. And
where the journal could not be written from then until the call ended, the answer of that call
alone, an `internal error`, names the block.

The `revert` of a `delete_blocks` goes in parts too. A call brings back as many blocks as it has
time for, from the first, and names the rest in `left`: call `revert` on the same `write_id`
again until `left` is empty. Leave the body as it is between the calls: an edit stops the next
one with `version_conflict`, and once it is undone the `revert` goes on. Where one call has no
time to read a large body once more after the blocks, they are back all the same: `body_version`
is null, and `warning` says to `read_body` before you write the body again. Where one of the
calls would have no time to read the body and bring back one block, the first is refused
`body_too_large`, with nothing written: the page history in Notion brings the blocks back. A
`delete_blocks` whose `revert` would be refused so is itself refused `body_too_large`, with
nothing written, however few its blocks: delete them in Notion. Where
Notion slows down between the calls, or while the blocks come back, a later call may be refused
so: the blocks brought back stay, and the refusal names the others, which come back from the page
history. Where the trash of a block the `delete_blocks` lost the answer to lands once a call has
brought the block back, the next is `version_conflict`, and names that block and those left: they
come back from the page history.

After an `append_body`, a `replace_body`, or a `delete_blocks` that
took the last children of a block, or the original of a synced block whose copy stays on the
page, the body is read once more. Where it is not the body the write left — someone edited it meanwhile, or
Notion keeps the text in another form — the write has landed, but its answer has
`body_version` null and a `warning`, and its `revert` is refused
`version_conflict`, so that it does not erase the edit, and says how to undo the write by hand: read the body
before writing again. A page in the body renamed meanwhile, by an `update_page` through Trove
too, is such an edit: its title is part of the body. Where Notion did not give the body after the write, `body_version` is null with no
`warning`. The `revert` of an `append_body` or a `replace_body` reads the body then: it goes on
if the body is the one the write left, and is refused if anybody edited it since. The `revert` of
a `create_page` whose body could not be read then does the same: it trashes the page if the body
is the one the page was made with, and is refused if anybody edited it since. The `revert` of a
`delete_blocks` is refused, for `revertible` is false. Where Notion
asks for a pause that would end past the wait for the answer, it is not waited out: the write
is done, and what was not read by then is as what Notion did not give. A write of a body that stopped part-way is looked at so too: where the
body is not the one the part that landed left, its `revert` is refused, and says what
to do by hand. The `revert` of a
`delete_blocks` is such a write itself; an edit made inside a block that it
brought back is not seen. The `body_version` of that `revert` then holds the edit, so
the next write by it is no `version_conflict` and may erase the edit: `read_body` first, where
someone may have edited such a block. A `revert` that ends by sending blocks to the trash, as that of
an `append_body` or a `replace_body` does, does not read the body after them: of an edit made as
they go its answer has no `warning`, and its `body_version` is that of the body without the edit. An
edit inside a block that is still to go to the trash goes there with the block, and the next write is
not refused. Any other stays in the body: the next write by that `body_version` is refused
`version_conflict`, and the `revert` of that `revert` too. An edit that only rewrites a web address in another form of the
same address (`https://example.com` and `https://example.com/`), or adds or removes
a character Notion leaves out of a text, is not seen as an edit: `revert` takes it away with
the write. Those characters are U+0000 to U+0008, U+000B to U+001F, U+200B (a
zero-width space), U+2028 and U+2029 (a line and a paragraph separator), and U+E0001 and
U+E0020 to U+E007F, the tags, but for those of a flag such as England's. Trove sends them as asked, but a U+000D of
markdown as a line break; Notion takes them with no word and puts nothing in
their place, so two words with only a U+2028 or a U+000B between them become one. Nor is the same text cut into other pieces, nor an edit of what
`body_version` does not hold: spaces and tabs at the ends of a line of a list item, a
quote, or a paragraph or a heading with no children (with children they are seen, and
in a toggle heading with or without them).

The body of a page that `restore_page` brought back is not known to Trove: where it could not be
read, or Notion's answer to the request that brought the page back was lost, the `revert` is
refused `version_conflict`, even where nobody edited the page: `trash_page` with
`expected_version` trashes it. So is the `revert` of a `create_page` or a `restore_page` after
which Notion did not give the rest of a relation or a people list of 25 or more, or of a text
with 25 page or user mentions: whether anybody edited it since is not known. After a lost answer,
`page` in the answer of `restore_page` may already hold an edit made since, while its `version`
is of the page before that edit: a write by that `version` is refused. With the answer there, the
page is read once more after its body, and where someone edited it meanwhile, or it could not be
read, that `revert` is refused so too. A page in the body renamed meanwhile, by an `update_page`
through Trove too, is such an edit: its title is part of the body. What may not be seen: a block
another program deleted through the API in those seconds; an edit made in the same minute by the
connection Trove writes with, and one a person made before the body was read, where that connection
edited the page after it in the same minute; and what a person wrote in a page they brought back
themselves between Trove's last look at it and its request.

After a `delete_blocks` that took neither the last children of a block nor the original of a
synced block whose copy stays on the page, the body is not read again, unless it cannot be told
whether a block went to the trash: its `body_version` is that of the body read before the write,
without the blocks it trashed. An edit someone made elsewhere in the body meanwhile is not in
it: the next write by that `body_version`, or the `revert`, is refused `version_conflict`, and
the edit stays.

After an `update_block`, or its `revert`, the body is not read again: its `body_version` is reckoned from the
body read before the write and the block as Notion answered it. Where that block is not
as the write left it, the answer has `body_version` null and the same `warning`, and the
`revert` is refused `version_conflict`. An edit made meanwhile elsewhere in the body, a page
in it renamed too, is not in that answer: the next write by the `body_version` given, or
the `revert`, is refused `version_conflict`, and the edit stays. So one `update_block`
takes one read of the body, and works on a body of up to about 125 requests to read.
After a 429, one in that read too, the body is read anew before the edit is sent. Where, by
how slowly the first read went, that would end after the answer is no longer waited for, the
edit is not sent, and the call is refused `busy`.

A name that another property holds is refused in `rename_property` and `add_property`, also
where another change of the same call frees it: Notion would give it with a number after it,
`Amount 1`. Free the name in a call of its own first; a swap of two names takes three calls. A
`revert` that would ask for such a name is refused `invalid_value`, and names the property
that holds it.

An `update_schema_destructive` that deletes or converts a files property reads the rows that
hold files, 100 to a request, and then the schema once more before its request: an option or a
property a person changed meanwhile stops the write, `version_conflict`. A file put in the
property once its row was read is lost and not named in `lost_files`.

After an `update_schema` or an `update_schema_destructive` the schema is read once more.
Where it is not, in every property, the one Notion answered the change with — someone
edited it meanwhile, or Notion gives it in another form, or late — the change has landed,
but its answer has `schema_hash` and `version` null and a `warning` that names the
properties that differ, and the `revert` of an `update_schema` is refused
`version_conflict`, so that it does not erase the edit (`invalid_value` where it added a
property or an option: such a change has no `revert` at all, its other parts
included): read `describe` before the next
change. So it is where Notion's answer was lost and that read found the change there, and
where the answer did not give the properties.

The answer of an `update_schema`, an `update_schema_destructive` and the `revert` of an
`update_schema` shows what changed under two keys. `diff` holds the properties, by the
name each had before: `{"Notes": [before, after]}`. `collection_diff` holds the title and
the icon of the collection, those the call set and no other: `{"title": ["Old", "New"],
"icon": [null, "🌱"]}`, and `{}` where it set neither. A property may itself be named
`title` or `icon`, which is why they are apart. The title is shown as plain text, so
a title written over the same words in other formatting shows as the same on both sides;
an icon is an emoji as text, `null`, or another icon as Notion gives it, without the
signed link of an image Notion hosts. A `dry_run` shows neither key.

### What a revert does

`revert` takes the `write_id` of one write that is done and does the reverse of it. Where
someone changed since what the write left, it is refused `version_conflict`. A new name,
schema or rows of a database that a `create_database` made or a `restore_database` brought
back do not stop it: the database goes to the trash all the same.

It does no more than the table below says, and what goes to the trash may hold the work of
others: call it with `dry_run` first.

| The write | Its revert | Level |
|---|---|---|
| `update_page` | puts back the values and the icon, formatting included; a relation keeps its links to pages in the trash, and gets back those the write took out, as told below; refused where the answer has `not_as_asked` | `write` |
| `create_page`, `restore_page` | sends the page to the trash; refused where its fields, body, icon or cover are not those the write left | `delete` |
| `trash_page` | brings the page back | `delete` |
| `append_body` | sends the blocks it made to the trash | `write`, and more for blocks that hold a page or a database |
| `replace_body` | puts back the body before | the same |
| `update_block` | puts back the markdown of the block | `write` |
| `delete_blocks` | takes the blocks out of the trash, where each stood at the end of its parent with only blocks of the same call after it; Notion brings a block back to the end, so any other delete is refused; so is one a block of which is not in the trash where the delete left it, moved to another place and deleted there say: it would come back there | as for the delete |
| `attach_file` | takes the file off the page or out of the property | `write` |
| `move_page` | moves the page back to the parent it left | `admin` on both places |
| `update_schema` | puts back names, configurations, the title and the icon | `admin` |
| `update_database`, `update_view` | puts back the fields it changed | `admin` |
| `create_database`, `restore_database` | sends the database to the trash with every row | `admin` |
| `trash_database` | brings the database back with its rows | `admin` |
| `create_view` | deletes the view for good | `admin` |

`update_page_destructive`, `update_schema_destructive`, `apply_template`,
`apply_template_destructive`, `add_comment` and `delete_view` have no revert. A revert is a
write too, and can be reverted, but for that of a `create_view`, a `delete_blocks` or an
`attach_file`. A write that was to put a page or a database in the trash, or to take it out,
and found it so already changed nothing: its `revert` is refused, a revert's own too, and names
the tool that does it all the same.

**Links to pages in the trash.** The `revert` of an `update_page`, or of the `revert` of one, asks
Notion about each page that `warning` named in the answer to the write as kept in a relation or as
taken out of it, before it writes anything, one request a page, a page named in two relations too.
Of a page the write kept:

- It is in the trash still: its link goes back with the list, one the write itself added too, for
  Trove cannot tell which were there before. Where that makes more than 100 pages, the `revert` is
  refused, as told below.
- It is out of the trash, and the relation does not show it: someone took it out of the relation
  since. It is not put back, and `warning` names it.
- Notion finds no such page: it was deleted for good, or closed to the integration. Notion would
  refuse the whole write, so the `revert` is refused `invalid_value`. Open the page to the
  integration and revert again, or put the values back with `update_page`, without that link.
- Notion does not tell, or refuses to give the page (403, 400): `notion_error`, with nothing
  written. Revert again. If it ends the same way then, put the values back by hand, as below.
- The call has no time left to ask: `notion_error`, with nothing written. There are many such
  pages, the page has long lists, Notion is slow, or other writes were waited for. Lists of 25 or
  more are read whole, 100 entries a request: at the usual speed of Notion there is time for some
  60 such requests, less one for every two pages in the trash. Revert again later. If it ends the
  same way then, put the values back by hand, `update_page` with those in `before` of the write
  (`list_writes`): the links to pages in the trash are then lost for good.

Of a page whose link the write took out, by the ids in `lost_links` in `after` of the write:

- It is in the trash still, or out of it and not in the relation: its link goes back with the list,
  for it was the write that took it out.
- Notion finds no such page, or refuses to give it (403, 400), or has it in another database now:
  its link is not put back, `warning` names it, and the rest of the `revert` goes on.
- The list before and the pages the write kept leave no room for it in the 100 pages a relation
  takes: the same.
- Notion does not tell, or the call has no time left to ask: `notion_error`, with nothing written, as
  above. By hand, add the ids in `lost_links` to the list: one left out is lost for good.

A write journaled before `lost_links` was kept is reverted without them.

Asking takes a while, so the page is then read again, its lists of 25 or more too, before anything is
written. A page edited meanwhile, or moved, stops the `revert`: `version_conflict`, or `forbidden`
where the profile holds no right to the new place. So does one put in the trash: `invalid_value`,
as it is where the page was there before the call.
Nothing is written then. A page of the relation restored meanwhile is such an edit, for the relation
shows it again. The `dry_run` looks again too, and is refused the same.

A page that was restored, taken out of the relation and put in the trash again, alone or with its
database, cannot be told from one that never left the trash: its link comes back.

**Values no request puts back.** A person may have written more than a request takes: a relation of
more than 100 pages, a text of more than 100 texts of their own marks or link, fields of more than
500 KB in all. The `revert` of an `update_page` over such is refused `invalid_value` whole, with
nothing written, and tells the way by hand: `update_page` with the values in `before` of the write
and, for the list of a relation, the ids in `lost_links` of its `after` too, in several calls where
one is too large. So go back 100 pages of a relation and a text of up to 200,000 characters with no
formatting, a call being of 500 KB at most. What is past that goes back only in Notion.

**What goes to the trash along with a page.** The pages and databases inside it go too, as they
are now, with what people wrote in them since. A linked view of a database that stands elsewhere
goes alone: the database stays. The answer, and that of the `dry_run`, lists them in `inside`:
`type`, `id` and `title` of each that stands in the body of the page, in the order of the body; a
linked view is a `database` there too. The list holds the first hundred; where there are more,
`inside_more` is true and `warning` gives their number. `inside` is empty where there are none.
What is inside those pages and databases is not looked at, and an edit made there is not told of.
Such an edit does not stop the revert; a page or a database put into the page, renamed or taken
out since the write does, as a change of its body, and so does a change of the icon or the
cover of the page itself. Comments are not compared and not named. `restore_page` brings all of
it back while Notion keeps it. Comments on a block go with the block.

**A property that came or left since.** A property added to the collection after the write, or
gone from it, does not stop a revert that puts values back or takes a page out of the trash: it
is left as it is. A revert that sends the page to the trash goes on past a new property only
where that is empty (a status, where it is the option Notion gives by itself), and is refused
`version_conflict` once one left. A relation to a database the integration lost access to leaves
the page. The `revert` of a write that did not touch it goes on; one that would put that relation
back is refused until the access is given again. The `revert` of a write made by 0.4.0 or older
is refused once a property was added to the collection or left it: undo it by hand.

**What stays.** An option that `create_page` or `update_page` made (`options_created`) stays in
the schema: remove it by hand in Notion. So does a property that `move_page` added to the
collection the page went to. An `update_schema` that added a property or an option is refused
whole, and nothing of it is put back.

**The revert of a `move_page`** is a move like any other, and Notion does with it what it does
with any. Into a collection it adds to the schema the properties the page has and the
collection lacks, and values may be lost: `dry_run` lists them in `adds_to_schema` and
`values_lost`. A value that Notion did not keep when the page left is not written back. A page
moved from the top of the workspace, or from under a block, has no revert.

**A write broken off.** An `append_body` or a `delete_blocks` whose outcome is not known, for the
answer to a request of it was lost or `trove-sync` ended in the middle, has a `revert`: it reads
the body, tells by it what of the write landed, and takes that back. Where nothing of it landed
so far, it says so (below). An `append_body` broken off before the answer to one of its requests
came is refused where that request landed: the refusal names the blocks known to be its own, and
the rest are taken out by hand. It is refused so too where someone edited the body since. For a
`delete_blocks` an edit elsewhere in the body does not matter; one that moved its blocks, or
changed what stands at the end where they stood, does. Where one call does not read all its blocks
in the trash, it brings back those it read; `list_writes` gives the delete as `unknown` until a
`revert` has read the last of them. A `replace_body` has a `revert` only
where the answer to the trash of an old block was lost (below). One that lost the answer to the
new text, or that `trove-sync` ended in the middle of, has none, nor has a write that an older
version of `trove-sync` was killed in.

**After an answer that was lost.** The request may land once the call has ended, and so may one
that `trove-sync` was stopped at. Where nothing of an `append_body` or a `delete_blocks` stands when
its `revert` reads the body, the `revert` is refused `invalid_value`, "did not land so far, or was
undone since", nothing is sent, and `list_writes` goes on giving the write as `unknown`, however much
time went by: Notion names none after which a request no longer lands. Only a write that was stopped
before any request of it went is closed as `failed`. For a `delete_blocks` the refusal names the
blocks that may go to the trash yet, or, where `trove-sync` was stopped, each that may be the one.
It says what brings each back once it is there: `revert`, or, for a block that others stood after,
the page history in Notion. The blocks of an
`append_body` no `revert` takes out, for the journal does not know their ids: `read_body` before the
next write, and where they came, `read_body` `with_ids`, then `delete_blocks` them. Nothing is left to
revert then, and a `revert` again is refused all the same. Where a part of
the write landed, the `revert` takes that back, and its `warning` says that one more request of the
write may land yet. A `delete_blocks` sends the request to trash a block a second time where the
answer to the first was lost, and the one without an answer may land after the `revert`, even where
the delete itself was answered `ok`: it takes the block the `revert` brought back to the trash
again. The `warning` names each such block, or, where `trove-sync` was stopped, each that may be the
one, and a block that went there so comes back from the page history in Notion, not by `revert`. A
`dry_run` of the `revert` has the same `warning`. In its text, so has the refusal of each `revert`
after, the write already reverted, and that of a `revert` of blocks that did not stand at the end of
their parent. `late_trash` in `after` of the
`delete_blocks` holds the ids; where the journal could not be written, the answer of the delete, an
`internal error`, names the blocks instead, and no `revert` does. The `revert` of an `update_page`, a `trash_page` or a `restore_page` that
`trove-sync` was stopped in says so too where the page holds what it held before: look at the page
before the next write.

Where a block to send to the trash, or to take out of it, had not moved when it was last read, the
call is `outcome_unknown` whatever ended it, and says how many moved at least. A revert of an
`append_body`, a `replace_body` or a `delete_blocks` that ended so does not stop the next one:
call `revert` again with the same `write_id`. It reads the body and goes on from there, with that
block moved since or not. Where that body is not one the first could have left, it is refused
`version_conflict`, nothing sent; so it is where the block is out of the body for it was moved to
another page, not sent to the trash.
Where the request that may land yet is one that writes blocks, the body before or those of an
append put back, the next `revert` writes them itself, and its `warning` names the revert before:
once that request lands its blocks are in the body a second time. `read_body` before the next write.
Where that next one was stopped before it answered, the `warning` is in the answer of the one after.
Where a `revert` of a `delete_blocks` stopped part-way, or its outcome is not known, `revert` with the
`write_id` of that one goes on with it too: it brings back what is still in the trash, and does
not undo what came back.

A revert of an `update_page` or an `update_block` is made by the next one where it did not
land. Where all that the write changed is as it was before it, the next one is refused
`invalid_value`: there is nothing to revert. Where all that an `update_page` changed is as it left
it and something else of the page is not, the refusal is `version_conflict` and names what someone
edited. Of any other value, and of an `update_schema`, an `update_database`, an `update_view` or
a `move_page`, the refusal says that it is not known whether the revert before left it so or
someone edited it; of an `update_block` it is `invalid_value`. So it is where Notion does not give
at once what stands there now: a refusal waits for no such reading. Nothing is sent in any of these.

A `replace_body` that ended so has a `revert` too, from the body with that old block and from the
one without. Where the block still stands, the revert first sends it to the trash again, and
writes the body before once it is there: a request that lands late then takes nothing of that
body away. Where that block is the first of the old ones, a copy of it goes in its place, at the
start, and the others are left as they stand, with their ids and comments, also where that revert
is broken off and called again; where others went to the trash before it, the body before is
written whole, as new blocks. While Notion does not take that request, the revert writes nothing,
and is to be called again.

The revert of a `delete_blocks` that ended so does the same: a block that still stands is sent
to the trash again first, and then comes back with the others. With none of the blocks in the
trash there is nothing to bring back so far: the revert is refused, and is to be called again if
that block goes there. The block that still stands is not sent to the trash where one of the
blocks deleted held a page or a database, where someone has put one in that block since, where it
did not stand at the end of its parent, or where one call has the time to bring back the others
alone. It is left where it stands, and `warning` says that it may go to the trash yet, in the
`dry_run` too. Where the others would then come back after it and not before, the revert is
refused, and nothing is sent. Once the others are back the delete is reverted: a block of it that
goes to the trash after that, left where it stood or brought back before the lost request
landed, is brought back from the page history in Notion.

After a wait the revert of a `delete_blocks` reads the body again only before such a trash: a
block taken out of the trash twice takes no edit away. A block of it that someone moved
elsewhere is named with the place it stands in: move it back to where it stood and, where the
answer says so, trash it there; the revert then goes on.

**A trash that Notion refuses.** Where it answers that of a revert with 400, 403 or 404, or
with the 429 `public_api_request_blocked`, which no wait ends, the revert again would be refused
so too: the answer names the block. Trash it in Notion and call `revert` again, which goes on
past it. After any other 429, or while Notion is not available, call it again as it is.

**What `dry_run` answers.** For most writes `notion_request`, the request it would send. For a
file, `name` with `block_id`, or with `property` and `beside`, the files that stay. For blocks,
counts: `restore`, with `left` where one call does not bring all back, or `trash` and `left`,
with `blocks` where a body before is written back; one that is written back may give
`notion_request` instead of `trash` and `left`.

## Four things it refuses to fake

**A truncated relation is not a count.** Notion caps a relation property in a
page response, and an author with 90 manuscripts can arrive with 25 of them.
The sync reads such a property whole; what it could not read whole is marked,
and TroveMCP flags those fields in every answer that reads them, not only in
`describe`. To count what points at a page, ask the items that point at it
([how](#what-points-at-a-page)): each carries its pointer whole.

**A window is not a corpus.** Where you keep only the recent part of a database
(`window_days`), answers say so and carry the date it begins at, instead of passing
that part off as the whole.

**A missing collection is not an empty one.** If the sync has not registered a
collection, its schema cannot be read, or Notion answers 404 for its data source
(deleted, or the integration has no access to it: Notion answers the same for both), the
honest answer is "this source is unavailable", not `0`. That `0` would be worse than an
error, because every other number in the response stays correct. The refusal says what to
look at: that the database is there in Notion, that the integration is connected to it,
and that the token is of that integration. A 403 (the token lacks a permission, or the
workspace is past a limit) says nothing of the data source being gone: its rows are served
as stale, with a warning that names the refusal and when the rows were read.

A database that is gone does not hold back the rest. One the sync found by itself, put
in the trash or no longer shared with the integration, is refused by its name as above,
and once the sync has confirmed that it is gone it no longer makes the `freshness` of
`describe`, `inspect_sync` and `list_writes` stale. `problems` in `inspect_sync` goes on naming it, and
`gone_at` in its `sync_state` is when that was confirmed: for one in the trash by the
next full pass (`[sync] full_interval_s`, 15 minutes by default), and for one not shared
any more by a full pass that meets a 404 for the second time, with a search that did not
find it, about 30 minutes, and longer while the search for databases fails. Until then the
answers are stale. Its pages and bodies stay in the database, and it is asked for once a
full pass and at a start of `trove-sync`, so one taken out of the trash in Notion, or shared
again, is answered again within `full_interval_s`. One that Trove brings back
(`restore_database`, or `revert` of its `trash_database`) is read by the next pass; where
it is still refused by its name until then, the refusal and `problems` say that Trove took
it out of the trash, not that it is there. A database named in `[[sources]]` is one you
asked for: it is never taken for gone so, and keeps the answers stale until it is back or
out of `trove.toml`.

**A stale database is not fresh data.** A sync can lag or fail. Every answer from
the copy states by how much and warns past a threshold you set (`[sync]
stale_after_minutes`, 20 by default). It never refuses to answer: working while
the API is down is half the point. An answer read from Notion at the call
(`list_comments`, `list_templates`, `list_views`, and `read_body` with `source` `live`)
has no `freshness`: there is no copy in it to be behind. Nor has
the answer of a tool that writes, that of its `dry_run` included, nor a refusal.

## What it does not do

- **No page bodies in the database, unless you turn them on.** By default it
  holds page properties, not block content. With a `[write]` table, `read_body`
  reads a body live from Notion through the sync daemon. Without `[bodies]` there
  is no `search`, and with neither that nor `[write]` no `read_body`: results
  include each page's `id` and `url`, so a Notion client can fetch the body when
  you actually need it.
  `[bodies] enabled = true` makes the sync keep every
  page's body too, read between its passes within `[bodies] rpm` requests a
  minute, even when a pass takes longer than the interval (see
  `trove.example.toml`). Restart `trove-sync` and the clients after turning it on
  or off: a server already running goes on as it started. A body is read again
  when its page is edited or its body written through the daemon (or may have been, by a write the daemon
  was stopped in), or when a page or a database under it, in a block of it too (a toggle, a
  column), is made, moved, renamed, sent to the trash or brought back through the daemon, once
  more after the minute
  of an edit (Notion stamps edits to the minute), and in any case a week after
  its last read, or up to an hour later (those due are looked for once an hour):
  Notion does not mark a page edited when another program deletes a block of it, or
  brings one back, through the API (seen of a block of the top level and of one in a
  toggle), when it renames a page or a database under it, or when it moves a page
  under it, sends it to the trash or brings it back.
  Whether it does when someone renames a page under it in the app was not asked.
  So a page or a database in a block waits for that week too where the daemon could not read
  which page the block is in: the block is in the trash, not shared or more than 16 blocks
  deep, Notion failed or limited the read, or the call had waited too long to ask.
  Such a block or page may stay in, or be missing from, `read_body` answered from the database,
  `search` and a condition of `query` on `body` for that week or a little more, with nothing to
  say so; `body_synced_at` tells when the body was read.
  Read live (a page edited since, or `with_ids`), a body is current.
  `read_body` then answers from that copy
  while the page has not been edited since, the sync is not behind and its last read of
  the body did not fail, and reads live otherwise; with the daemon down, with no
  `[write]`, or where Notion fails the live read, however it does, a copy that may be
  behind comes marked `body_stale`, with the reason in `warning`. Where Notion asks to
  wait, that copy may take up to three minutes to come: the wait is waited out first, and
  the page read again. Where Notion refuses the page or a block in it (403 or 404), the
  copy is not given and the call is refused `notion_error`, for the page may be deleted
  for good, or closed to the integration; for one in the trash the copy answers, unless
  the live read meets a 403 for a page above it. A copy the sync holds, having found the
  page or one above it in the trash, is given with no live read, so a 403 that comes later
  does not withhold it. A page with no copy, and a read `with_ids`, whose ids no copy
  holds, have nothing to fall back on: any failure of the live read refuses the call. The
  requests spent on the bodies of
  a collection, and how many bodies they read, add up in its `sync_runs` row of kind
  `bodies`, one an hour.
  The text of a synced block, the original or a copy, is not shown by `read_body`, read live
  too: `<!-- notion:synced_block <id> -->` stands in its place. Nor is it found by `search` or a
  condition of `query` on `body`. So no older text of a copy is ever shown or found. What may be
  behind, until the body is read again a week after its last read, is the `body_version` of a page
  that holds a copy: an edit of the original, one made through Trove too, marks only the
  original's page edited. A write with that version is refused `version_conflict`; `read_body`
  then reads the page live, and a write with the version it gives goes through.
  With bodies kept, `query` also takes `where: {"body": {"contains": "text"}}`:
  the pages whose title or body holds the text (3 characters or more, case
  aside), found by a full-text index of the text as it is read, without the
  signs of markdown: `snake_case`, or a phrase with a bold word in it, is found
  as you see it in Notion, and a text copied from `read_body` with its
  backslashes is not. The `fragment` of `search` is of that same text. `search` and `query`
  find the text as the sync last read it, also where a later read of the page failed. The sync
  builds the index from the bodies it keeps, with no request to Notion, between
  its passes, and by itself again when a new version reads the text in another
  way: about 15 seconds for 5,000 pages of 4,000 characters while no body is
  read, and longer while calls through the daemon are under way. Meanwhile the
  index before answers, if there is one, and the answer says so in `degraded`; a
  page it finds by the markdown alone has `fragment: null`.
  A letter is found whether it was typed as one character or as two (`é`).
  The database takes more room for that time, and the file does not shrink after
  it. The index needs a SQLite with FTS5's trigram tokenizer and
  `contentless_delete` (3.43 or later); without them a sync with `[bodies]` on
  ends at its start with 2 and says so in one line.
- **No write without a profile.** The server opens the database read-only and never
  writes Notion itself; only `trove-sync` writes, what a call asks for and the
  profile file lets it.
- **No network from the server.** If `trove` ever needs a token, something has
  gone wrong with it.

## Listed on Glama

The [Glama page of TroveMCP](https://glama.ai/mcp/servers/breakneck-git/trovemcp)
lists the tools this server offers and shows its quality score.

## Development

```bash
uv sync                                  # project + pytest, pytest-xdist, mypy and ruff, into .venv
uv run python tools/full_test_run.py     # the full run, behind a local lock: one at a time
uv run ruff check                        # lint, as CI runs it
uv run mypy                              # types of src, tests, tools and examples, as CI runs it
uv run python tools/text_guard.py FILE   # an issue or release notes, before they are published
```

The wrapper runs `uv run pytest -q` in parallel processes (pytest-xdist: `-n 4`, or
`--workers N`, or `TROVE_TEST_WORKERS=N`; 0 runs it in one process) and exits with
pytest's exit code (without a `TROVE_DEPLOYMENT_GUARD` file its last line says the
deployment guard did not run, see CONTRIBUTING.md); with 125 when it cannot start: a count of workers that is not a
whole number of 0 or more, or a lock path that is not a plain file. Before the queue
it runs the lint job of CI (`ruff check` and `mypy`, both with `--locked`); if either
fails it exits 123 without running the tests or taking the lock. If another full
run holds the lock it prints who holds it and waits; extra arguments go straight to
pytest, and a `-n` among them wins. For a quick run of a single file while working,
`uv run pytest tests/test_query.py` is fine.

Tests build their own synthetic databases (`tests/db_fixtures.py`) and never
touch a real workspace.

## Licence

MIT.
