"""Convert HTML to Markdown while preserving formulas and source attribution."""

from __future__ import annotations

import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from bs4.element import Comment, NavigableString, PreformattedString, Tag
from markdownify import MarkdownConverter

from site2md._formulas import FORMULA
from site2md._mathml import math_to_tex
from site2md.downloader import RemotePage

if TYPE_CHECKING:
    # Match Tag.find_parent without importing newer type aliases on Beautiful Soup 4.12.
    from bs4._typing import _StrainableAttribute
    from bs4.element import _OptionalFindMethodName

_EXCLUDED_TAG_NAMES = frozenset({"nav", "script", "style", "noscript"})
_EXCLUDED_CLASS_NAMES = frozenset(
    {
        "bd-sidebar",
        "bd-header",
        "bd-footer",
        "skip-link",
        "pst-scroll-pixel-helper",
        "pst-async-banner-revealer",
        "headerlink",
    }
)
# Reparsing raw text can change its contents on some html.parser versions.
_RAW_TEXT_TAG_NAMES = frozenset({"iframe", "noembed", "noframes", "plaintext", "xmp"})
# The wrappers of a rendered formula, whose MathML says what their hidden visual copy shows again.
_FORMULA_CLASS_NAMES = frozenset({"katex", "MathJax"})
# MathJax 2 stores TeX in the script body and marks display formulas in its type.
_TEX_SCRIPT_TYPE = re.compile(r"\s*math/tex\s*(?:;\s*mode\s*=\s*(display))?\s*", re.IGNORECASE)


class _Tag(Tag):
    """Optimize the repeated parent searches that markdownify makes by tag name."""

    def find_parent(
        self,
        name: _OptionalFindMethodName = None,
        attrs: dict[str, _StrainableAttribute] | None = None,
        **kwargs: _StrainableAttribute,
    ) -> Tag | None:
        """Search ancestors directly for simple tag names.

        Args:
            name: Tag name or another Beautiful Soup filter.
            attrs: Additional attribute filters.
            **kwargs: Extra filters supported by Beautiful Soup.

        Returns:
            Tag | None: The nearest matching ancestor, or None when no ancestor matches.
        """
        if type(name) is str and not attrs and not kwargs:
            parent = self.parent
            while parent is not None and parent.name != name:
                parent = parent.parent
            return parent
        return super().find_parent(name, attrs or {}, **kwargs)


class _Converter(MarkdownConverter):
    """Preserve TeX formulas and loose-list spacing in Markdown."""

    def __init__(self) -> None:
        """Use ATX headings and a per-document cache for loose lists."""
        super().__init__(heading_style="atx")
        # Cache the last item by list ID to avoid scanning the list for every item.
        self._last_items_of_loose_lists: dict[int, Tag | None] = {}

    def convert_li(self, el: Tag, text: str | None, parent_tags: set[str]) -> str:
        """Render a list item with the spacing of its enclosing list.

        Args:
            el: List item to render.
            text: Converted contents of the item.
            parent_tags: Names of enclosing HTML elements.

        Returns:
            str: Markdown with a blank line between consecutive items in a loose list.
        """
        item: str = super().convert_li(el, text, parent_tags)  # type: ignore[misc]
        parent = el.parent
        if parent is None:
            return item
        last_item = self._last_item_of_loose_list(parent)
        # Identity, not equality: comparing two tags compares their whole content.
        return item + "\n" if last_item is not None and last_item is not el else item

    def _last_item_of_loose_list(self, list_tag: Tag) -> Tag | None:
        """Find and cache the last item of a loose list.

        Args:
            list_tag: Enclosing list element.

        Returns:
            Tag | None: The last item, or None if no item directly contains a paragraph.
        """
        key = id(list_tag)
        if key not in self._last_items_of_loose_lists:
            items = [c for c in list_tag.children if isinstance(c, Tag) and c.name == "li"]
            is_loose = any(
                isinstance(c, Tag) and c.name == "p" for item in items for c in item.children
            )
            self._last_items_of_loose_lists[key] = items[-1] if is_loose else None
        return self._last_items_of_loose_lists[key]

    def escape(self, text: str, parent_tags: set[str]) -> str:
        """Escape prose while preserving TeX syntax inside formulas.

        Args:
            text: Text that may contain TeX expressions.
            parent_tags: Enclosing tags that control Markdown escaping.

        Returns:
            str: Escaped Markdown with each formula intact.
        """
        # The stub of markdownify 1.2 leaves out `escape`, which every supported version has.
        escape_prose: Callable[[str, set[str]], str] = super().escape  # type: ignore[misc]
        # Every formula holds a dollar sign or a backslash, and most text holds neither.
        if "$" not in text and "\\" not in text:
            return escape_prose(text, parent_tags)
        escaped: list[str] = []
        end = 0
        for formula in FORMULA.finditer(text):
            escaped.append(escape_prose(text[end : formula.start()], parent_tags))
            escaped.append(formula.group())
            end = formula.end()
        escaped.append(escape_prose(text[end:], parent_tags))
        return "".join(escaped)

    def convert_math(self, el: Tag, text: str, parent_tags: set[str]) -> str:
        """Render MathML using the element's display mode.

        Args:
            el: MathML element to render.
            text: Converted child text supplied by markdownify.
            parent_tags: Names of enclosing HTML elements.

        Returns:
            str: An inline or display formula, or the original MathML if unsupported.
        """
        is_display = el.get("display") == "block" or el.find_parent(class_="katex-display")
        return _write_math(el, is_display=bool(is_display))

    def convert_mjx_container(self, el: Tag, text: str, parent_tags: set[str]) -> str:
        """Render the assistive MathML in a MathJax 3 container.

        Args:
            el: Container for the rendered formula.
            text: Fallback text when no MathML is present.
            parent_tags: Names of enclosing HTML elements.

        Returns:
            str: The rendered formula or the fallback text.
        """
        math = el.find("math")
        if not isinstance(math, Tag):
            return text
        return _write_math(math, is_display=el.get("display") == "true")

    def convert_script(self, el: Tag, text: str, parent_tags: set[str]) -> str:
        """Render MathJax 2 source scripts as formulas.

        Args:
            el: Script element to inspect.
            text: Converted child text supplied by markdownify.
            parent_tags: Names of enclosing HTML elements.

        Returns:
            str: Delimited TeX, or an empty string for other scripts.
        """
        script_type = _tex_script_type(el)
        # Reparsing can introduce scripts after the initial cleanup.
        if script_type is None:
            return ""
        return _write_tex(el.get_text().strip(), is_display=bool(script_type.group(1)))


