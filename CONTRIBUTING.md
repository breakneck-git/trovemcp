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
uv run ruff check        # lint, as CI runs it
uv run mypy              # types of src, tests, tools and examples, as CI runs it
```

Tests build their own synthetic databases (`tests/db_fixtures.py`) and never
touch a real workspace.

One marker is left out of that run, and of CI: `host`
(`tests/test_readonly_account.py`), which checks that an account allowed only to
read a live sync database cannot write to it. It is run by hand, on the machine
that runs the sync, as that reader:

```bash
TROVE_LIVE_DB=<sync database> TROVE_SYNC_USER=<sync account> \
TROVE_READER_GROUP=<readers' group> \
uv run pytest -m host tests/test_readonly_account.py
```

A test without one of the three variables it needs is skipped, so read the
summary: a skipped `host` test checked nothing.

## Tests and data

- Use synthetic data only: invented collections, fields and names
  (`example_db`, `Status`, `Owner`). No real workspace, id, token, path, host or
  person, in code, tests, examples, comments or commit messages.
- A change comes with a test that goes through the same entry a user of the code
  uses (a tool call, the config, the sync) and checks what that user sees. A test
  that passes with empty function bodies does not count.
- `tests/surface.json` holds what users rely on (README, *What stays stable*): change it, by
  `uv run python tests/surface.py`, together with an entry in `CHANGELOG.md`; a removal or a
  renaming is marked **Breaking** there.
- The repository is in English; `tests/test_english_only.py` checks it.
  `tests/test_synthetic_guard.py` also scans the tracked files for the ids,
  hosts and names of one deployment, which it reads from a file the maintainers
  keep outside the repository (`TROVE_DEPLOYMENT_GUARD`); without that file, as
  for any outside contributor, those two scans are skipped, and that is fine.
- Text published outside git (an issue, a comment, release notes) goes through
  the same rules first: `uv run python tools/text_guard.py FILE` (or the text on
  stdin) exits 1 and names the line when it finds something.

## Commits

- One change per commit, on top of the main branch.
- The subject says what is true now, in the style of the history: `A page restored while the gone check runs is not marked gone`,
  `Config lookup: without TROVE_CONFIG only the per-user trove.toml is read`.
  A prefix such as `Test:` or `Config:` names the area when it helps.
- The body says why, and what was wrong before.

## Releasing

Once for the repository, before the first release: on PyPI add a [pending
publisher](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/)
(project `trovemcp`, the repository's owner and name, workflow `release.yml`,
environment `pypi`), and on GitHub make the environment `pypi`. In the GitHub
settings of the repository turn Pages on with GitHub Actions as its source, and
set as its custom domain the host of the `canonical` link of `site/index.html`.

Then for each release:

1. Set the new version in `pyproject.toml` and in both places of `server.json`,
   and run `uv lock`.
2. In `README.md` change the version of every `v<old version>` and of every
   `trovemcp@<old version>`, which has no `v`, to the new one (the commands that
   install a release and the "Upgrading" section; check that what that section
   says of the schema still holds), and in `site/index.html` every place the
   version is named. For a new minor version, name it in the table of
   `SECURITY.md` as the one supported, and the one before as not.
3. In `CHANGELOG.md` put what is under `[Unreleased]` under
   `[<version>] - <date>`, and at the bottom point `[Unreleased]` at
   `compare/v<version>...HEAD` and add the link of `[<version>]`.
4. Run `uv run pytest tests/test_packaging.py tests/test_site.py`: they fail
   while one of these is behind. Commit and push to `main`. Then see that the run of
   "CI (lowest versions)" on that commit succeeded: the release does not run it.
5. Push the tag `v<version>` on that commit: `.github/workflows/release.yml` runs
   the tests of CI, checks that the tag, `pyproject.toml` and both versions of
   `server.json` agree, builds from a fresh checkout and publishes to PyPI. If the
   environment `pypi` has required reviewers, the run stops before it publishes until
   one of them approves it on the page of the run. Then,
   with no token of the repository, it publishes `server.json` to the MCP Registry
   (`mcp-publisher` signed in by GitHub OIDC) and makes a GitHub Release of the tag
   with the version's section of `CHANGELOG.md` and the files built. When the
   release has succeeded, `.github/workflows/pages.yml` deploys `site/`. Do
   not publish a build made in a working clone. If a job failed or the macOS job
   got no runner ("The job was not acquired by Runner of type hosted"), re-run the
   failed jobs of that run: what is already published is skipped.

   To change the page between releases, make a branch from the tag of the last
   release, change the page of that tag there (do not take `site/` from `main`
   whole), run `uv run pytest tests/test_site.py` on the branch and push it. Then
   run `pages.yml` by hand on `main`, with the branch as `ref`: it refuses a page
   whose `src/` is not that of the release, or which lists a tool the release does
   not have, as the page of `main` may describe what is not released yet. Its
   other words are checked by nobody but you.
   Make the change on `main` too where it holds there, or the next release undoes it.
6. To raise the `mcp-publisher` the workflow uses, set `MCP_PUBLISHER_VERSION` to
   its release tag and `MCP_PUBLISHER_SHA256` to the digest of
   `mcp-publisher_linux_amd64.tar.gz` in that release's checksums file.

## Pull requests

Keep them small and say what the change does and how you checked it. Update
`CHANGELOG.md` under `[Unreleased]` when a user can notice the change.

By contributing you agree that your work is released under the [MIT
licence](LICENSE).

This project follows the [Code of Conduct](CODE_OF_CONDUCT.md).
