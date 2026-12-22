"""What a reader of an HTML body sees: its text and its links, without anything hidden."""

from __future__ import annotations

import re
from dataclasses import dataclass

from bs4 import BeautifulSoup, NavigableString, PageElement, Tag

from assistant.domain.models import Link
from assistant.mail.urls import bare_urls

# html.parser is not linear, so anything longer is cut first. No honest mail comes near it;
# Gmail itself clips a message at about 100 KB of HTML.
_MAX_HTML = 1_000_000
# A longer <base href> is reported as a link of its own instead of being copied into each.
_MAX_BASE = 2000
# Never rendered as text.
_DROPPED_TAGS = ["head", "script", "style", "template", "title"]
# Rendered on their own lines.
_BLOCK_TAGS = [
    "address", "article", "aside", "blockquote", "dd", "div", "dl", "dt", "fieldset",
    "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header",
    "hr", "li", "main", "nav", "ol", "p", "pre", "section", "table", "td", "th", "tr", "ul",
]  # fmt: skip
# Inline styles: a zero opacity or font size hides, as do display:none and
# visibility:hidden. Values are compared lower-cased and stripped; an invalid value (a
# unit on an opacity, an unknown unit) is ignored by browsers and hides nothing.
_ZERO = r"(?:0+(?:\.0*)?|\.0+)"
_ZERO_OPACITY = re.compile(rf"{_ZERO}%?")
_ZERO_SIZE = re.compile(rf"{_ZERO}(?:%|px|pt|pc|em|rem|ex|ch|in|cm|mm|q|vw|vh|vmin|vmax)?")
_CSS_COMMENT = re.compile(r"/\*.*?(?:\*/|$)", re.DOTALL)
_CSS_NAME = re.compile(r"-?[a-z_][a-z0-9_-]*")
_IMPORTANT = re.compile(r"\s*!\s*important$")
_WHITESPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class HtmlBody:
    """What a reader of an HTML body sees, and where its links start from."""

    text: str
    links: list[Link]  # the targets a reader can click, as written
    unlinked_urls: list[str]  # URLs written as text outside anchors; mail clients link them
    base: str  # the <base href> that relative links start from, or ""


def read_html(markup: str) -> HtmlBody:
    """The visible text and the links of an HTML body."""
    markup = markup.replace("\x00", "")
    soup = _soup(_cut_html(markup))
    base = _base_href(soup)
    _drop_invisible(soup)
    text, links, urls = _render(soup)
    if len(base) > _MAX_BASE:
        links, base = [Link(url=base), *links], ""
    urls += bare_urls(markup[_MAX_HTML:])
    return HtmlBody(text=text, links=links, unlinked_urls=urls, base=base)


def _cut_html(html: str) -> str:
    """The HTML within the size limit. A comment or tag the cut would leave open goes too,
    because the parser would show its inside as text."""
    if len(html) <= _MAX_HTML:
        return html
    html = html[:_MAX_HTML]
    for opener, closer in (("<!--", "-->"), ("<", ">")):
        unclosed = html.find(opener, html.rfind(closer) + 1)
        if unclosed >= 0:
            html = html[:unclosed]
    return html


def _soup(html: str) -> BeautifulSoup:
    """Parsed HTML. A repeated attribute keeps its first value, as in browsers: otherwise a
    second href or style would decide what the model sees while the first decides what the
    reader sees."""
    return BeautifulSoup(html, "html.parser", on_duplicate_attribute="ignore")


def _base_href(soup: BeautifulSoup) -> str:
    """The address relative links start from: the first <base> that has an href."""
    base = soup.find("base", href=True)
    href = base.get("href") if isinstance(base, Tag) else None
    return href.strip() if isinstance(href, str) else ""


def _drop_invisible(soup: BeautifulSoup) -> None:
    """Remove what a reader never sees: scripts, styles, the head and hidden elements.
    Hidden text is a common way to smuggle instructions to a model."""
    for tag in [*soup.find_all(_DROPPED_TAGS), *soup.find_all(_is_hidden)]:
        if not tag.decomposed:
            tag.decompose()


