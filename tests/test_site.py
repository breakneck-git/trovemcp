"""The web page in site/, which GitHub Pages serves as it is.

It names the version of the package, holds every file it loads, takes nothing from
another host and links to parts of the repository that are there.
"""

from __future__ import annotations

import re
import tomllib
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

from markdown_it import MarkdownIt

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

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, {name: value or "" for name, value in attrs}))


def _tags() -> list[tuple[str, dict[str, str]]]:
    parser = _Tags()
    parser.feed(PAGE)
    return parser.tags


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


def test_the_page_names_its_own_address() -> None:
    """A card of a link finds the picture only by its whole address."""
    address = _address()
    assert address.startswith("https://") and address.endswith("/")
    assert _meta()["og:url"] == address
    assert _meta()["og:image"] == address + "og.png"


def test_every_file_of_the_page_is_in_site_and_none_is_of_another_host() -> None:
    refs = _file_refs()
    # The reading finds what is there, in the page and in the style.
    assert {"style.css", "script.js", "favicon.svg", "fonts/besley.woff2"} <= set(refs)
    foreign = [ref for ref in refs if urlsplit(ref).scheme or urlsplit(ref).netloc]
    assert not foreign, f"loaded from elsewhere: {foreign}"
    # The picture of a link's card is not loaded by the page, and is served by it.
    refs.append(_meta()["og:image"].removeprefix(_address()))
    missing = [ref for ref in refs if not (SITE / ref).is_file()]
    assert not missing, f"not in site/: {missing}"
    assert "://" not in (SITE / "script.js").read_text(encoding="utf-8")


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
