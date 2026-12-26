"""Check the generated project site without making network requests."""

import json
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

BASE = "https://yoichiozaki.github.io/perturb/"
ROOT = Path(__file__).resolve().parents[1]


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
    errors = set()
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
    check(Path(sys.argv[1]))
