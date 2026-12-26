"""The web page in site/, which GitHub Pages serves as it is.

It names the version of the package, holds every file it loads, takes nothing from
another host, links to parts of itself and of the repository that are there, and shows the
tools the server lists.
"""

from __future__ import annotations

import re
import tomllib
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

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
