"""Discover installed Extractors and validate records extracted from Markdown."""

from __future__ import annotations

import bisect
import hashlib
import html
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from html.entities import html5
from importlib.metadata import Distribution, EntryPoint, PackagePath, distributions
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, cast
from urllib.parse import unquote, urlsplit

import marko
from jsonschema import (  # type: ignore[import-untyped]
    Draft202012Validator,
    SchemaError,
    ValidationError,
)
from marko.element import Element
from marko.inline import InlineElement
from packaging.version import InvalidVersion, Version

from site2md._formulas import FORMULA
from site2md._types import PositionedMarkoNode
from site2md.extractors.v1 import (
    ConvertedDocument,
    Diagnostic,
    Extraction,
    JsonValue,
    Node,
    RecordCandidate,
    SourceSection,
    SourceSpan,
)

ENTRY_POINT_GROUP = "site2md.extractors.v1"
MANIFEST_NAME = "provider-manifest-v1.json"
SOURCE_MARKER = re.compile(r"^[ \t]{0,3}<!-- Source: (?P<source>.+?) -->[ \t]*(?:\r\n|\r|\n)?$")
ENTITY_REFERENCE = re.compile(r"&(?:#[xX][0-9A-Fa-f]{1,6}|#[0-9]{1,7}|[A-Za-z][A-Za-z0-9]{1,31});")
LINE_ENDING = re.compile(r"\r\n?|\n")
# Marko replaces each match with one line feed or replacement character.
NORMALIZED_CHARACTERS = re.compile(r"\r\n?|\f|\x00")
EXTRACTOR_ID = re.compile(r"^[a-z0-9]+(?:[.-][a-z0-9]+)+$")
SEMANTIC_VERSION = re.compile(
    r"^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:-(?:(?:0|[1-9][0-9]*)|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:(?:0|[1-9][0-9]*)|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
DRAFT_2020_12 = "https://json-schema.org/draft/2020-12/schema"
SCHEMA_VALUE_KEYWORDS = (
    "additionalProperties",
    "contains",
    "contentSchema",
    "else",
    "if",
    "items",
    "not",
    "propertyNames",
    "then",
    "unevaluatedItems",
    "unevaluatedProperties",
)
SCHEMA_ARRAY_KEYWORDS = ("allOf", "anyOf", "oneOf", "prefixItems")
SCHEMA_MAPPING_KEYWORDS = (
    "$defs",
    "dependentSchemas",
    "patternProperties",
    "properties",
)

NODE_KINDS = {
    "Heading": "heading",
    "SetextHeading": "heading",
    "Paragraph": "paragraph",
    "Quote": "quote",
    "List": "list",
    "ListItem": "list_item",
    "ThematicBreak": "thematic_break",
    "HTMLBlock": "html",
    "StrongEmphasis": "strong",
    "Emphasis": "emphasis",
    "RawText": "text",
    "Literal": "text",
    "LineBreak": "line_break",
    "InlineHTML": "html",
    "Link": "link",
    "AutoLink": "link",
    "Url": "link",
    "Image": "image",
    "CodeSpan": "code",
    "CodeBlock": "code_block",
    "FencedCode": "code_block",
    "Strikethrough": "strikethrough",
    "Table": "table",
    "TableRow": "table_row",
    "TableCell": "table_cell",
    "BlankLine": "blank_line",
    "Formula": "text",
}


class Formula(InlineElement):
    """Preserve each TeX formula as a single verbatim Marko text node."""

    # The priority of a code span, so that a code span that starts first keeps its text.
    priority = 7
    pattern = FORMULA
    parse_group = 0


class _FormulaFirstParser(marko.Parser):
    """Match TeX formulas before Markdown backslash escapes."""

    def add_element(self, element: type[Element]) -> None:
        """Register a Markdown element and give TeX priority over backslash escapes.

        Args:
            element: Marko element class to register.
        """
        super().add_element(element)
        if element is Formula:
            others = {
                name: other for name, other in self.inline_elements.items() if other is not Formula
            }
            self.inline_elements = {"Formula": Formula, **others}


class ExtractionError(Exception):
    """Report a structured failure while resolving or running an Extractor."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        diagnostics: tuple[Diagnostic, ...] = (),
        providers: tuple[str, ...] = (),
    ) -> None:
        """Record a failed Extractor operation with its diagnostics.

        Args:
            code: Stable error identifier.
            message: Human-readable cause.
            diagnostics: Ordered provider or validation errors, defaulting to the supplied cause.
            providers: Names and versions of providers claiming the same ID.
        """
        super().__init__(message)
        self.code = code
        self.diagnostics = diagnostics or (
            Diagnostic(severity="error", code=code, message=message),
        )
        self.providers = providers


@dataclass(frozen=True)
class ExtractorInfo:
    """Describe one installed Extractor without importing provider code."""

    id: str
    status: Literal["available", "conflict", "unavailable"]
    provider_distribution: str
    provider_version: str
    implementation_version: str | None
    record_schema_id: str | None
    record_schema_version: str | None
    record_schema: Mapping[str, JsonValue]
    detail: str


@dataclass(frozen=True)
class _DiscoveredExtractor:
    """Keep discovery metadata and an unloaded provider entry point together."""

    info: ExtractorInfo
    provider: Distribution
    entry_point: EntryPoint | None
    declaration: Mapping[str, JsonValue] | None
    failure_code: str | None = None


@dataclass(frozen=True)
class ExtractionResult:
    """Store validated records and provide deterministic JSON serialization."""

    # Field shapes vary by key and provider. The result schema defines the public envelope.
    payload: Mapping[str, Any]

    def __post_init__(self) -> None:
        """Freeze the complete validated result envelope."""
        object.__setattr__(self, "payload", _freeze_json_value(self.payload))

    def to_json(self) -> str:
        """Serialize the result deterministically as JSON.

        Returns:
            str: The complete indented JSON document with a trailing newline.
        """
        return _dump_json(self.payload)

    def values_to_json(self) -> str:
        """Serialize only the record values.

        Returns:
            str: A JSON array in record order, with the same formatting as the full result.
        """
        return _dump_json([record["value"] for record in self.payload["records"]])


def _selected_extractor(extractor_id: str, *, entry_points_only: bool) -> _DiscoveredExtractor:
    """Resolve one exact, statically valid, unambiguous Extractor.

    Args:
        extractor_id: Exact provider-qualified Extractor ID.
        entry_points_only: Skip distributions without an Extractor entry point, including any with
            only a manifest.

    Returns:
        _DiscoveredExtractor: The sole available provider declaration and its unloaded entry
            point.

    Raises:
        ExtractionError: If the ID is unknown, conflicting or unavailable.
    """
    if EXTRACTOR_ID.fullmatch(extractor_id) is None:
        raise ExtractionError(
            "site2md.extractor_unknown",
            f"Unknown Extractor ID: {extractor_id}",
        )
    claimants = [
        extractor
        for extractor in _discover_extractors(entry_points_only=entry_points_only)
        if extractor.info.id == extractor_id
    ]
    if not claimants:
        raise ExtractionError(
            "site2md.extractor_unknown",
            f"Unknown Extractor ID: {extractor_id}",
        )
    selected = claimants[0]
    if selected.info.status == "conflict":
        providers = tuple(
            f"{extractor.info.provider_distribution} {extractor.info.provider_version}"
            for extractor in claimants
        )
        provider_list = ", ".join(providers)
        raise ExtractionError(
            "site2md.extractor_conflict",
            f"Extractor ID {extractor_id} is claimed by: {provider_list}",
            providers=providers,
        )
    if selected.info.status == "unavailable":
        raise ExtractionError(
            selected.failure_code or "site2md.extractor_unavailable",
            f"Extractor {extractor_id} is unavailable: {selected.info.detail}",
        )
    return selected


def _discover_extractors(*, entry_points_only: bool = False) -> tuple[_DiscoveredExtractor, ...]:
    """Inspect installed distribution metadata without importing provider code.

    Args:
        entry_points_only: Skip distributions without an Extractor entry point, including any with
            only a manifest.

    Returns:
        tuple[_DiscoveredExtractor, ...]: Declarations in stable order with duplicate IDs marked
            as conflicts.
    """
    discovered: list[_DiscoveredExtractor] = []
    for provider in distributions():
        metadata_errors: list[str] = []
        try:
            entry_points = tuple(
                entry_point
                for entry_point in provider.entry_points
                if entry_point.group == ENTRY_POINT_GROUP
            )
        except Exception as cause:
            entry_points = ()
            metadata_errors.append(f"entry-point metadata could not be read: {cause}")
        if entry_points_only and not entry_points:
            continue
        try:
            manifest_files = tuple(
                file for file in provider.files or () if Path(str(file)).name == MANIFEST_NAME
            )
        except Exception as cause:
            manifest_files = ()
            metadata_errors.append(f"installed file metadata could not be read: {cause}")
        if not entry_points and not manifest_files:
            continue
        discovered.extend(
            _inspect_provider(
                provider,
                entry_points,
                manifest_files,
                metadata_errors,
            )
        )

    by_id: dict[str, list[int]] = {}
    for index, extractor in enumerate(discovered):
        by_id.setdefault(extractor.info.id, []).append(index)
    for indexes in by_id.values():
        if len(indexes) < 2:
            continue
        providers = sorted(
            (
                f"{discovered[index].info.provider_distribution} "
                f"{discovered[index].info.provider_version}"
                for index in indexes
            ),
            key=str.casefold,
        )
        detail = f"claimed by multiple providers: {', '.join(providers)}"
        for index in indexes:
            extractor = discovered[index]
            discovered[index] = replace(
                extractor,
                info=replace(extractor.info, status="conflict", detail=detail),
                failure_code="site2md.extractor_conflict",
            )
    return tuple(sorted(discovered, key=_discovery_sort_key))


def _inspect_provider(
    provider: Distribution,
    entry_points: Sequence[EntryPoint],
    manifest_files: Sequence[PackagePath],
    metadata_errors: Sequence[str],
) -> list[_DiscoveredExtractor]:
    """Validate one provider's static manifest against its entry points.

    Args:
        provider: Installed distribution under inspection.
        entry_points: Extractor entry points advertised by this distribution.
        manifest_files: Files matching the provider manifest name.
        metadata_errors: Problems encountered while reading distribution metadata.

    Returns:
        list[_DiscoveredExtractor]: Discovery records including reasons unavailable Extractors
            cannot run.
    """
    errors = list(metadata_errors)
    try:
        provider_name = provider.metadata["Name"]
    except KeyError:
        provider_name = None
    except Exception as cause:
        provider_name = None
        errors.append(f"provider distribution metadata could not be read: {cause}")
    if not provider_name:
        provider_name = "<unknown provider>"
        errors.append("provider distribution name is missing")
    try:
        provider_version = provider.version
    except Exception as cause:
        provider_version = None
        errors.append(f"provider distribution version could not be read: {cause}")
    if not provider_version:
        provider_version = "<unknown version>"
        errors.append("provider distribution version is missing")
    declarations: list[Mapping[str, JsonValue]] = []

    if len(manifest_files) != 1:
        errors.append(f"provider must contain exactly one {MANIFEST_NAME}")
    else:
        try:
            manifest = json.loads(manifest_files[0].read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as cause:
            errors.append(f"provider manifest could not be read: {cause}")
        else:
            if not isinstance(manifest, Mapping):
                errors.append("provider manifest must be a JSON object")
            else:
                if (
                    type(manifest.get("manifest_version")) is not int
                    or manifest.get("manifest_version") != 1
                ):
                    errors.append("provider manifest does not use manifest version 1")
                raw_declarations = manifest.get("extractors")
                if not isinstance(raw_declarations, list) or not raw_declarations:
                    errors.append("provider manifest must declare at least one Extractor")
                else:
                    for declaration in raw_declarations:
                        if isinstance(declaration, Mapping):
                            declarations.append(declaration)
                        else:
                            errors.append("every Extractor declaration must be an object")

    entry_point_ids = [entry_point.name for entry_point in entry_points]
    declaration_ids: list[str] = []
    for declaration in declarations:
        declaration_id = declaration.get("id")
        if isinstance(declaration_id, str):
            declaration_ids.append(declaration_id)
    if len(entry_point_ids) != len(set(entry_point_ids)):
        errors.append("provider has duplicate Extractor entry-point names")
    if len(declaration_ids) != len(set(declaration_ids)):
        errors.append("provider has duplicate Extractor declarations")
    if set(entry_point_ids) != set(declaration_ids):
        errors.append("manifest Extractor IDs do not agree with entry-point names")

    ids = sorted(set(entry_point_ids) | set(declaration_ids))
    if not ids:
        ids = ["<unknown>"]
    results: list[_DiscoveredExtractor] = []
    for extractor_id in ids:
        extractor_errors = list(errors)
        if EXTRACTOR_ID.fullmatch(extractor_id) is None:
            extractor_errors.append("Extractor ID must be lowercase and provider-qualified")
        matching_declarations = [
            declaration for declaration in declarations if declaration.get("id") == extractor_id
        ]
        matching_entry_points = [
            entry_point for entry_point in entry_points if entry_point.name == extractor_id
        ]
        declaration = matching_declarations[0] if len(matching_declarations) == 1 else None
        entry_point = matching_entry_points[0] if len(matching_entry_points) == 1 else None
        failure_code = "site2md.extractor_unavailable"
        if declaration is not None:
            declaration_errors, unsupported = _declaration_errors(declaration)
            extractor_errors.extend(declaration_errors)
            if unsupported and len(declaration_errors) == 1 and not errors:
                failure_code = "site2md.extractor_unsupported"
        if entry_point is None:
            extractor_errors.append("Extractor must have exactly one matching entry point")

        implementation_version, schema_id, schema_version, schema = _declaration_information(
            declaration
        )
        status: Literal["available", "unavailable"] = (
            "unavailable" if extractor_errors else "available"
        )
        info = ExtractorInfo(
            id=extractor_id,
            status=status,
            provider_distribution=provider_name,
            provider_version=provider_version,
            implementation_version=implementation_version,
            record_schema_id=schema_id,
            record_schema_version=schema_version,
            record_schema=schema,
            detail="; ".join(dict.fromkeys(extractor_errors)),
        )
        results.append(
            _DiscoveredExtractor(
                info=info,
                provider=provider,
                entry_point=entry_point,
                declaration=declaration,
                failure_code=failure_code if extractor_errors else None,
            )
        )
    return results


def _declaration_errors(
    declaration: Mapping[str, JsonValue],
) -> tuple[list[str], bool]:
    """Check the interface, implementation version and record schema.

    Args:
        declaration: Extractor metadata from the provider manifest.

    Returns:
        tuple[list[str], bool]: Validation messages and whether the interface version is
            unsupported.
    """
    errors: list[str] = []
    interface_version = declaration.get("interface_version")
    unsupported = type(interface_version) is int and interface_version != 1
    if type(interface_version) is not int:
        errors.append("Extractor interface version must be an integer")
    elif interface_version != 1:
        errors.append(f"unsupported Extractor interface version {interface_version}")
    implementation_version = declaration.get("implementation_version")
    if not isinstance(implementation_version, str) or not implementation_version:
        errors.append("Extractor implementation version must be a nonempty string")
    else:
        try:
            Version(implementation_version)
        except InvalidVersion:
            errors.append("Extractor implementation version must follow PEP 440")
    record_schema = declaration.get("record_schema")
    if not isinstance(record_schema, Mapping):
        errors.append("record schema declaration must be an object")
    else:
        errors.extend(_record_schema_errors(record_schema))
    return errors, unsupported


def _record_schema_errors(record_schema: Mapping[str, JsonValue]) -> list[str]:
    """Check the record schema and its declared identity.

    Args:
        record_schema: Schema declaration including its ID, version and JSON Schema document.

    Returns:
        list[str]: Issues with the identity, version, references or schema definition.
    """
    errors: list[str] = []
    schema_id = record_schema.get("id")
    if not isinstance(schema_id, str) or not _absolute_uri(schema_id):
        errors.append("record schema ID must be a stable absolute URI")
    schema_version = record_schema.get("version")
    if not isinstance(schema_version, str) or SEMANTIC_VERSION.fullmatch(schema_version) is None:
        errors.append("record schema version must follow semantic versioning")
    schema = record_schema.get("schema")
    if not isinstance(schema, Mapping):
        errors.append("record schema must be a JSON object")
        return errors
    try:
        _validate_json_value(schema, path="record schema")
    except ValueError as cause:
        errors.append(str(cause))
        return errors
    if schema.get("$schema") != DRAFT_2020_12:
        errors.append("record schema must declare JSON Schema Draft 2020-12")
    if schema.get("$id") != schema_id:
        errors.append("record schema $id must match its declared ID")
    if schema.get("type") != "array":
        errors.append("record schema root must validate the complete candidate array")
    reference_error = _schema_reference_error(schema, schema)
    if reference_error is not None:
        errors.append(reference_error)
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as cause:
        errors.append(f"record schema is invalid: {cause.message}")
    return errors


def _absolute_uri(value: str) -> bool:
    """Check whether a schema ID is an absolute URI.

    Args:
        value: Candidate schema identifier.

    Returns:
        bool: True when the URI has a scheme and no fragment.
    """
    parsed = urlsplit(value)
    return bool(parsed.scheme) and not parsed.fragment


def _schema_reference_error(
    root: Mapping[str, JsonValue],
    value: JsonValue,
    resource_root: Mapping[str, JsonValue] | None = None,
) -> str | None:
    """Check references within each JSON Schema resource.

    Args:
        root: Top-level schema document.
        value: Current schema or child value.
        resource_root: Current resource for resolving local references.

    Returns:
        str | None: The first external or unresolved reference error, or None if all resolve.
    """
    if not isinstance(value, Mapping):
        return None
    if resource_root is None:
        resource_root = root
    elif "$id" in value and value is not resource_root:
        resource_root = value
    for keyword in ("$ref", "$dynamicRef"):
        if keyword not in value:
            continue
        reference = value[keyword]
        if not isinstance(reference, str) or not reference.startswith("#"):
            return f"record schema reference must be local: {reference!r}"
        if not _local_reference_exists(resource_root, reference):
            return f"record schema local reference does not resolve: {reference}"
    for nested in _schema_children(value):
        invalid = _schema_reference_error(root, nested, resource_root)
        if invalid is not None:
            return invalid
    return None


def _local_reference_exists(resource_root: Mapping[str, JsonValue], reference: str) -> bool:
    """Resolve a local JSON Pointer or anchor in a schema.

    Args:
        resource_root: Schema resource in which to search.
        reference: Local URI reference beginning with a hash.

    Returns:
        bool: True if the reference identifies the root, a valid path or a declared anchor.
    """
    fragment = unquote(reference[1:])
    if not fragment:
        return True
    if fragment.startswith("/"):
        current: JsonValue = resource_root
        for encoded_part in fragment[1:].split("/"):
            part = encoded_part.replace("~1", "/").replace("~0", "~")
            if isinstance(current, Mapping) and part in current:
                current = current[part]
            elif (
                isinstance(current, Sequence)
                and not isinstance(current, (str, bytes, bytearray))
                and part.isdigit()
                and int(part) < len(current)
            ):
                current = current[int(part)]
            else:
                return False
        return True
    return _contains_schema_anchor(resource_root, fragment, resource_root)


def _contains_schema_anchor(
    value: JsonValue,
    anchor: str,
    resource_root: Mapping[str, JsonValue],
) -> bool:
    """Search the current schema resource for an anchor.

    Args:
        value: Current schema or child value.
        anchor: Decoded anchor name.
        resource_root: Resource whose nested schemas may declare the anchor.

    Returns:
        bool: True if a static or dynamic anchor matches within this resource.
    """
    if not isinstance(value, Mapping):
        return False
    if value is not resource_root and "$id" in value:
        return False
    if value.get("$anchor") == anchor or value.get("$dynamicAnchor") == anchor:
        return True
    return any(
        _contains_schema_anchor(nested, anchor, resource_root) for nested in _schema_children(value)
    )


def _schema_children(schema: Mapping[str, JsonValue]) -> tuple[JsonValue, ...]:
    """Collect values under Draft 2020-12 child schema keywords.

    Args:
        schema: Schema whose immediate children to inspect.

    Returns:
        tuple[JsonValue, ...]: Direct child schemas without unrelated annotation values.
    """
    children: list[JsonValue] = []
    for keyword in SCHEMA_VALUE_KEYWORDS:
        if keyword in schema:
            children.append(schema[keyword])
    for keyword in SCHEMA_ARRAY_KEYWORDS:
        value = schema.get(keyword)
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            children.extend(value)
    for keyword in SCHEMA_MAPPING_KEYWORDS:
        value = schema.get(keyword)
        if isinstance(value, Mapping):
            children.extend(value.values())
    return tuple(children)


def _declaration_information(
    declaration: Mapping[str, JsonValue] | None,
) -> tuple[str | None, str | None, str | None, Mapping[str, JsonValue]]:
    """Extract public listing fields from one declaration when present.

    Args:
        declaration: Manifest entry, or None if no unique declaration was found.

    Returns:
        tuple[str | None, str | None, str | None, Mapping[str, JsonValue]]: Implementation
            version, schema ID, schema version and schema, using None or an empty mapping for
            missing fields.
    """
    if declaration is None:
        return None, None, None, {}
    implementation_version = declaration.get("implementation_version")
    record_schema = declaration.get("record_schema")
    if not isinstance(record_schema, Mapping):
        return (
            implementation_version if isinstance(implementation_version, str) else None,
            None,
            None,
            {},
        )
    schema_id = record_schema.get("id")
    schema_version = record_schema.get("version")
    schema = record_schema.get("schema")
    return (
        implementation_version if isinstance(implementation_version, str) else None,
        schema_id if isinstance(schema_id, str) else None,
        schema_version if isinstance(schema_version, str) else None,
        schema if isinstance(schema, Mapping) else {},
    )


def _discovery_sort_key(extractor: _DiscoveredExtractor) -> tuple[str, str, str]:
    """Order Extractors consistently across installations.

    Args:
        extractor: Discovery record to sort.

    Returns:
        tuple[str, str, str]: Extractor ID, case-folded distribution name and provider version.
    """
    return (
        extractor.info.id,
        extractor.info.provider_distribution.casefold(),
        extractor.info.provider_version,
    )


def _converted_document(markdown: str, line_starts: Sequence[int]) -> ConvertedDocument:
    """Translate Marko output into provider-facing site2md nodes.

    Args:
        markdown: Original Markdown before line-ending normalization.
        line_starts: Starting offsets of lines in the original Markdown.

    Returns:
        ConvertedDocument: A document divided at source markers, with spans in the original text.
    """
    normalized, original_offsets = _normalize_markdown(markdown)
    formulas = marko.MarkoExtension(parser_mixins=[_FormulaFirstParser], elements=[Formula])
    marko_document = marko.Markdown(extensions=["gfm", formulas]).parse(normalized)
    section_nodes: list[list[Node]] = [[]]
    section_sources: list[str | None] = [None]
    section_has_markdown = [False]

    for marko_node in marko_document.children:
        marker_source = _source_marker(markdown, original_offsets, marko_node)
        if marker_source is not None:
            if not section_has_markdown[-1] and section_sources[-1] is None:
                section_sources[-1] = marker_source
            else:
                section_nodes.append([])
                section_sources.append(marker_source)
                section_has_markdown.append(False)
            continue
        section_has_markdown[-1] = True
        if type(marko_node).__name__ == "BlankLine":
            continue
        section_index = len(section_nodes) - 1
        section_nodes[section_index].append(
            _owned_node(line_starts, original_offsets, marko_node, section_index)
        )

    sections = tuple(
        SourceSection(source=source, nodes=tuple(nodes))
        for source, nodes in zip(section_sources, section_nodes, strict=True)
    )
    return ConvertedDocument(sections=sections, _markdown=markdown)


def _normalize_markdown(markdown: str) -> tuple[str, tuple[int, ...]]:
    """Normalize line endings and NUL characters for Marko.

    Args:
        markdown: Original Markdown before line-ending normalization.

    Returns:
        tuple[str, tuple[int, ...]]: Normalized text and its original offsets, including the end
            of the document.
    """
    # Only line endings and NUL change, so the text between them is copied a run at a time.
    normalized: list[str] = []
    original_offsets: list[int] = []
    copied = 0
    for replaced in NORMALIZED_CHARACTERS.finditer(markdown):
        start, end = replaced.span()
        normalized.append(markdown[copied:start])
        normalized.append("�" if replaced.group() == "\x00" else "\n")
        original_offsets.extend(range(copied, start + 1))
        copied = end
    normalized.append(markdown[copied:])
    original_offsets.extend(range(copied, len(markdown) + 1))
    return "".join(normalized), tuple(original_offsets)


def _source_marker(
    markdown: str, original_offsets: Sequence[int], marko_node: object
) -> str | None:
    """Read source attribution from a standalone HTML comment.

    Args:
        markdown: Original Markdown before line-ending normalization.
        original_offsets: Mapping from normalized character offsets to original offsets.
        marko_node: Candidate block from Marko.

    Returns:
        str | None: The attributed source or None if the block is not a source marker.
    """
    if type(marko_node).__name__ != "HTMLBlock":
        return None
    # Marko supplies source offsets at parse time but omits them from the base element type.
    start, end = cast(PositionedMarkoNode, marko_node).source_span
    match = SOURCE_MARKER.fullmatch(markdown[original_offsets[start] : original_offsets[end]])
    return match.group("source") if match else None


def _owned_node(
    line_starts: Sequence[int],
    original_offsets: Sequence[int],
    marko_node: object,
    section_index: int,
) -> Node:
    """Translate a Marko subtree into provider-visible nodes.

    Args:
        line_starts: Starting offsets of lines in the original Markdown.
        original_offsets: Mapping from normalized character offsets to original offsets.
        marko_node: Source-mapped element from the Markdown tree.
        section_index: Zero-based index of the owning source section.

    Returns:
        Node: A node with semantic text, attributes, children and original source coordinates.
    """
    node_type = type(marko_node).__name__
    kind = NODE_KINDS.get(node_type, "unknown")
    raw_children = getattr(marko_node, "children", ())
    children: tuple[Node, ...]
    if node_type == "HTMLBlock":
        children = ()
        body = getattr(marko_node, "body", "")
        text = body if isinstance(body, str) else ""
    elif node_type in {"CodeBlock", "FencedCode"}:
        children = ()
        text = _code_text(raw_children)
    elif isinstance(raw_children, list):
        children = tuple(
            _owned_node(line_starts, original_offsets, child, section_index)
            for child in raw_children
            if getattr(child, "source_span", None) is not None
        )
        text = ""
    elif isinstance(raw_children, str):
        children = ()
        text = _node_text(node_type, raw_children)
    else:
        children = ()
        text = ""
    attributes: dict[str, JsonValue] = {}
    level = getattr(marko_node, "level", None)
    if isinstance(level, int):
        attributes["level"] = level
    if node_type == "List":
        attributes.update(
            ordered=bool(getattr(marko_node, "ordered", False)),
            start=getattr(marko_node, "start", 1),
            tight=bool(getattr(marko_node, "tight", False)),
        )
    if node_type == "LineBreak":
        attributes["soft"] = bool(getattr(marko_node, "soft", False))
    checked = getattr(marko_node, "checked", None)
    if isinstance(checked, bool):
        attributes["checked"] = checked
    if node_type in {"Link", "AutoLink", "Url", "Image"}:
        attributes["destination"] = _decode_entities(str(getattr(marko_node, "dest", "")))
        title = getattr(marko_node, "title", None)
        if isinstance(title, str) and title:
            attributes["title"] = _decode_entities(title)
    if node_type in {"CodeBlock", "FencedCode"}:
        language = getattr(marko_node, "lang", "")
        if isinstance(language, str) and language:
            attributes["language"] = _decode_entities(language)
    if node_type == "TableCell":
        attributes["header"] = bool(getattr(marko_node, "header", False))
        alignment = getattr(marko_node, "align", None)
        if isinstance(alignment, str):
            attributes["alignment"] = alignment
    # Marko supplies source offsets at parse time but omits them from the base element type.
    start, end = cast(PositionedMarkoNode, marko_node).source_span
    return Node(
        kind=kind,
        text=text,
        attributes=attributes,
        children=children,
        span=_source_span(
            line_starts,
            original_offsets,
            section_index,
            start,
            end,
        ),
    )


def _code_text(raw_children: object) -> str:
    """Read the literal contents of a Marko code block.

    Args:
        raw_children: Child collection supplied by Marko.

    Returns:
        str: Code text without the fence, or an empty string if no text is present.
    """
    if isinstance(raw_children, list) and len(raw_children) == 1:
        text = getattr(raw_children[0], "children", "")
        if isinstance(text, str):
            return text
    return ""


def _node_text(node_type: str, text: str) -> str:
    """Translate a leaf into the text visible to an Extractor.

    Args:
        node_type: Marko element class name.
        text: Original leaf contents.

    Returns:
        str: A newline for breaks, decoded prose for text or the unchanged literal contents.
    """
    if node_type == "LineBreak":
        return "\n"
    if node_type in {"RawText", "Literal"}:
        return _decode_entities(text)
    return text


def _decode_entities(text: str) -> str:
    """Decode complete, defined CommonMark entity references in text.

    Args:
        text: Markdown prose or an HTML attribute value.

    Returns:
        str: Text with known references replaced and unknown references preserved.
    """
    return ENTITY_REFERENCE.sub(_decode_entity, text)


def _decode_entity(match: re.Match[str]) -> str:
    """Decode one complete CommonMark entity reference when it is defined.

    Args:
        match: Numeric or named entity including its terminating semicolon.

    Returns:
        str: Decoded characters or the original unknown reference.
    """
    reference = match.group()
    if reference.startswith("&#"):
        return html.unescape(reference)
    return html5.get(reference[1:], reference)


def _source_span(
    line_starts: Sequence[int],
    original_offsets: Sequence[int],
    section_index: int,
    normalized_start: int,
    normalized_end: int,
) -> SourceSpan:
    """Map normalized offsets to an original source range.

    Args:
        line_starts: Starting offsets of lines in the original Markdown.
        original_offsets: Mapping from normalized character offsets to original offsets.
        section_index: Zero-based index of the owning source section.
        normalized_start: Inclusive start in normalized Markdown.
        normalized_end: Exclusive end in normalized Markdown.

    Returns:
        SourceSpan: Original character offsets and one-based line numbers.
    """
    start = original_offsets[normalized_start]
    end = original_offsets[normalized_end]
    return SourceSpan(
        source_section=section_index,
        start=start,
        end=end,
        start_line=_line_number(line_starts, start),
        end_line=_line_number(line_starts, max(start, end - 1)),
    )


def _line_starts(markdown: str) -> tuple[int, ...]:
    """Index the starts of lines in the original Markdown.

    Args:
        markdown: Original Markdown before line-ending normalization.

    Returns:
        tuple[int, ...]: Zero followed by the character offset after each line ending.
    """
    return (0, *(line_ending.end() for line_ending in LINE_ENDING.finditer(markdown)))


def _line_number(line_starts: Sequence[int], offset: int) -> int:
    """Find the line containing an original character offset.

    Args:
        line_starts: Starting offsets of lines in the original Markdown.
        offset: Zero-based offset into the source.

    Returns:
        int: The one-based line number.
    """
    return bisect.bisect_right(line_starts, offset)


def _validated_diagnostics(
    diagnostics: tuple[Diagnostic, ...],
    extractor_id: str,
    document: ConvertedDocument,
    line_starts: Sequence[int],
    section_bounds: Sequence[tuple[int, int] | None],
) -> tuple[Diagnostic, ...]:
    """Validate ordered provider diagnostics at the host boundary.

    Args:
        diagnostics: Ordered diagnostics supplied by the provider.
        extractor_id: Exact provider-qualified Extractor ID.
        document: Converted document supplied to the Extractor.
        line_starts: Starting offsets of lines in the original Markdown.
        section_bounds: Bounds of each source section in the original Markdown.

    Returns:
        tuple[Diagnostic, ...]: The original diagnostics with their codes and source spans
            checked.

    Raises:
        ExtractionError: If a diagnostic or one of its spans is invalid.
    """
    if not isinstance(diagnostics, tuple):
        raise ExtractionError(
            "site2md.extractor_output_invalid",
            "Extractor diagnostics must be an ordered sequence",
        )
    for index, diagnostic in enumerate(diagnostics):
        if not isinstance(diagnostic, Diagnostic):
            raise ExtractionError(
                "site2md.extractor_output_invalid",
                f"Extractor diagnostic {index} has an invalid type",
            )
        if diagnostic.severity not in {"warning", "error"}:
            raise ExtractionError(
                "site2md.extractor_output_invalid",
                f"Extractor diagnostic {index} has an invalid severity",
            )
        if (
            not isinstance(diagnostic.code, str)
            or EXTRACTOR_ID.fullmatch(diagnostic.code) is None
            or not diagnostic.code.startswith(f"{extractor_id}.")
        ):
            raise ExtractionError(
                "site2md.extractor_output_invalid",
                f"Extractor diagnostic {index} has an invalid namespaced code",
            )
        if not isinstance(diagnostic.message, str) or not diagnostic.message.strip():
            raise ExtractionError(
                "site2md.extractor_output_invalid",
                f"Extractor diagnostic {index} must have a nonempty message",
            )
        for span_index, span in enumerate(diagnostic.provenance):
            _validate_span(
                span,
                document,
                line_starts,
                section_bounds,
                context=f"diagnostic {index} provenance {span_index}",
            )
    return diagnostics


def _validated_records(
    records: tuple[RecordCandidate, ...],
    document: ConvertedDocument,
    line_starts: Sequence[int],
    section_bounds: Sequence[tuple[int, int] | None],
) -> tuple[tuple[RecordCandidate, ...], list[dict[str, JsonValue]]]:
    """Validate candidate values and provenance without changing their order.

    Args:
        records: Candidate records supplied by the provider.
        document: Converted document supplied to the Extractor.
        line_starts: Starting offsets of lines in the original Markdown.
        section_bounds: Bounds of each source section in the original Markdown.

    Returns:
        tuple[tuple[RecordCandidate, ...], list[dict[str, JsonValue]]]: Validated candidates and
            their mutable JSON values for schema validation.

    Raises:
        ExtractionError: If a candidate, value or provenance span is invalid.
    """
    if not isinstance(records, tuple):
        raise ExtractionError(
            "site2md.extractor_output_invalid",
            "Extractor records must be an ordered sequence",
        )
    native_values: list[dict[str, JsonValue]] = []
    for index, candidate in enumerate(records):
        if not isinstance(candidate, RecordCandidate):
            raise ExtractionError(
                "site2md.extractor_output_invalid",
                f"Record candidate {index} has an invalid type",
            )
        if not isinstance(candidate.value, Mapping):
            raise ExtractionError(
                "site2md.extractor_output_invalid",
                f"Record candidate {index} value must be an object",
            )
        try:
            _validate_json_value(candidate.value, path=f"record candidate {index}")
        except (TypeError, ValueError) as cause:
            raise ExtractionError(
                "site2md.extractor_output_invalid",
                str(cause),
            ) from cause
        if not candidate.provenance:
            raise ExtractionError(
                "site2md.provenance_invalid",
                f"Record candidate {index} must have at least one provenance span",
            )
        for span_index, span in enumerate(candidate.provenance):
            _validate_span(
                span,
                document,
                line_starts,
                section_bounds,
                context=f"record candidate {index} provenance {span_index}",
            )
        native_values.append({key: _json_native(value) for key, value in candidate.value.items()})
    return records, native_values


def _validate_json_value(
    value: object,
    *,
    path: str,
    ancestors: set[int] | None = None,
) -> None:
    """Reject values outside the finite JSON data model.

    Args:
        value: Candidate JSON value to inspect recursively.
        path: Field path used in diagnostics.
        ancestors: Container identities on the current recursion path.

    Raises:
        TypeError: If a mapping key is not a string.
        ValueError: If a value is cyclic, non-finite or outside the JSON data model.
    """
    if value is None or type(value) in {bool, int, str}:
        return
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError(f"{path} contains a non-finite number")
        return
    if isinstance(value, Mapping):
        ancestors = set() if ancestors is None else ancestors
        identity = id(value)
        if identity in ancestors:
            raise ValueError(f"{path} contains a cyclic JSON value")
        ancestors.add(identity)
        try:
            for key, nested in value.items():
                if not isinstance(key, str):
                    raise TypeError(f"{path} contains a non-string object key")
                _validate_json_value(
                    nested,
                    path=f"{path}.{key}",
                    ancestors=ancestors,
                )
        finally:
            ancestors.remove(identity)
        return
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        ancestors = set() if ancestors is None else ancestors
        identity = id(value)
        if identity in ancestors:
            raise ValueError(f"{path} contains a cyclic JSON value")
        ancestors.add(identity)
        try:
            for index, nested in enumerate(value):
                _validate_json_value(
                    nested,
                    path=f"{path}[{index}]",
                    ancestors=ancestors,
                )
        finally:
            ancestors.remove(identity)
        return
    raise ValueError(f"{path} contains a non-JSON-native value")


def _section_bounds(document: ConvertedDocument) -> tuple[tuple[int, int] | None, ...]:
    """Find the outer character bounds of each source section.

    Args:
        document: Converted document supplied to the Extractor.

    Returns:
        tuple[tuple[int, int] | None, ...]: Start and end offsets per section, or None for an
            empty section.
    """
    return tuple(
        (
            min(node.span.start for node in section.nodes),
            max(node.span.end for node in section.nodes),
        )
        if section.nodes
        else None
        for section in document.sections
    )


def _validate_span(
    span: SourceSpan,
    document: ConvertedDocument,
    line_starts: Sequence[int],
    section_bounds: Sequence[tuple[int, int] | None],
    *,
    context: str,
) -> None:
    """Validate one provider-supplied span against the converted document.

    Args:
        span: Provider-supplied source coordinates.
        document: Converted document supplied to the Extractor.
        line_starts: Starting offsets of lines in the original Markdown.
        section_bounds: Bounds of each source section in the original Markdown.
        context: Description of the record or diagnostic used in errors.

    Raises:
        ExtractionError: If the span is invalid or disagrees with the source coordinates.
    """
    if not isinstance(span, SourceSpan):
        raise ExtractionError(
            "site2md.provenance_invalid",
            f"{context} is not a SourceSpan",
        )
    integer_fields = (
        span.source_section,
        span.start,
        span.end,
        span.start_line,
        span.end_line,
    )
    if any(type(value) is not int for value in integer_fields):
        raise ExtractionError(
            "site2md.provenance_invalid",
            f"{context} contains a non-integer coordinate",
        )
    if not 0 <= span.source_section < len(document.sections):
        raise ExtractionError(
            "site2md.provenance_invalid",
            f"{context} refers to an unknown source section",
        )
    if not 0 <= span.start < span.end <= len(document._markdown):
        raise ExtractionError(
            "site2md.provenance_invalid",
            f"{context} falls outside the converted document",
        )
    # Computed once per document: a scan of the section here would run for every span.
    bounds = section_bounds[span.source_section]
    if bounds is None:
        raise ExtractionError(
            "site2md.provenance_invalid",
            f"{context} refers to an empty source section",
        )
    if span.start < bounds[0] or span.end > bounds[1]:
        raise ExtractionError(
            "site2md.provenance_invalid",
            f"{context} falls outside its source section",
        )
    start_line = _line_number(line_starts, span.start)
    end_line = _line_number(line_starts, span.end - 1)
    if (span.start_line, span.end_line) != (start_line, end_line):
        raise ExtractionError(
            "site2md.provenance_invalid",
            f"{context} has line numbers inconsistent with its offsets",
        )


def _schema_validation_message(error: ValidationError) -> str:
    """Format a validation failure with its JSON path.

    Args:
        error: Schema error produced while checking the record array.

    Returns:
        str: The root-relative field path followed by the validator's message.
    """
    location = "$"
    for part in error.absolute_path:
        location += f"[{part}]" if isinstance(part, int) else f".{part}"
    return f"{location}: {error.message}"


def _freeze_json_value(value: JsonValue) -> JsonValue:
    """Protect the validated result from changes to nested containers.

    Args:
        value: JSON-compatible result value.

    Returns:
        JsonValue: A read-only mapping, a tuple or the original scalar.
    """
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze_json_value(nested) for key, nested in value.items()})
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return tuple(_freeze_json_value(nested) for nested in value)
    return value


def _json_native(value: JsonValue) -> JsonValue:
    """Copy a JSON value into serializable Python containers.

    Args:
        value: Value that may include read-only mappings or tuples.

    Returns:
        JsonValue: An ordered dictionary, a list or the unchanged scalar.
    """
    if isinstance(value, Mapping):
        return {key: _json_native(nested) for key, nested in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_json_native(nested) for nested in value]
    return value


def _dump_json(value: JsonValue) -> str:
    """Serialize JSON deterministically without escaping Unicode.

    Args:
        value: Validated value to serialize.

    Returns:
        str: Two-space indented JSON followed by one newline.
    """
    return (
        json.dumps(
            _json_native(value),
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        )
        + "\n"
    )


def _result_payload(
    *,
    markdown: str,
    document: ConvertedDocument,
    records: tuple[RecordCandidate, ...],
    diagnostics: tuple[Diagnostic, ...],
    provider: Distribution,
    declaration: Mapping[str, JsonValue],
) -> Mapping[str, JsonValue]:
    """Construct the host-owned extraction-result envelope.

    Args:
        markdown: Original Markdown before line-ending normalization.
        document: Converted document supplied to the Extractor.
        records: Validated candidates in provider order.
        diagnostics: Validated provider diagnostics in their original order.
        provider: Distribution that supplied the Extractor.
        declaration: Extractor metadata from the provider manifest.

    Returns:
        Mapping[str, JsonValue]: The versioned envelope containing the records, provenance, source
            identity and diagnostics.
    """
    schema = declaration["record_schema"]
    assert isinstance(schema, Mapping)
    return {
        "format_version": 1,
        "extractor": {
            "id": declaration["id"],
            "interface_version": declaration["interface_version"],
            "implementation_version": declaration["implementation_version"],
        },
        "provider": {
            "distribution": provider.metadata["Name"],
            "version": provider.version,
        },
        "record_schema": {"id": schema["id"], "version": schema["version"]},
        "input_digest": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        "source_sections": [
            {"index": index, "source": section.source}
            for index, section in enumerate(document.sections)
        ],
        "records": [
            {
                "value": candidate.value,
                "provenance": _provenance(candidate, document),
            }
            for candidate in records
        ],
        "diagnostics": [
            {
                "severity": diagnostic.severity,
                "code": diagnostic.code,
                "message": diagnostic.message,
                "provenance": [_span_payload(span, document) for span in diagnostic.provenance],
            }
            for diagnostic in diagnostics
        ],
    }


def _provenance(candidate: RecordCandidate, document: ConvertedDocument) -> Mapping[str, JsonValue]:
    """Serialize ordered source spans with the first span as primary.

    Args:
        candidate: Validated record with at least one source span.
        document: Converted document supplied to the Extractor.

    Returns:
        Mapping[str, JsonValue]: Primary coordinates and the complete ordered list of spans.
    """
    primary = dict(_span_payload(candidate.provenance[0], document))
    primary["spans"] = [_span_payload(span, document) for span in candidate.provenance]
    return primary


def _span_payload(span: SourceSpan, document: ConvertedDocument) -> Mapping[str, JsonValue]:
    """Serialize one source span with its source attribution.

    Args:
        span: Validated span to serialize.
        document: Converted document supplied to the Extractor.

    Returns:
        Mapping[str, JsonValue]: Source attribution, section index, character offsets and line
            numbers.
    """
    section = document.sections[span.source_section]
    return {
        "source_section": span.source_section,
        "source": section.source,
        "start": span.start,
        "end": span.end,
        "start_line": span.start_line,
        "end_line": span.end_line,
    }


def list_extractors() -> tuple[ExtractorInfo, ...]:
    """Inspect installed Extractors without importing provider code.

    Returns:
        tuple[ExtractorInfo, ...]: Static metadata and availability for each Extractor in stable
            order.
    """
    return tuple(extractor.info for extractor in _discover_extractors())


def extract(
    markdown: str, extractor_id: str, *, entry_points_only: bool = False
) -> ExtractionResult:
    """Extract validated records from Markdown using one exact Extractor ID.

    Args:
        markdown: Original Markdown before line-ending normalization.
        extractor_id: Exact provider-qualified Extractor ID.
        entry_points_only: Skip distributions without an Extractor entry point, including any with
            only a manifest.

    Returns:
        ExtractionResult: Validated records, source evidence and diagnostics with deterministic
            JSON serialization.

    Raises:
        ExtractionError: If lookup, provider execution or output validation fails.
    """
    selected = _selected_extractor(extractor_id, entry_points_only=entry_points_only)
    provider = selected.provider
    declaration = selected.declaration
    entry_point = selected.entry_point
    if declaration is None or entry_point is None:
        raise AssertionError("Available Extractor lacks static discovery metadata")
    schema = selected.info.record_schema

    try:
        factory = entry_point.load()
    except Exception as cause:
        raise ExtractionError(
            "site2md.extractor_import_failed",
            f"Could not import Extractor {extractor_id}: {cause}",
        ) from cause
    if not callable(factory):
        interface_cause = TypeError("Extractor entry point is not a callable factory")
        raise ExtractionError(
            "site2md.extractor_interface_invalid",
            f"Extractor {extractor_id} does not expose a callable factory",
        ) from interface_cause
    try:
        extractor = factory()
    except Exception as cause:
        raise ExtractionError(
            "site2md.extractor_factory_failed",
            f"Extractor factory {extractor_id} failed: {cause}",
        ) from cause
    extract_records: object = getattr(extractor, "extract", None)
    if not callable(extract_records):
        interface_cause = TypeError("Extractor factory result has no callable extract method")
        raise ExtractionError(
            "site2md.extractor_interface_invalid",
            f"Extractor factory {extractor_id} returned an incompatible object",
        ) from interface_cause
    line_starts = _line_starts(markdown)
    document = _converted_document(markdown, line_starts)
    try:
        provider_result = extract_records(document)
    except Exception as cause:
        raise ExtractionError(
            "site2md.extractor_execution_failed",
            f"Extractor {extractor_id} failed: {cause}",
        ) from cause
    if not isinstance(provider_result, Extraction):
        raise ExtractionError(
            "site2md.extractor_output_invalid",
            f"Extractor {extractor_id} returned an invalid extraction object",
        )
    section_bounds = _section_bounds(document)
    diagnostics = _validated_diagnostics(
        provider_result.diagnostics,
        extractor_id,
        document,
        line_starts,
        section_bounds,
    )
    if any(diagnostic.severity == "error" for diagnostic in diagnostics):
        raise ExtractionError(
            "site2md.extractor_reported_error",
            f"Extractor {extractor_id} reported an error",
            diagnostics=diagnostics,
        )
    records, values = _validated_records(
        provider_result.records, document, line_starts, section_bounds
    )
    validation_errors = sorted(
        Draft202012Validator(schema).iter_errors(values),
        key=lambda error: (
            tuple(str(part) for part in error.absolute_path),
            tuple(str(part) for part in error.absolute_schema_path),
            error.message,
        ),
    )
    if validation_errors:
        schema_diagnostics = tuple(
            Diagnostic(
                severity="error",
                code="site2md.record_schema_validation_failed",
                message=_schema_validation_message(error),
            )
            for error in validation_errors
        )
        raise ExtractionError(
            "site2md.record_schema_validation_failed",
            f"Extractor {extractor_id} returned records that do not match its schema",
            diagnostics=schema_diagnostics,
        )

    payload = _result_payload(
        markdown=markdown,
        document=document,
        records=records,
        diagnostics=diagnostics,
        provider=provider,
        declaration=declaration,
    )
    return ExtractionResult(payload=payload)
