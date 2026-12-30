"""The web page in site/, which GitHub Pages serves as it is.

It names the version of the package, holds every file it loads, takes nothing from
another host, links to parts of itself and of the repository that are there, and shows the
tools the server lists. .github/workflows/pages.yml deploys it only while the release it
names has the code it describes.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import textwrap
import tomllib
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from markdown_it import MarkdownIt
from surface import listed_tools

ROOT = Path(__file__).resolve().parent.parent
SITE = ROOT / "site"
PAGE = (SITE / "index.html").read_text(encoding="utf-8")
STYLE = (SITE / "style.css").read_text(encoding="utf-8")
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
REPOSITORY = PROJECT["urls"]["Repository"]


class _Tags(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str]]] = []
        # The text of each <code>, which is what its Copy button takes.
        self.codes: list[str] = []
        self._in_code = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, {name: value or "" for name, value in attrs}))
        if tag == "code":
            self.codes.append("")
            self._in_code = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "code":
            self._in_code = False

    def handle_data(self, data: str) -> None:
        if self._in_code:
            self.codes[-1] += data


def _read(text: str) -> _Tags:
    parser = _Tags()
    parser.feed(text)
    return parser


def _tags() -> list[tuple[str, dict[str, str]]]:
    return _read(PAGE).tags


def _address() -> str:
    (address,) = [
        attrs["href"] for tag, attrs in _tags() if tag == "link" and attrs.get("rel") == "canonical"
    ]
    return address


def _meta() -> dict[str, str]:
    return {
        attrs["property"]: attrs["content"]
        for tag, attrs in _tags()
        if tag == "meta" and "property" in attrs
    }


def _css_refs(text: str) -> list[str]:
    return re.findall(r"""url\(\s*['"]?([^'")]+)""", text) + re.findall(
        r"""@import\s+['"]([^'"]+)""", text
    )


def _file_refs() -> list[str]:
    """What the page and its style load, and the local files it links to."""
    refs = _css_refs(PAGE) + _css_refs(STYLE)
    for tag, attrs in _tags():
        refs += [attrs[name] for name in ("src", "poster", "data") if name in attrs]
        refs += [one.split()[0] for one in attrs.get("srcset", "").split(",") if one.strip()]
        if tag == "link" and attrs.get("rel") != "canonical":
            refs.append(attrs["href"])
        if tag == "a":
            link = urlsplit(attrs.get("href", ""))
            if link.path and not link.scheme:
                refs.append(attrs["href"])
    return refs


def test_every_version_the_page_names_is_that_of_the_package() -> None:
    """A release that forgets the page is red: its commands would install the one
    before. Any `x.y.z` in the page counts, as for .github/workflows/pages.yml."""
    assert set(re.findall(r"[0-9]+\.[0-9]+\.[0-9]+", PAGE)) == {PROJECT["version"]}


def test_the_commands_of_the_demo_fetch_this_repository_at_this_version() -> None:
    lines = [line for code in _read(PAGE).codes for line in code.splitlines()]
    clones = [line for line in lines if line.startswith("git clone")]
    checkouts = [line for line in lines if line.startswith("git checkout")]
    assert clones == [f"git clone {REPOSITORY}.git"]
    assert checkouts == [f"git checkout v{PROJECT['version']}"]


def test_the_page_names_its_own_address() -> None:
    """A card of a link finds the picture only by its whole address."""
    address = _address()
    assert address.startswith("https://") and address.endswith("/")
    assert _meta()["og:url"] == address
    assert _meta()["og:image"] == address + "og.png"


def test_every_file_of_the_page_is_in_site_and_none_is_of_another_host() -> None:
    # It would move every address of the page.
    assert "base" not in {tag for tag, _ in _tags()}
    refs = _file_refs()
    # The reading finds what is there, in the page and in the style.
    assert {"style.css", "script.js", "favicon.svg", "fonts/besley.woff2"} <= set(refs)
    foreign = [ref for ref in refs if urlsplit(ref).scheme or urlsplit(ref).netloc]
    assert not foreign, f"loaded from elsewhere: {foreign}"
    # The picture of a link's card is not loaded by the page, and is served by it.
    refs.append(_meta()["og:image"].removeprefix(_address()))
    missing = [ref for ref in refs if not (SITE / ref).is_file()]
    assert not missing, f"not in site/: {missing}"
    script = (SITE / "script.js").read_text(encoding="utf-8")
    # No address of a host, with a scheme or starting at `//` in a string.
    assert not re.search(r"""://|["'`]//""", script)


def test_no_drawing_takes_anything_from_elsewhere() -> None:
    drawings = {path.name: path.read_text(encoding="utf-8") for path in SITE.rglob("*.svg")}
    assert {"favicon.svg", "logo.svg"} <= set(drawings)
    outside: list[str] = []
    for name, drawing in drawings.items():
        refs = _css_refs(drawing)
        for _, attrs in _read(drawing).tags:
            refs += [attrs[one] for one in ("href", "xlink:href", "src") if one in attrs]
        outside += [f"{name}: {ref}" for ref in refs if not ref.startswith("#")]
    assert not outside, f"loaded from elsewhere: {outside}"


def test_every_link_within_the_page_leads_to_a_part_of_it() -> None:
    ids = {attrs["id"] for _, attrs in _tags() if "id" in attrs}
    links = [attrs.get("href", "") for tag, attrs in _tags() if tag == "a"]
    targets = {link.removeprefix("#") for link in links if link.startswith("#")}
    assert "install" in targets
    assert targets <= ids, f"no part of the page has this id: {targets - ids}"


def _anchors(markdown: str) -> set[str]:
    """The anchors GitHub gives the headings: lower case, punctuation dropped,
    spaces as hyphens, a repeat numbered."""
    tokens = MarkdownIt().parse(markdown)
    anchors: set[str] = set()
    for at, token in enumerate(tokens):
        if token.type != "heading_open":
            continue
        title = "".join(child.content for child in tokens[at + 1].children or [])
        slug = re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-")
        anchor, repeat = slug, 0
        while anchor in anchors:
            repeat += 1
            anchor = f"{slug}-{repeat}"
        anchors.add(anchor)
    return anchors


def test_the_links_of_the_page_into_the_repository_lead_somewhere() -> None:
    readme = _anchors((ROOT / "README.md").read_text(encoding="utf-8"))
    sections: list[str] = []
    for tag, attrs in _tags():
        link = attrs.get("href", "")
        if tag != "a" or not link.startswith(REPOSITORY):
            continue
        path, _, anchor = link.removeprefix(REPOSITORY).partition("#")
        if path.startswith("/blob/main/"):
            assert (ROOT / path.removeprefix("/blob/main/")).is_file(), link
        if anchor and path in ("", "/blob/main/README.md"):
            sections.append(anchor)
    assert sections, "the page sends nobody to README"
    assert set(sections) <= readme, f"no such section of README: {set(sections) - readme}"


def _words(html: str) -> str:
    """The text of a piece of the page as it is read: no tags, its spaces plain."""
    return " ".join(re.sub(r"<[^>]*>", " ", html).replace("&nbsp;", " ").split())


# The numbers the page may write as words.
_NUMBERS = {word: at for at, word in enumerate(
    ["one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"], start=1)}


def test_the_tools_and_their_numbers_are_those_the_server_lists(tmp_path: Path) -> None:
    """In three groups: with nothing added, what [write] and [bodies] add, what a profile
    adds."""
    def listed(*added: str) -> set[str]:
        (folder := tmp_path / "-".join(("with", *added))).mkdir()
        return {tool.name for tool in listed_tools(folder, **dict.fromkeys(added, True))}

    bare, writing, bodies = listed(), listed("writing"), listed("bodies")
    both, everything = listed("writing", "bodies"), listed("everything")
    (section,) = re.findall(r'<section class="tools".*?</section>', PAGE, re.DOTALL)
    groups = re.findall(
        r'<div class="set (\w+)">\s*<p class="edge">(.*?)</p>(.*?)</ul>', section, re.DOTALL)
    shown = {name: re.findall(r"<li><span>(\w+)</span></li>", tools) for name, _, tools in groups}

    assert {name: sorted(tools) for name, tools in shown.items()} == {
        "on": sorted(bare), "mid": sorted(both - bare), "off": sorted(everything - both)}
    counts = {name: [int(n) for n in re.findall(r"\d+", edge)] for name, edge, _ in groups}
    assert counts == {name: [len(tools)] for name, tools in shown.items()}

    told = _words(section).lower()
    (start, whole), = re.findall(r"(\w+) tools to start, (\d+) in all", told)
    (more,) = re.findall(r"setting up writing adds (\w+) more read tools", told)
    (rest,) = re.findall(r"the other (\d+) need a write profile", told)
    assert (_NUMBERS[start], int(whole), _NUMBERS[more], int(rest)) == (
        len(bare), len(everything), len(writing - bare), len(everything - both))
    assert "page texts add search, and read_body without writing" in told
    assert (both - writing, bodies - bare) == ({"search"}, {"search", "read_body"})
    # Each tool of the first group is explained below the groups, and what page texts add.
    explained = re.findall(r"<div><dt>(\w+)</dt>", section.split('<div class="writing">')[0])
    assert sorted(explained) == sorted(bare | {"search"})


def _git(repo: Path, *command: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=Example", "-c", "user.email=dev@example.com",
         "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *command],
        cwd=repo, check=True, capture_output=True)


def _write(repo: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Change")


def _page(command: str, *tools: str) -> str:
    listed = "".join(f"<li><span>{tool}</span></li>\n" for tool in tools or ("status",))
    return (f"<code>{command}</code>\n"
            f'<section class="tools">\n<ul>\n{listed}</ul>\n</section>\n')


def _registration(name: str) -> str:
    """A tool as src/ registers it."""
    return f"@tool(\n    name={name},\n)\ndef run() -> None: ...\n"


@pytest.fixture
def released(tmp_path: Path) -> Path:
    """A repository at the commit of its release 0.1.0, which its page names."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _write(repo, {"src/app.py": _registration('"status"'), "server.json": "{}\n",
                  "site/index.html": _page("pip install app==0.1.0")})
    _git(repo, "tag", "-a", "v0.1.0", "-m", "0.1.0")
    return repo


def _deploy(repo: Path, latest: str = "0.1.0") -> subprocess.CompletedProcess[str]:
    """Run the scripts of pages.yml one after another, as its job does, up to one that
    fails. For them the latest version on PyPI is `latest`; a wait for another ends at
    its first pause."""
    workflow = (ROOT / ".github/workflows/pages.yml").read_text(encoding="utf-8")
    scripts = [
        textwrap.dedent(body)
        for _, body in re.findall(r"^( +)run: \|\n((?:\1 +.*\n|\n)+)", workflow, re.MULTILINE)
    ]
    assert scripts and len(scripts) == len(re.findall(r"^[ -]+run:", workflow, re.MULTILINE))
    # An expression is put into a script as text, so an input in one would be run.
    assert not [script for script in scripts if "${{" in script]
    (tools := repo.parent / "tools").mkdir()
    for name, script in {"curl": "", "jq": f"echo {latest}\n", "sleep": "exit 1\n"}.items():
        (tools / name).write_text(f"#!/bin/sh\n{script}", encoding="utf-8")
        (tools / name).chmod(0o755)
    (passed_on := repo.parent / "github_env").touch()
    env = {**os.environ, "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
           "GITHUB_ENV": str(passed_on)}
    for script in scripts:
        lines = passed_on.read_text(encoding="utf-8").splitlines()
        done = subprocess.run(
            ["bash", "-ec", script], cwd=repo, check=False, capture_output=True, text=True,
            timeout=30, env={**env, **dict(line.split("=", 1) for line in lines)})
        if done.returncode:
            break
    return done


def test_the_page_of_a_release_is_deployed(released: Path) -> None:
    done = _deploy(released)
    assert done.returncode == 0, done.stdout + done.stderr


def test_a_fix_of_the_page_alone_is_deployed_between_releases(released: Path) -> None:
    _write(released, {"site/index.html": _page("pip install 'app==0.1.0'"),
                      "README.md": "The page is fixed.\n"})
    done = _deploy(released)
    assert done.returncode == 0, done.stdout + done.stderr


def test_a_page_of_code_that_is_not_released_is_refused(released: Path) -> None:
    """Until a release the page of main names the version before it, which is the latest
    on PyPI, and describes the tools of main."""
    _write(released, {"src/app.py": "inspect = 1\n"})
    done = _deploy(released)
    assert done.returncode == 1, done.stdout + done.stderr
    assert "code that release v0.1.0 does not have" in done.stdout
    assert "branch from the tag v0.1.0" in done.stdout


def test_a_page_of_a_version_with_no_tag_is_refused(released: Path) -> None:
    _git(released, "tag", "-d", "v0.1.0")
    done = _deploy(released)
    assert done.returncode == 1, done.stdout + done.stderr
    assert "no tag v0.1.0" in done.stdout


def test_a_page_that_names_no_version_is_refused_in_words(released: Path) -> None:
    _write(released, {"site/index.html": _page("pip install app")})
    done = _deploy(released)
    assert done.returncode == 1, done.stdout + done.stderr
    assert "names no version" in done.stdout


def test_a_page_with_a_tool_that_the_code_lacks_is_refused(released: Path) -> None:
    """The page of main on a branch from the tag: src/ is that of the release, and the
    page is not."""
    _write(released, {"site/index.html": _page("pip install app==0.1.0", "status", "inspect")})
    done = _deploy(released)
    assert done.returncode == 1, done.stdout + done.stderr
    assert "names the tool inspect" in done.stdout
    assert "change only the page of the tag" in done.stdout


@pytest.mark.parametrize("source", [
    'INSPECT = "inspect"\n',
    'Column(\n    name="inspect",\n)\n',
    'name="inspect"\n',
    'log(name="inspect")\n',
])
def test_a_name_that_the_code_does_not_register_a_tool_by_is_not_a_tool(
        released: Path, source: str) -> None:
    """src/ is full of names and constants that no tool has."""
    _write(released, {"src/app.py": _registration('"status"') + source,
                      "site/index.html": _page("pip install app==0.1.0", "status", "inspect")})
    _git(released, "tag", "-f", "-a", "v0.1.0", "-m", "0.1.0")
    done = _deploy(released)
    assert done.returncode == 1, done.stdout + done.stderr
    assert "names the tool inspect" in done.stdout


def test_a_part_of_the_name_of_a_tool_is_not_a_tool(released: Path) -> None:
    _write(released, {"src/app.py": _registration('"status"') + _registration('"read_body"'),
                      "site/index.html": _page("pip install app==0.1.0", "status", "read")})
    _git(released, "tag", "-f", "-a", "v0.1.0", "-m", "0.1.0")
    done = _deploy(released)
    assert done.returncode == 1, done.stdout + done.stderr
    assert "names the tool read," in done.stdout


def test_a_tool_registered_by_a_constant_of_another_module_is_found(released: Path) -> None:
    _write(released, {"src/names.py": 'INSPECT = "inspect"\n',
                      "src/app.py": _registration('"status"') + _registration("INSPECT"),
                      "site/index.html": _page("pip install app==0.1.0", "status", "inspect")})
    _git(released, "tag", "-f", "-a", "v0.1.0", "-m", "0.1.0")
    done = _deploy(released)
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.parametrize("item", [
    '<li><span class="new">inspect</span></li>',
    '<li><span>inspect</span> new</li>',
    '<li class="new"><span>inspect</span></li>',
    '<li>\n<span>inspect</span></li>',
    '<LI><code>inspect</code></LI>',
    '<li><span>status</span></li><li><em>inspect</em></li>',
    '<li\n class="new"><span>inspect</span></li>',
])
def test_an_item_of_the_list_that_is_not_read_as_a_tool_is_refused(
        released: Path, item: str) -> None:
    """It would be shown and not compared with the code."""
    page = _page("pip install app==0.1.0").replace("</ul>", f"{item}\n</ul>")
    _write(released, {"site/index.html": page})
    done = _deploy(released)
    assert done.returncode == 1, done.stdout + done.stderr
    assert "list items" in done.stdout


def test_a_list_elsewhere_on_the_page_is_not_of_tools(released: Path) -> None:
    page = _page("pip install app==0.1.0") + "<ul>\n<li><a>GitHub</a></li>\n</ul>\n"
    _write(released, {"site/index.html": page})
    done = _deploy(released)
    assert done.returncode == 0, done.stdout + done.stderr


def test_a_page_with_no_list_of_tools_is_refused(released: Path) -> None:
    _write(released, {"site/index.html": "<code>pip install app==0.1.0</code>\n"})
    done = _deploy(released)
    assert done.returncode == 1, done.stdout + done.stderr
    assert "lists no tool" in done.stdout


def test_the_tools_of_this_page_are_found_in_this_code(tmp_path: Path) -> None:
    """The workflow finds a tool by the way the code registers it."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    shutil.copytree(ROOT / "src", repo / "src", ignore=shutil.ignore_patterns("__pycache__"))
    _write(repo, {"server.json": "{}\n", "site/index.html": PAGE})
    _git(repo, "tag", "-a", f"v{PROJECT['version']}", "-m", "Release")
    done = _deploy(repo, latest=PROJECT["version"])
    assert done.returncode == 0, done.stdout + done.stderr


def test_a_version_that_pypi_does_not_give_as_the_latest_is_not_deployed(
        released: Path) -> None:
    done = _deploy(released, latest="0.0.9")
    assert done.returncode != 0, done.stdout + done.stderr
    assert "the latest on PyPI is 0.0.9" in done.stdout


def test_nothing_is_deployed_before_the_checks_have_passed() -> None:
    """The deployment comes after the last script, and no step is skipped, is run after a
    failure or has its failure ignored."""
    workflow = (ROOT / ".github/workflows/pages.yml").read_text(encoding="utf-8")
    steps = workflow.split("\n    steps:\n")[1]
    assert steps.rindex(" run:") < steps.index("uses: actions/deploy-pages@")
    assert not re.findall(r"^[ -]+(?:if|continue-on-error):.*", steps, re.MULTILINE)