def _parse(markup: str | bytes, *, encoding: str | None = None) -> BeautifulSoup:
    """Parse HTML with the standard-library parser.

    Args:
        markup: HTML text or the response body.
        encoding: Optional character encoding of a byte string.

    Returns:
        BeautifulSoup: An HTML tree whose tags support direct ancestor lookup.
    """
    return BeautifulSoup(markup, "html.parser", from_encoding=encoding, element_classes={Tag: _Tag})


def _resolve_reference(reference: str, base_url: str) -> str:
    """Resolve a link or image reference against the document base.

    Args:
        reference: Value of the href or src attribute.
        base_url: Absolute URL used for relative references.

    Returns:
        str: A resolved web URL, or the original empty, fragment or non-web reference.
    """
    if not reference or reference.startswith("#"):
        return reference

    parsed = urlsplit(reference)
    if parsed.scheme and parsed.scheme.lower() not in {"http", "https"}:
        return reference
    return urljoin(base_url, reference)


def _tex_script_type(script: Tag) -> re.Match[str] | None:
    """Recognize a MathJax 2 TeX script.

    Args:
        script: Script whose type attribute describes the formula.

    Returns:
        re.Match[str] | None: A match capturing display mode when set, or None for another script.
    """
    script_type = script.get("type")
    return _TEX_SCRIPT_TYPE.fullmatch(script_type) if isinstance(script_type, str) else None


def _mathjax_output_before(script: Tag) -> list[Tag]:
    """Find duplicate visual output before a MathJax source script.

    Args:
        script: Script containing the original TeX.

    Returns:
        list[Tag]: Adjacent MathJax siblings ordered from nearest to farthest.
    """
    written: list[Tag] = []
    sibling = script.find_previous_sibling(True)
    while isinstance(sibling, Tag) and any(
        name.startswith("MathJax") for name in sibling.attrs.get("class", ())
    ):
        written.append(sibling)
        sibling = sibling.find_previous_sibling(True)
    return written


def _write_tex(tex: str, *, is_display: bool) -> str:
    """Delimit a TeX formula for Markdown.

    Args:
        tex: TeX source without delimiters.
        is_display: Place the formula in its own paragraph.

    Returns:
        str: Delimited TeX or an empty string for an empty formula.
    """
    if not tex:
        return ""
    return f"\n\n$${tex}$$\n\n" if is_display else f"${tex}$"


def _write_math(math: Tag, *, is_display: bool) -> str:
    """Render a MathML element as a Markdown formula when possible.

    Args:
        math: MathML element to convert.
        is_display: Use display delimiters for the converted formula.

    Returns:
        str: Delimited TeX or the original markup if conversion is unavailable.
    """
    tex = math_to_tex(math)
    return str(math) if tex is None else _write_tex(tex, is_display=is_display)