def _is_hidden(tag: Tag) -> bool:
    style = tag.get("style")
    declared = _declarations(style) if isinstance(style, str) else {}
    display = declared.get("display")
    # The hidden attribute is only a default style: an inline display overrides it.
    if tag.has_attr("hidden") and display in (None, "none"):
        return True
    return (
        display == "none"
        or declared.get("visibility") == "hidden"
        or _ZERO_OPACITY.fullmatch(declared.get("opacity", "1")) is not None
        or _ZERO_SIZE.fullmatch(declared.get("font-size", "1")) is not None
    )


def _declarations(style: str) -> dict[str, str]:
    """The value each property of an inline style ends up with, as in the CSS cascade:
    the last declaration wins and an !important one beats every normal one."""
    normal: dict[str, str] = {}
    important: dict[str, str] = {}
    for declaration in _CSS_COMMENT.sub(" ", style).lower().split(";"):
        name, colon, value = (part.strip() for part in declaration.partition(":"))
        if not colon or not _CSS_NAME.fullmatch(name):  # "dis play" is no property
            continue
        value, flagged = _IMPORTANT.subn("", value)
        (important if flagged else normal)[name] = value
    return normal | important


def _render(soup: BeautifulSoup) -> tuple[str, list[Link], list[str]]:
    """Text, anchors and unlinked URLs of the HTML, in one pass over the tree.

    One line per block element or <br>; whitespace in the source, line breaks included,
    collapses to a space. An anchor's text runs until it ends or the next anchor starts,
    because browsers never nest anchors. Iterative and linear on purpose: hostile mail can
    nest elements far deeper than the recursion limit.
    """
    chunks: list[str] = []
    anchors: list[Link] = []
    urls: list[str] = []
    open_anchor: tuple[Tag, str, int] | None = None  # element, href, index of its first chunk
    stack: list[tuple[PageElement, bool]] = [(soup, False)]
    while stack:
        node, leaving = stack.pop()
        if isinstance(node, Tag):
            if node.name in _BLOCK_TAGS or node.name == "br":
                chunks.append("\n")
            if node.name == "a" and open_anchor and (not leaving or open_anchor[0] is node):
                _, href, start = open_anchor
                anchors.extend(_anchor_link(href, chunks[start:]))
                open_anchor = None
            if not leaving:
                target = node.get("href") if node.name == "a" else None
                if isinstance(target, str):
                    open_anchor = (node, target, len(chunks))
                anchors.extend(_other_target(node))
                stack.append((node, True))
                stack.extend((child, False) for child in reversed(node.contents))
        elif type(node) is NavigableString:  # not comments, doctypes or CDATA
            chunks.append(_WHITESPACE.sub(" ", node))
            if open_anchor is None:
                urls.extend(bare_urls(node))
    lines = (line.strip() for line in "".join(chunks).split("\n"))
    return "\n".join(line for line in lines if line), anchors, urls


# Clickable targets besides <a href>: the element, its attribute and the text it shows.
_OTHER_TARGETS = {
    "area": ("href", "alt"),
    "form": ("action", None),
    "button": ("formaction", None),
    "input": ("formaction", None),
}


def _other_target(tag: Tag) -> list[Link]:
    """The link of a clickable element other than <a>, or nothing."""
    attribute, label = _OTHER_TARGETS.get(tag.name, (None, None))
    target = tag.get(attribute) if attribute else None
    text = tag.get(label) if label else None
    if not isinstance(target, str):
        return []
    return _anchor_link(target, [text] if isinstance(text, str) else [])


def _anchor_link(href: str, chunks: list[str]) -> list[Link]:
    """The target as a link, or nothing for an empty or mailto: target."""
    url = href.strip()
    if not url or url.lower().startswith("mailto:"):
        return []
    return [Link(url=url, text=" ".join("".join(chunks).split()))]
