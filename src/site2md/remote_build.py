"""Orchestrate one remote build from request through atomic destination replacement."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import soupsieve
from bs4 import BeautifulSoup, Tag

from site2md._output import stage_output
from site2md._types import RemoteBuildStage, RemoteMode, TraversalControl
from site2md.converter import convert_remote_page_to_markdown
from site2md.downloader import (
    DEFAULT_MAX_PAGE_SIZE_MIB,
    BrowserCleanupError,
    InvalidSelectorError,
    RemoteFetchError,
    RemotePage,
    TraversalRequestPolicy,
    check_not_intermediate_page,
    fetch_remote,
    fetch_robots_policy,
    normalize_url,
    url_origin,
)
from site2md.html import HtmlPage

DEFAULT_MAX_PAGES = 50
DEFAULT_MAX_DEPTH = 3
DEFAULT_MAX_TOTAL_SIZE_MIB = 250
_BYTES_PER_MIB = 1024 * 1024


@dataclass(frozen=True)
class RemoteBuildRequest:
    """Specify the input, destination and options for one remote build."""

    entry_url: str
    destination: Path
    mode: RemoteMode = "page"
    follow_selectors: tuple[str, ...] = ()
    max_pages: int | None = None
    max_depth: int | None = None
    include_query: bool = False
    max_total_size_mib: int | None = None
    max_page_size_mib: int | None = None
    use_browser: bool = False
    wait_for: str | None = None
    browser_profile: Path | None = None
    keep_temp: bool = False


@dataclass(frozen=True)
class RemoteBuildSummary:
    """Report the document and retrieval outcomes of a completed remote build."""

    fetched: int
    skipped: int
    failed: int
    warnings: tuple[str, ...]
    reached_limits: tuple[str, ...]
    retained_workspace: Path | None
    # The bytes written to the destination, so that a caller needn't read the file back.
    document: bytes


class RemoteBuildError(RuntimeError):
    """Report a fatal remote-build stage without coupling to a console."""

    def __init__(
        self,
        message: str,
        *,
        stage: RemoteBuildStage,
        retained_workspace: Path | None = None,
    ) -> None:
        """Identify the failed stage and any workspace kept for diagnosis.

        Args:
            message: Reason for the failure.
            stage: Operation that failed.
            retained_workspace: Workspace still on disk, if any.
        """
        super().__init__(message)
        self.stage = stage
        self.retained_workspace = retained_workspace


@dataclass(frozen=True)
class _RemoteLimits:
    """Store the effective budgets for one validated request."""

    max_page_size_mib: int
    max_pages: int
    max_depth: int
    max_total_size_mib: int

    @property
    def max_total_bytes(self) -> int:
        """Convert the aggregate content limit from mebibytes.

        Returns:
            int: Total body bytes allowed across the traversal.
        """
        return self.max_total_size_mib * _BYTES_PER_MIB


@dataclass
class _TraversalState:
    """Track requests, page counts and output fragments during traversal."""

    request: RemoteBuildRequest
    entry_page: RemotePage
    workspace: Path
    index_pages: list[dict[str, object]]
    limits: _RemoteLimits
    fragments: list[bytes]
    fetched: int
    skipped: int
    failed: int
    warnings: list[str]
    reached_limits: list[str]
    total_received: int
    seen_sources: set[str]
    admitted_urls: set[str]
    admitted_count: int
    pending: list[tuple[str, int]]
    page_limit_reached: bool


def _traverse_children(
    *,
    request: RemoteBuildRequest,
    entry_page: RemotePage,
    workspace: Path,
    index_pages: list[dict[str, object]],
    entry_fragment: bytes,
    limits: _RemoteLimits,
) -> _TraversalState:
    """Visit eligible children within the traversal budgets.

    Args:
        request: Mode and options for this build.
        entry_page: Starting page after redirects.
        workspace: Folder for fetched pages and Markdown fragments.
        index_pages: Debugging entries updated as pages are processed.
        entry_fragment: Converted Markdown of the starting page.
        limits: Validated size, page and depth budgets.

    Returns:
        _TraversalState: Ordered document fragments, request counts and diagnostics.
    """
    source_identity = normalize_url(entry_page.source_url)
    state = _TraversalState(
        request=request,
        entry_page=entry_page,
        workspace=workspace,
        index_pages=index_pages,
        limits=limits,
        fragments=[entry_fragment],
        fetched=1,
        skipped=0,
        failed=0,
        warnings=[],
        reached_limits=[],
        total_received=entry_page.body_bytes,
        seen_sources={source_identity},
        admitted_urls={source_identity},
        admitted_count=1,
        pending=[],
        page_limit_reached=False,
    )
    if request.mode == "follow":
        targets = _select_follow_targets(entry_page, request.follow_selectors)
    else:
        targets = _discover_site_targets(entry_page, include_query=request.include_query)
    _admit_targets(state, targets, 1)
    if not state.pending:
        return state

    policy, policy_warning = fetch_robots_policy(entry_page.source_url)
    if policy_warning is not None:
        state.warnings.append(policy_warning)
        state.skipped += len(state.pending)
        return state
    assert policy is not None
    request_policy = TraversalRequestPolicy.for_entry(
        entry_page.source_url,
        policy,
    )
    for index, (target, depth) in enumerate(state.pending, start=1):
        if _process_child(state, index, target, depth, request_policy) == "stop":
            break
    return state


def _admit_targets(
    state: _TraversalState,
    targets: Sequence[str],
    depth: int,
) -> None:
    """Admit unique targets without exceeding page or depth budgets.

    Args:
        state: Traversal state shared by the entry page and its children.
        targets: Candidate URLs in discovery order.
        depth: Distance in links from the entry page.
    """
    if state.page_limit_reached:
        return
    for target in targets:
        if target in state.admitted_urls:
            continue
        if state.request.mode == "site" and depth > state.limits.max_depth:
            _add_reached_limit(state, f"depth ({state.limits.max_depth})")
            continue
        if state.admitted_count >= state.limits.max_pages:
            _add_reached_limit(state, f"page count ({state.limits.max_pages})")
            state.page_limit_reached = True
            break
        state.admitted_urls.add(target)
        state.admitted_count += 1
        state.pending.append((target, depth))


def _process_child(
    state: _TraversalState,
    index: int,
    target: str,
    depth: int,
    request_policy: TraversalRequestPolicy,
) -> TraversalControl:
    """Fetch an admitted child and record the result.

    Args:
        state: Traversal state shared by the entry page and its children.
        index: One-based position in the traversal queue.
        target: Requested child URL before any redirects.
        depth: Distance in links from the entry page.
        request_policy: Origin checks and request pacing for this traversal.

    Returns:
        TraversalControl: Whether to proceed to the next child or stop traversal.
    """
    index_entry: dict[str, object] = {
        "requested_url": target,
        "status": "pending",
    }
    state.index_pages.append(index_entry)
    remaining_bytes = state.limits.max_total_bytes - state.total_received
    if remaining_bytes <= 0:
        state.skipped += len(state.pending) - index + 1
        index_entry["status"] = "skipped"
        index_entry["detail"] = "aggregate content budget reached"
        _write_debugging_index(state.workspace, state.index_pages)
        _add_reached_limit(
            state,
            f"aggregate content ({state.limits.max_total_size_mib} MiB)",
        )
        return "stop"

    child_path = state.workspace / f"page-{index:04}.html"
    index_entry["html"] = child_path.name
    _write_debugging_index(state.workspace, state.index_pages)
    try:
        child = fetch_remote(
            target,
            state.request.mode,
            max_page_size_mib=state.limits.max_page_size_mib,
            max_body_bytes=remaining_bytes,
            content_path=child_path,
            request_policy=request_policy,
        )
        # Raised here, it is handled like any other failed child, and its body is counted once.
        check_not_intermediate_page(target, child)
    except RemoteFetchError as error:
        return _handle_child_fetch_error(
            state,
            index,
            target,
            index_entry,
            child_path,
            error,
        )
    except BaseException as error:
        _record_fatal_fetch(index_entry, child_path, error)
        _write_debugging_index(state.workspace, state.index_pages)
        raise

    state.total_received += child.body_bytes
    return _process_fetched_child(
        state,
        index,
        target,
        depth,
        index_entry,
        child,
    )


def _handle_child_fetch_error(
    state: _TraversalState,
    index: int,
    target: str,
    index_entry: MutableMapping[str, object],
    child_path: Path,
    error: RemoteFetchError,
) -> TraversalControl:
    """Distinguish a skipped child from a failed fetch and update diagnostics.

    Args:
        state: Traversal state shared by the entry page and its children.
        index: One-based position in the traversal queue.
        target: Requested child URL before any redirects.
        index_entry: Debugging entry for this request.
        child_path: Workspace path that may contain a partial response.
        error: Reason the child could not be fetched.

    Returns:
        TraversalControl: A stop signal when the aggregate budget is exhausted, otherwise
            continue.
    """
    state.total_received += error.bytes_received
    _record_fetch_failure(index_entry, child_path, error)
    if error.policy_rejection is not None:
        state.skipped += 1
        index_entry["status"] = "skipped"
        index_entry["detail"] = str(error)
        state.warnings.append(str(error))
        _write_debugging_index(state.workspace, state.index_pages)
        return "continue"

    if error.reached_limit == "aggregate":
        state.skipped += len(state.pending) - index + 1
        index_entry["status"] = "skipped"
        index_entry["detail"] = f"aggregate content budget reached: {error}"
        state.warnings.append(f"Discarded incomplete child {target}: {error}")
        _add_reached_limit(
            state,
            f"aggregate content ({state.limits.max_total_size_mib} MiB)",
        )
        _write_debugging_index(state.workspace, state.index_pages)
        return "stop"

    state.failed += 1
    index_entry["status"] = "failed"
    index_entry["detail"] = str(error)
    state.warnings.append(f"Could not fetch {target}: {error}")
    _write_debugging_index(state.workspace, state.index_pages)
    if state.total_received >= state.limits.max_total_bytes:
        state.skipped += len(state.pending) - index
        _add_reached_limit(
            state,
            f"aggregate content ({state.limits.max_total_size_mib} MiB)",
        )
        return "stop"
    return "continue"


def _process_fetched_child(
    state: _TraversalState,
    index: int,
    target: str,
    depth: int,
    index_entry: MutableMapping[str, object],
    child: RemotePage,
) -> TraversalControl:
    """Check a child's final URL, discover links and append converted Markdown.

    Args:
        state: Traversal state shared by the entry page and its children.
        index: One-based position in the traversal queue.
        target: Requested child URL before any redirects.
        depth: Distance in links from the entry page.
        index_entry: Debugging entry for this request.
        child: Final page and response details.

    Returns:
        TraversalControl: A continuation signal even when the child is skipped or conversion
            fails.
    """
    index_entry["source_url"] = child.source_url
    index_entry["body_bytes"] = child.body_bytes
    index_entry["stored_bytes"] = len(child.content)
    index_entry["status"] = "fetched"
    final_url = normalize_url(child.source_url)
    if url_origin(final_url) != url_origin(state.entry_page.source_url):
        state.skipped += 1
        state.warnings.append(f"Child redirect left the traversal origin: {child.source_url}.")
        index_entry["status"] = "skipped"
        index_entry["detail"] = "final URL left the traversal origin"
        _write_debugging_index(state.workspace, state.index_pages)
        return "continue"
    if final_url in state.seen_sources:
        state.skipped += 1
        index_entry["status"] = "skipped"
        index_entry["detail"] = "final URL duplicated an earlier source"
        _write_debugging_index(state.workspace, state.index_pages)
        return "continue"

    state.seen_sources.add(final_url)
    state.admitted_urls.add(final_url)
    if state.request.mode == "site":
        _admit_targets(
            state,
            _discover_site_targets(child, include_query=state.request.include_query),
            depth + 1,
        )
    try:
        child_markdown = convert_remote_page_to_markdown(child)
    except Exception as error:
        state.failed += 1
        state.warnings.append(f"Could not convert {target}: {error}")
        index_entry["status"] = "failed"
        index_entry["detail"] = f"conversion failed: {error}"
        _write_debugging_index(state.workspace, state.index_pages)
        return "continue"

    fragment = _source_section_bytes(child_markdown)
    child_converted = state.workspace / f"converted-{index:04}.md"
    child_converted.write_bytes(fragment)
    index_entry["markdown"] = child_converted.name
    index_entry["status"] = "converted"
    _write_debugging_index(state.workspace, state.index_pages)
    state.fragments.append(fragment)
    state.fetched += 1
    return "continue"


def _add_reached_limit(state: _TraversalState, limit: str) -> None:
    """Record one reached traversal limit without duplicate diagnostics.

    Args:
        state: Traversal state shared by the entry page and its children.
        limit: Readable name and value of the exhausted budget.
    """
    if limit not in state.reached_limits:
        state.reached_limits.append(limit)


def _remote_build_failure(error: BaseException) -> RemoteBuildError:
    """Prepare a failure for cleanup and CLI reporting.

    Args:
        error: Exception raised after the workspace was created.

    Returns:
        RemoteBuildError: The existing failure or one identifying an interruption or unexpected
            error.
    """
    if isinstance(error, RemoteBuildError):
        return error
    if isinstance(error, KeyboardInterrupt):
        return RemoteBuildError("Remote build interrupted.", stage="interruption")
    return RemoteBuildError(
        f"Unexpected remote build failure: {error}",
        stage="unexpected",
    )


def _validate_request(request: RemoteBuildRequest) -> _RemoteLimits:
    """Validate remote-mode options before storage or network access.

    Args:
        request: Remote build options supplied by the caller.

    Returns:
        _RemoteLimits: Effective limits after applying defaults for the selected mode.

    Raises:
        RemoteBuildError: If the URL, options or budgets are invalid.
    """
    parsed_url = urlsplit(request.entry_url)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
        raise RemoteBuildError(
            "Remote input must be an HTTP(S) URL.",
            stage="validation",
        )
    if request.mode not in {"page", "follow", "site"}:
        raise RemoteBuildError(
            f"Unsupported remote mode: {request.mode}",
            stage="validation",
        )

    if request.use_browser and request.mode != "page":
        raise RemoteBuildError(
            "--browser can only be used with --mode page.",
            stage="validation",
        )
    if request.wait_for is not None and not request.use_browser:
        raise RemoteBuildError(
            "--wait-for can only be used with --browser.",
            stage="validation",
        )
    if request.browser_profile is not None and not request.use_browser:
        raise RemoteBuildError(
            "--browser-profile can only be used with --browser.",
            stage="validation",
        )
    # A typo would otherwise start a new profile, and the page would be read as a stranger.
    if request.browser_profile is not None and not request.browser_profile.is_dir():
        raise RemoteBuildError(
            f"Browser profile folder '{request.browser_profile}' "
            "does not exist or is not a folder.",
            stage="validation",
        )
    if request.mode != "follow" and request.follow_selectors:
        raise RemoteBuildError(
            "--follow-selector can only be used with --mode follow.",
            stage="validation",
        )
    if request.mode == "page" and request.max_pages is not None:
        raise RemoteBuildError(
            "--max-pages can only be used with --mode follow or --mode site.",
            stage="validation",
        )
    if request.mode == "page" and request.max_total_size_mib is not None:
        raise RemoteBuildError(
            "--max-total-size-mib can only be used with --mode follow or --mode site.",
            stage="validation",
        )
    if request.mode != "site" and request.max_depth is not None:
        raise RemoteBuildError(
            "--max-depth can only be used with --mode site.",
            stage="validation",
        )
    if request.mode != "site" and request.include_query:
        raise RemoteBuildError(
            "--include-query can only be used with --mode site.",
            stage="validation",
        )
    if request.mode == "follow" and not request.follow_selectors:
        raise RemoteBuildError(
            "--mode follow requires at least one --follow-selector.",
            stage="validation",
        )

    max_page_size_mib = request.max_page_size_mib or DEFAULT_MAX_PAGE_SIZE_MIB
    if request.max_page_size_mib is not None and request.max_page_size_mib <= 0:
        raise RemoteBuildError(
            "--max-page-size-mib must be a positive integer.",
            stage="validation",
        )
    max_pages = request.max_pages or DEFAULT_MAX_PAGES
    if request.max_pages is not None and request.max_pages <= 0:
        raise RemoteBuildError(
            "--max-pages must be a positive integer.",
            stage="validation",
        )
    max_depth = request.max_depth or DEFAULT_MAX_DEPTH
    if request.max_depth is not None and request.max_depth <= 0:
        raise RemoteBuildError(
            "--max-depth must be a positive integer.",
            stage="validation",
        )
    max_total_size_mib = request.max_total_size_mib or DEFAULT_MAX_TOTAL_SIZE_MIB
    if request.max_total_size_mib is not None and request.max_total_size_mib <= 0:
        raise RemoteBuildError(
            "--max-total-size-mib must be a positive integer.",
            stage="validation",
        )
    return _RemoteLimits(
        max_page_size_mib=max_page_size_mib,
        max_pages=max_pages,
        max_depth=max_depth,
        max_total_size_mib=max_total_size_mib,
    )


def _select_follow_targets(page: RemotePage, selectors: Sequence[str]) -> list[str]:
    """Select anchors matching the follow selectors.

    Args:
        page: Entry page to search.
        selectors: CSS selectors for eligible anchors.

    Returns:
        list[str]: Distinct same-origin destinations in document order.

    Raises:
        RemoteBuildError: If a selector is invalid or no eligible link matches.
    """
    try:
        compiled = tuple(soupsieve.compile(selector) for selector in selectors)
    except soupsieve.SelectorSyntaxError as error:
        raise RemoteBuildError(
            f"Invalid follow selector: {error}",
            stage="validation",
        ) from error

    def selected(anchor: Tag, _target: str) -> bool:
        """Check an anchor against the compiled selectors.

        Args:
            anchor: Candidate link element.
            _target: Resolved URL, unused because selectors apply to the element.

        Returns:
            bool: True if at least one selector matches.
        """
        return any(selector.match(anchor) for selector in compiled)

    targets = _ordered_anchor_targets(page, selected)

    if not targets:
        raise RemoteBuildError(
            "Follow selectors matched no eligible same-origin anchors.",
            stage="validation",
        )
    return targets


def _discover_site_targets(page: RemotePage, *, include_query: bool) -> list[str]:
    """Discover same-origin links eligible for site traversal.

    Args:
        page: Fetched page to inspect.
        include_query: Allow targets containing a query string.

    Returns:
        list[str]: Distinct targets in document order, excluding nofollow links.
    """

    def discoverable(anchor: Tag, target: str) -> bool:
        """Apply the nofollow and query-string rules.

        Args:
            anchor: Element supplying the link relation.
            target: Resolved URL to inspect for a query.

        Returns:
            bool: True when site traversal can follow this link.
        """
        rel = anchor.get("rel")
        rel_values = rel if isinstance(rel, list) else str(rel or "").split()
        if any(str(value).lower() == "nofollow" for value in rel_values):
            return False
        return include_query or not urlsplit(target).query

    return _ordered_anchor_targets(page, discoverable)


def _ordered_anchor_targets(
    page: RemotePage,
    include: Callable[[Tag, str], bool],
) -> list[str]:
    """Resolve anchor destinations and apply the selected traversal policy.

    Args:
        page: Source page that determines the base and origin.
        include: Predicate accepting the element and resolved URL.

    Returns:
        list[str]: Unique same-origin URLs in document order, excluding the source page.
    """
    soup = BeautifulSoup(
        page.content,
        "html.parser",
        from_encoding=page.encoding,
    )
    # Traversal resolves even fragment-only links when the base names a different page.
    base_url = HtmlPage(page.source_url, soup).base_url

    targets: list[str] = []
    seen: set[str] = {normalize_url(page.source_url)}
    source_origin = url_origin(page.source_url)
    for anchor in soup.find_all("a", href=True):
        href = anchor.get("href")
        if not isinstance(href, str) or not href:
            continue
        try:
            target = normalize_url(urljoin(base_url, href))
        except ValueError:
            continue
        if url_origin(target) != source_origin or not include(anchor, target):
            continue
        if target in seen:
            continue
        seen.add(target)
        targets.append(target)
    return targets


def _source_section_bytes(markdown: str) -> bytes:
    """Encode one page with the separator used in merged documents.

    Args:
        markdown: Converted page with source attribution.

    Returns:
        bytes: UTF-8 Markdown and a horizontal rule with native line endings.
    """
    # Encoded here, not by write_text, so that the document is assembled without reading files back.
    return f"{markdown}\n\n---\n\n".replace("\n", os.linesep).encode("utf-8")


def _write_debugging_index(
    workspace: Path,
    pages: Sequence[Mapping[str, object]],
) -> None:
    """Atomically write the human-readable, explicitly unstable workspace index.

    Args:
        workspace: Folder containing downloaded pages and converted fragments.
        pages: Request history in traversal order.

    Raises:
        OSError: If writing or replacing the index fails.
    """
    payload = {
        "notice": (
            "Human-readable debugging artifact; this format has no compatibility guarantees."
        ),
        "pages": pages,
    }
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=workspace,
            prefix=".index.",
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            temporary_file.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
            # No fsync: the index is throwaway debugging data, so durability isn't worth the cost.
            temporary_file.flush()
        temporary_path.replace(workspace / "index.json")
        temporary_path = None
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass


def _record_fetch_failure(
    index_entry: MutableMapping[str, object],
    content_path: Path,
    error: RemoteFetchError,
) -> None:
    """Record a completed retrieval failure and any retained partial data.

    Args:
        index_entry: Debugging entry for this request.
        content_path: Workspace file containing any saved data.
        error: Failure with the number of bytes received.
    """
    index_entry["body_bytes"] = error.bytes_received
    index_entry["stored_bytes"] = _stored_bytes(content_path)
    index_entry["status"] = "failed"
    index_entry["detail"] = str(error)


def _record_fatal_fetch(
    index_entry: MutableMapping[str, object],
    content_path: Path,
    error: BaseException,
) -> None:
    """Record interruption or unexpected retrieval failure before propagation.

    Args:
        index_entry: Debugging entry for this request.
        content_path: Workspace file containing any saved data.
        error: Interruption or unexpected exception.
    """
    index_entry["stored_bytes"] = _stored_bytes(content_path)
    if isinstance(error, KeyboardInterrupt):
        index_entry["status"] = "interrupted"
        index_entry["detail"] = "retrieval interrupted"
    else:
        index_entry["status"] = "failed"
        index_entry["detail"] = f"unexpected retrieval failure: {error}"


def _stored_bytes(content_path: Path) -> int:
    """Measure a retained file without obscuring a fetch failure.

    Args:
        content_path: Path of the complete or partial response.

    Returns:
        int: The stored byte count, or zero when the file cannot be inspected.
    """
    try:
        return content_path.stat().st_size
    except OSError:
        return 0


def build_remote(request: RemoteBuildRequest) -> RemoteBuildSummary:
    """Build one remote document and atomically replace its destination.

    Args:
        request: Entry URL, destination, traversal options and limits.

    Returns:
        RemoteBuildSummary: Published document bytes, page counts, warnings, reached limits and
            any retained workspace.

    Raises:
        RemoteBuildError: If validation, fetching, conversion, cleanup or publication fails.
        OSError: If the temporary workspace cannot be created.
    """
    limits = _validate_request(request)
    max_total_bytes = limits.max_total_bytes if request.mode in {"follow", "site"} else None
    workspace = Path(tempfile.mkdtemp(prefix="site2md_remote_"))
    entry_path = workspace / "page.html"
    index_pages: list[dict[str, object]] = [
        {
            "requested_url": request.entry_url,
            "html": entry_path.name,
            "status": "pending",
        }
    ]

    try:
        _write_debugging_index(workspace, index_pages)
        try:
            if request.use_browser:
                # Imported here so that a build without --browser never loads the browser module.
                from site2md.browser import fetch_with_browser

                page = fetch_with_browser(
                    request.entry_url,
                    max_page_size_mib=limits.max_page_size_mib,
                    content_path=entry_path,
                    wait_for=request.wait_for,
                    profile=request.browser_profile,
                )
            else:
                page = fetch_remote(
                    request.entry_url,
                    request.mode,
                    max_page_size_mib=limits.max_page_size_mib,
                    max_body_bytes=max_total_bytes,
                    content_path=entry_path,
                )
            # Both retrieval modes now have the requested and final URLs.
            check_not_intermediate_page(request.entry_url, page)
        except InvalidSelectorError as error:
            # Invalid selectors fail validation before any page request.
            index_pages[0].update(status="invalid", detail=str(error))
            _write_debugging_index(workspace, index_pages)
            raise RemoteBuildError(str(error), stage="validation") from error
        except BrowserCleanupError as error:
            index_pages[0].update(status="failed", detail=str(error))
            _write_debugging_index(workspace, index_pages)
            raise RemoteBuildError(str(error), stage="cleanup") from error
        except RemoteFetchError as error:
            _record_fetch_failure(index_pages[0], entry_path, error)
            _write_debugging_index(workspace, index_pages)
            raise RemoteBuildError(str(error), stage="fetch") from error
        except BaseException as error:
            _record_fatal_fetch(index_pages[0], entry_path, error)
            _write_debugging_index(workspace, index_pages)
            raise

        index_pages[0]["source_url"] = page.source_url
        index_pages[0]["body_bytes"] = page.body_bytes
        index_pages[0]["stored_bytes"] = len(page.content)
        index_pages[0]["status"] = "fetched"
        _write_debugging_index(workspace, index_pages)

        try:
            entry_fragment = _source_section_bytes(convert_remote_page_to_markdown(page))
            (workspace / "converted.md").write_bytes(entry_fragment)
            index_pages[0]["markdown"] = "converted.md"
            index_pages[0]["status"] = "converted"
            _write_debugging_index(workspace, index_pages)
        except Exception as error:
            raise RemoteBuildError(str(error), stage="conversion") from error

        fragments = [entry_fragment]
        fetched = 1
        skipped = 0
        failed = 0
        warnings: list[str] = []
        reached_limits: list[str] = []
        if request.mode in {"follow", "site"}:
            assert max_total_bytes is not None
            traversal = _traverse_children(
                request=request,
                entry_page=page,
                workspace=workspace,
                index_pages=index_pages,
                entry_fragment=entry_fragment,
                limits=limits,
            )
            fragments = traversal.fragments
            fetched = traversal.fetched
            skipped = traversal.skipped
            failed = traversal.failed
            warnings = traversal.warnings
            reached_limits = traversal.reached_limits

        document = b"".join(fragments)
        (workspace / "document.md").write_bytes(document)

        try:
            with stage_output(request.destination, document) as staged_destination:
                if not request.keep_temp:
                    try:
                        shutil.rmtree(workspace)
                    except OSError as error:
                        message = f"Could not remove temporary workspace: {error}"
                        raise RemoteBuildError(message, stage="cleanup") from error
                os.replace(staged_destination, request.destination)
        except OSError as error:
            raise RemoteBuildError(str(error), stage="destination") from error

        return RemoteBuildSummary(
            fetched=fetched,
            skipped=skipped,
            failed=failed,
            warnings=tuple(warnings),
            reached_limits=tuple(reached_limits),
            retained_workspace=workspace if request.keep_temp else None,
            document=document,
        )
    except BaseException as error:
        failure = _remote_build_failure(error)
        if request.keep_temp or (workspace.exists() and failure.stage == "cleanup"):
            failure.retained_workspace = workspace
        elif workspace.exists():
            try:
                shutil.rmtree(workspace)
            except OSError as cleanup_error:
                message = (
                    f"{failure} Additionally, could not remove temporary workspace: {cleanup_error}"
                )
                failure = RemoteBuildError(
                    message,
                    stage="cleanup",
                    retained_workspace=workspace,
                )
        if failure is error:
            raise
        raise failure from error