def _clean_soup(soup: BeautifulSoup, *, source_url: str | None = None) -> None:
    """Remove excluded elements and resolve remote references in place.

    Args:
        soup: Parsed tree to modify.
        source_url: Final page URL for resolving relative links, or None for local content.
    """
    # One pass over the tags: every find_all call would walk the whole tree again.
    base_url = source_url
    base_found = False
    references: list[tuple[Tag, str, str]] = []
    excluded: list[Tag] = []
    for tag in soup.find_all(True):
        attributes = tag.attrs
        if source_url is not None:
            for attribute in ("href", "src"):
                value = attributes.get(attribute)
                if isinstance(value, str):
                    references.append((tag, attribute, value))
                    if attribute == "href" and tag.name == "base" and not base_found:
                        base_found = True
                        base_url = urljoin(source_url, value)
        classes = attributes.get("class", ())
        if tag.name in _EXCLUDED_TAG_NAMES or not _EXCLUDED_CLASS_NAMES.isdisjoint(classes):
            if tag.name == "script" and _tex_script_type(tag):
                # The source is the formula and convert_script writes it, so what MathJax drew goes.
                excluded.extend(_mathjax_output_before(tag))
            else:
                excluded.append(tag)
        elif classes and not _FORMULA_CLASS_NAMES.isdisjoint(classes) and tag.find("math"):
            # The copy that the library hides from assistive technology shows what its MathML says.
            excluded.extend(
                child
                for child in tag.children
                if isinstance(child, Tag) and child.get("aria-hidden") == "true"
            )
    if base_url is not None:
        for tag, attribute, value in references:
            tag[attribute] = _resolve_reference(value, base_url)
    for tag in excluded:
        tag.decompose()


def _settle(content: Tag) -> bool:
    """Join neighboring text nodes and check whether the tree needs reparsing.

    Reparsing ambiguous content preserves the Markdown produced by version 0.5.0.

    Args:
        content: Subtree selected for conversion.

    Returns:
        bool: True when serialization and reparsing would preserve the tree.
    """
    split: list[NavigableString] = []
    for node in content.descendants:
        if isinstance(node, Tag):
            # Before 4.15, Beautiful Soup can leave void elements open with children.
            if node.contents and (node.name in _RAW_TEXT_TAG_NAMES or node.can_be_empty_element):
                return False
        elif isinstance(node, PreformattedString):
            # Reparsing adds a newline after doctypes and turns declarations into comments.
            if not isinstance(node, Comment):
                return False
        elif (
            isinstance(node, NavigableString)
            and isinstance(node.previous_sibling, NavigableString)
            and not isinstance(node.previous_sibling, PreformattedString)
        ):
            # Removed elements or unmatched end tags can leave adjacent text nodes.
            split.append(node)
    for text in split:
        before = text.previous_sibling
        # Always text: it is the neighbour found above, or what the previous round joined.
        if isinstance(before, NavigableString):
            text.extract()
            before.replace_with(NavigableString(before + text))
    return True


def _render_markdown(soup: BeautifulSoup, content: Tag, source: str) -> str:
    """Convert the cleaned content of a tree and prepend its source attribution.

    Args:
        soup: Parsed page containing the chosen subtree.
        content: Subtree to include in the output.
        source: Filename or URL to identify the page.

    Returns:
        str: Markdown prefixed with a source comment.
    """
    if _settle(content):
        if content is not soup:
            content.extract()
            soup.clear()
            soup.append(content)
    else:
        soup = _parse(str(content))
    return f"\n\n<!-- Source: {source} -->\n\n" + md(soup)


def _convert_soup_to_markdown(soup: BeautifulSoup, source: str) -> str:
    """Clean parsed HTML and add its source attribution to Markdown output.

    Args:
        soup: Local HTML tree to clean in place.
        source: Input filename used for attribution.

    Returns:
        str: Markdown for the main content or the full page when no main region exists.
    """
    _clean_soup(soup)
    main_content = (
        soup.find("main")
        or soup.find("article")
        or soup.find(class_="bd-content")
        or soup.body
        or soup
    )
    return _render_markdown(soup, main_content, source)


def md(soup: BeautifulSoup) -> str:
    """Render a parsed tree as Markdown.

    Args:
        soup: Clean tree ready for conversion.

    Returns:
        str: Markdown with ATX headings and preserved formulas.
    """
    # Keep the original function name so tests can substitute a failing converter.
    return _Converter().convert_soup(soup)


def convert_html_to_markdown(html_path: Path) -> str:
    """Read and convert a local UTF-8 HTML file.

    Args:
        html_path: Source file to read.

    Returns:
        str: Attributed Markdown, or an error comment if conversion failed.
    """
    try:
        soup = _parse(html_path.read_text(encoding="utf-8"))
        return _convert_soup_to_markdown(soup, html_path.name)
    except Exception as error:
        print(f"Error converting {html_path}: {error}", file=sys.stderr)
        return f"\n\n<!-- Error converting {html_path.name} -->\n\n"


def convert_remote_page_to_markdown(page: RemotePage) -> str:
    """Convert a remote page while retaining usable remote references.

    Args:
        page: Fetched page with its final URL and optional character encoding.

    Returns:
        str: Attributed Markdown with resolved links and image references.
    """
    soup = _parse(page.content, encoding=page.encoding)
    _clean_soup(soup, source_url=page.source_url)
    return _render_markdown(soup, soup.body or soup, page.source_url)
