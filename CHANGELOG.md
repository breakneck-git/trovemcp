# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- `SECURITY.md`, `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md` and this changelog;
  licence, authors, classifiers and project URLs in the package metadata.

### Changed

- Config lookup: without `TROVE_CONFIG` only the per-user `trove.toml` is read,
  never one in the working directory.
- Config paths: a relative path in `trove.toml` (`db_path`, `export_dir`,
  `[write]`) starts at the config file's folder, not the working directory.

### Fixed

- A page restored while the gone check runs is no longer marked gone: the full
  pass and the daily sweep date the marks by the first answer that showed a
  page gone, and a row written after that answer stays as it is.
- A write to a page of a collection takes the level where Notion has the page
  now; a write to a page outside databases reads where Notion has it too.
- A write an earlier daemon was stopped in is reported as unknown, and its
  revert reads the page first.
- Stopped writes are closed only once the write socket is this process's.

## [0.1.0]

First public release.

- MCP server over stdio that answers questions over a local SQLite database kept
  in step with a Notion workspace; read-only, no network calls, no key.
- Tools to read: `describe`, `query`, `search`, `aggregate`, `briefing`,
  `project_dossier`, `status`, `writes`; `read_body`, `comments` and
  `list_templates` with a `[write]` table; `list_views` with the `admin` profile.
- Writing by profile (`write`, `comment`, `delete`, `admin`): pages, bodies,
  comments, templates, schemas, databases and views, with a journal and
  `revert`; off unless the config gives a profile.
- `trove-sync`: reads every data source shared with a Notion integration into
  the database, keeps it current, optionally keeps page bodies with full-text
  search, and publishes a JSON export folder checked by `trove-export-check`.
- Every answer carries its freshness; truncated relations, rolling windows and
  missing collections are marked, not passed off as complete.
- A synthetic demo database generator in `examples/`.

[Unreleased]: https://github.com/breakneck-git/trovemcp/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/breakneck-git/trovemcp/releases/tag/v0.1.0
