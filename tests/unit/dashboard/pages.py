"""Reading the rendered pages as trees: tables, tiles and links."""

from __future__ import annotations

from bs4 import BeautifulSoup, Tag


def find(soup: BeautifulSoup | Tag, selector: str) -> Tag:
    found = soup.select_one(selector)
    assert found is not None, f"nothing matches {selector!r}"
    return found


def text(element: Tag) -> str:
    """Visible text with runs of whitespace collapsed."""
    return " ".join(element.get_text(" ").split())


def body_rows(table: Tag) -> list[list[str]]:
    """The text of every cell of every body row."""
    body = find(table, "tbody")
    return [[text(cell) for cell in row.find_all(["th", "td"])] for row in body.find_all("tr")]


def row_counts(soup: BeautifulSoup, table_id: str) -> dict[str, int]:
    """A two-column table of name and count, as a dict."""
    return {name: int(count) for name, count in body_rows(find(soup, f"#{table_id}"))}


def tile(soup: BeautifulSoup, name: str) -> int:
    return int(text(find(soup, f"#tile-{name} .tile-value")))


def email_rows(soup: BeautifulSoup) -> list[Tag]:
    table = soup.select_one("table.emails")
    if table is None:
        return []
    return list(find(table, "tbody").find_all("tr"))


def detail_links(soup: BeautifulSoup) -> list[str]:
    return [str(link["href"]) for link in soup.select("table.emails a.details")]


def link(soup: BeautifulSoup | Tag, rel: str) -> str | None:
    found = soup.select_one(f'a[rel="{rel}"]')
    return None if found is None else str(found["href"])


def field(soup: BeautifulSoup, name: str) -> Tag:
    """The value of one field on the detail page, by its label."""
    for term in soup.select("dl.fields dt"):
        if text(term) == name:
            value = term.find_next_sibling("dd")
            assert isinstance(value, Tag)
            return value
    raise AssertionError(f"no field {name!r}")
