"""Check the generated project site without making network requests."""

import json
import re
import sys
import tomllib
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

BASE = "https://yoichiozaki.github.io/perturb/"
ROOT = Path(__file__).resolve().parents[1]
LIMIT = 1500
FENCE = re.compile(r"^\s*(```|~~~)")
BLOCK = re.compile(r"^\s*(#{1,6} |\||[-*+] |\d+\. |>)")
LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")


def paragraphs(text: str):
    """Yield the first line and the text of each paragraph outside code
    fences. A blank line ends one; a heading, a table row, a list item and a
    quote start one; a link counts as its text."""
    first, current, fenced = 0, [], False
    for number, line in enumerate(text.split("\n"), 1):
        fence = FENCE.match(line)
        if fence:
            fenced = not fenced
        if fence or fenced or not line.strip() or BLOCK.match(line):
            if current:
                yield first, LINK.sub(r"\1", " ".join(current))
            current = []
            if fence or fenced or not line.strip():
                continue
        if not current:
            first = number
        current.append(line.strip())
    if current:
        yield first, LINK.sub(r"\1", " ".join(current))


def sources() -> list[Path]:
    """The Markdown files the site publishes: docs/ and the mounted files."""
    config = tomllib.loads((ROOT / "hugo.toml").read_text(encoding="utf-8"))
    mounted = [
        ROOT / m["source"]
        for m in config["module"]["mounts"]
        if m["source"].endswith(".md")
    ]
    return sorted([*(ROOT / "docs").rglob("*.md"), *mounted])


def long_paragraphs() -> list[str]:
    """A paragraph longer than LIMIT characters is a wall of text (#66)."""
    return [
        f"Paragraph of {len(text)} characters (limit {LIMIT}): "
        f"{file.relative_to(ROOT).as_posix()}:{line}"
        for file in sources()
        for line, text in paragraphs(file.read_text(encoding="utf-8"))
        if len(text) > LIMIT
    ]


class Page(HTMLParser):
    def __init__(self, file: Path):
        super().__init__()
        self.ids: set[str] = set()
        self.links: set[str] = set()
        self.feed(file.read_text(encoding="utf-8"))
        self.close()

    def handle_starttag(self, tag, attrs):
        for key, value in attrs:
            if key == "id":
                self.ids.add(value)
            if key in {"href", "src", "data-index"}:
                self.links.add(value or "")


def check(output: Path) -> None:
    pages = {
        BASE + file.relative_to(output).as_posix().removesuffix("index.html"): Page(
            file
        )
        for file in output.rglob("index.html")
    }
    errors = set(long_paragraphs())
    index = json.loads((output / "index.json").read_text(encoding="utf-8"))
    searchable = {urljoin(BASE, row["url"]) for row in index}
    docs = set(pages) - {BASE}
    if searchable != docs or not docs:
        errors.add(f"Search index mismatch: {searchable ^ docs}")
    if home := pages.get(BASE + "docs/"):
        for missing in docs - {urljoin(BASE, link) for link in home.links}:
            errors.add(f"Missing from navigation: {missing}")
    for file in (ROOT / "docs").rglob("*.md"):
        if BASE + file.relative_to(ROOT).with_suffix("").as_posix() + "/" not in docs:
            errors.add(f"Not published: {file}")
    for url, page in pages.items():
        for link in page.links:
            target = urlsplit(urljoin(url, link))
            location = target._replace(fragment="", query="").geturl()
            if target.netloc == "github.com" and target.path.startswith(
                ("/yoichiozaki/perturb/blob/main/", "/yoichiozaki/perturb/tree/main/")
            ):
                source = ROOT / unquote(target.path.split("/", 5)[5])
                if not source.exists() or source.is_dir() != (
                    "/tree/main/" in target.path
                ):
                    errors.add(f"Missing source: {link}")
            if target.netloc != urlsplit(BASE).netloc:
                continue
            if location in pages and link:
                if (
                    target.fragment
                    and unquote(target.fragment) not in pages[location].ids
                ):
                    errors.add(f"Missing anchor: {url} -> {link}")
            elif (
                not location.startswith(BASE)
                or not (output / location[len(BASE) :]).is_file()
            ):
                errors.add(f"Missing link: {url} -> {link!r}")
    for entry in (BASE, BASE + "docs/"):
        if entry not in pages:
            errors.add(f"Missing entry point: {entry}")
    if errors:
        raise SystemExit("\n".join(sorted(errors)))
    print(
        f"Verified {len(pages)} pages, internal links, source paths and search index."
    )


if __name__ == "__main__":
    if sys.argv[1:] == ["--paragraphs"]:
        # The part of the check that needs no built site, for the quick gate.
        if errors := long_paragraphs():
            raise SystemExit("\n".join(errors))
        print("No paragraph is longer than", LIMIT, "characters.")
    else:
        check(Path(sys.argv[1]))
