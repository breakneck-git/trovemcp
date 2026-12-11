# Contributing

Thanks for looking at TroveMCP. Issues and pull requests are welcome at
<https://github.com/breakneck-git/trovemcp>. For a security problem, see
[SECURITY.md](SECURITY.md) instead of opening an issue.

## Set up

You need Python 3.11 or newer and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/breakneck-git/trovemcp.git
cd trovemcp
uv sync
```

## Check your change

```bash
uv run pytest            # the tests; add a path to run one file
uv run mypy src          # the types (also run by tests/test_types.py)
```

Tests build their own synthetic databases (`tests/db_fixtures.py`) and never
touch a real workspace.

## Tests and data

- Use synthetic data only: invented collections, fields and names
  (`example_db`, `Status`, `Owner`). No real workspace, id, token, path, host or
  person, in code, tests, examples, comments or commit messages.
- A change comes with a test that goes through the same entry a user of the code
  uses (a tool call, the config, the sync) and checks what that user sees. A test
  that passes with empty function bodies does not count.
- The repository is in English; `tests/test_english_only.py` checks it.
  `tests/test_synthetic_guard.py` also scans the tracked files for the ids,
  hosts and names of one deployment, which it reads from a file the maintainers
  keep outside the repository (`TROVE_DEPLOYMENT_GUARD`); without that file, as
  for any outside contributor, those two scans are skipped, and that is fine.

## Commits

- One change per commit, on top of the main branch.
- The subject says what is true now, in the style of the history: `A page restored while the gone check runs is not marked gone`,
  `Config lookup: without TROVE_CONFIG only the per-user trove.toml is read`.
  A prefix such as `Test:` or `Config:` names the area when it helps.
- The body says why, and what was wrong before.

## Releasing

1. Set the new version in `pyproject.toml` and in both places of `server.json`
   (`tests/test_packaging.py` keeps them together), run `uv lock`, move
   `[Unreleased]` of `CHANGELOG.md` under the version.
2. Push the tag `v<version>`: `.github/workflows/release.yml` tests, builds and
   publishes to PyPI.
3. Once PyPI has it, publish `server.json` to the MCP Registry with
   [`mcp-publisher`](https://github.com/modelcontextprotocol/registry):
   `mcp-publisher login github`, then `mcp-publisher publish`.

## Pull requests

Keep them small and say what the change does and how you checked it. Update
`CHANGELOG.md` under `[Unreleased]` when a user can notice the change.

By contributing you agree that your work is released under the [MIT
licence](LICENSE).

This project follows the [Code of Conduct](CODE_OF_CONDUCT.md).
