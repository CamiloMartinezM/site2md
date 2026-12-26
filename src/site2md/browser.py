"""Read one page from an installed Chromium-based browser over the DevTools protocol on a pipe."""

from __future__ import annotations

import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import suppress
from email.message import Message
from pathlib import Path
from typing import BinaryIO

from site2md import downloader
from site2md._types import DevToolsMessage
from site2md.downloader import (
    BrowserCleanupError,
    InvalidSelectorError,
    RemoteFetchError,
    RemotePage,
    ResponseAccounting,
)

_FOLDER_PREFIX = "site2md_browser_"
VIRTUAL_TIME_BUDGET_MILLISECONDS = 10_000
BROWSER_SWITCHES = (
    "--headless",
    "--remote-debugging-pipe",
    "--no-first-run",
    "--no-default-browser-check",
    # Without it, Edge on Windows hands over to a second process and exits.
    "--edge-skip-compat-layer-relaunch",
    # Chrome 154 can upgrade HTTP and then fall back, which looks like an HTTPS downgrade.
    "--disable-features=HttpsUpgrades,HttpsFirstBalancedModeAutoEnable",
)
_READ_SIZE = 64 * 1024
# A wait on a queue isn't interrupted by Ctrl+C on Windows, so a wait is made in short turns.
_POLL_SECONDS = 0.25
_SELECTOR_POLL_SECONDS = 0.05
_CLOSE_SECONDS = 5
_REMOVE_ATTEMPTS = 20
_REASON_LENGTH = 300
# Capture the final URL, doctype and DOM after page scripts have run.
_READ_DOCUMENT = (
    "[document.location.href, (document.doctype ? "
    "'<!DOCTYPE ' + document.doctype.name + '>\\n' : '')"
    " + document.documentElement.outerHTML]"
)
_DOCUMENT_REQUESTS = [{"urlPattern": "*", "resourceType": "Document", "requestStage": "Request"}]
# Include requests outside page sessions, such as service worker scripts.
_HTTP_REQUESTS = [{"urlPattern": "http://*"}, {"urlPattern": "https://*"}]
# Workers outlive the page that started them, so closing the page doesn't end them.
_WORKER_TARGET_TYPES = ("service_worker", "shared_worker")
# A target that the page opens, such as a frame of another site, waits for site2md before it starts.
_AUTO_ATTACH = {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True}


class _PipeClosed(RuntimeError):
    """Report that the browser has closed its end of the pipe."""


class _ProtocolError(RuntimeError):
    """Report an error returned by a DevTools command."""


class _Process:
    """Manage the browser process and its children."""

    def __init__(self, pid: int, popen: subprocess.Popen[bytes] | None) -> None:
        """Track the browser and its platform-specific process handle.

        Args:
            pid: Process ID of the browser.
            popen: Process handle on Windows, or None on POSIX.
        """
        self._pid = pid
        # Only Windows starts the browser through subprocess. Elsewhere it is started by pid.
        self._popen = popen

    def wait(self, timeout: float) -> bool:
        """Wait for the browser to exit.

        Args:
            timeout: Maximum number of seconds to wait.

        Returns:
            bool: True if the browser exited within the timeout.
        """
        if sys.platform == "win32":
            assert self._popen is not None
            try:
                self._popen.wait(timeout)
            except subprocess.TimeoutExpired:
                return False
            return True
        end = time.monotonic() + timeout
        while True:
            try:
                finished, _ = os.waitpid(self._pid, os.WNOHANG)
            except ChildProcessError:
                return True
            if finished:
                return True
            if time.monotonic() >= end:
                return False
            time.sleep(0.01)

    def kill(self) -> None:
        """End the process and its children at once."""
        if sys.platform == "win32":
            assert self._popen is not None
            # The browser's other processes exit when this one does.
            self._popen.kill()
            return
        # The browser leads its own process group, which holds its children as well.
        with suppress(ProcessLookupError):
            os.killpg(self._pid, signal.SIGKILL)


class _Browser:
    """Exchange DevTools messages with a running browser over two pipes."""

    def __init__(self, program: str, folder: Path, profile: Path) -> None:
        """Start the browser with a log and a pair of DevTools pipes.

        Args:
            program: Browser executable to launch.
            folder: Temporary location for the browser log and scratch files.
            profile: Browser profile directory.
        """
        self._log_path = folder / "browser.log"
        commands_read, self._commands = os.pipe()
        self._answers, answers_write = os.pipe()
        try:
            # Keep browser scratch files in the folder removed after the build.
            temp_folder = folder / "tmp"
            temp_folder.mkdir()
            with self._log_path.open("wb") as log:
                self._process = _start(
                    program,
                    profile,
                    log,
                    commands_read,
                    answers_write,
                    _browser_environment(temp_folder),
                )
        except OSError as error:
            os.close(self._commands)
            os.close(self._answers)
            raise RemoteFetchError(f"Could not start the browser {program}: {error}") from error
        finally:
            # The browser holds the other ends now. Without this, its exit would never end a read.
            os.close(commands_read)
            os.close(answers_write)
        self._messages: queue.Queue[bytes | None] = queue.Queue()
        # A locked profile can stop the browser before its first reply.
        self.has_answered = False
        self._reader = threading.Thread(target=self._read_answers, daemon=True)
        self._reader.start()

    def _read_answers(self) -> None:
        """Queue each NUL-terminated message from the browser."""
        buffer = bytearray()
        try:
            while chunk := os.read(self._answers, _READ_SIZE):
                buffer += chunk
                while (end := buffer.find(0)) >= 0:
                    self._messages.put(bytes(buffer[:end]))
                    del buffer[: end + 1]
        except OSError:
            pass
        # A read can't time out, so the end of the pipe is how a stopped browser is noticed.
        self._messages.put(None)

    def send(self, message: DevToolsMessage) -> None:
        """Send a command over the DevTools pipe.

        Args:
            message: Command and parameters to serialize.

        Raises:
            _PipeClosed: If the browser no longer accepts commands.
        """
        try:
            os.write(self._commands, json.dumps(message).encode("utf-8") + b"\0")
        except OSError as error:
            raise _PipeClosed from error

    def receive(self, deadline: float) -> DevToolsMessage:
        """Wait for the next browser message.

        Args:
            deadline: Absolute deadline on the monotonic clock.

        Returns:
            DevToolsMessage: The next decoded event or command reply.

        Raises:
            TimeoutError: If the deadline expires before the browser responds.
            _PipeClosed: If the browser closes its output pipe.
        """
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            try:
                raw = self._messages.get(timeout=min(remaining, _POLL_SECONDS))
            except queue.Empty:
                continue
            if raw is None:
                raise _PipeClosed
            message: DevToolsMessage = json.loads(raw)
            self.has_answered = True
            return message

    def stopped_reason(self) -> str:
        """Find a short explanation for an unexpected browser exit.

        Returns:
            str: The first fatal or nonempty log line, or an empty string if none exists.
        """
        lines = [
            line.strip()
            for line in self._log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            if line.strip()
        ]
        fatal = [line for line in lines if "FATAL" in line]
        return (fatal or lines or [""])[0][:_REASON_LENGTH]

    def close(self) -> None:
        """Request a graceful shutdown and stop the process if it does not exit."""
        with suppress(_PipeClosed):
            self.send({"id": 0, "method": "Browser.close"})
        # Closing the command pipe signals the browser to exit.
        os.close(self._commands)
        if not self._process.wait(_CLOSE_SECONDS):
            self._process.kill()
            self._process.wait(_CLOSE_SECONDS)
        self._reader.join(_CLOSE_SECONDS)
        if not self._reader.is_alive():
            os.close(self._answers)


class _Page:
    """Coordinate commands and network events for one browser page."""

    def __init__(self, browser: _Browser, *, deadline: float) -> None:
        """Initialize navigation and event tracking for one page.

        Args:
            browser: Running browser that owns the page.
            deadline: Absolute deadline on the monotonic clock.
        """
        self.browser = browser
        self.deadline = deadline
        # The last response that the browser gave for the page's own document.
        self.document_response: DevToolsMessage | None = None
        # Stop the build as soon as a browser event reveals a failure.
        self.failure: RemoteFetchError | None = None
        self.is_time_up = False
        self.is_loading = False
        # Check each document only once, after its request finishes.
        self._finished_request_ids: set[str] = set()
        self._checked_request_id = ""
        self._next_id = 0
        self._target_id = ""
        self._session = ""
        # The sessions of the page and of the targets that it opened, by their ids.
        self._sessions: set[str] = set()
        self._user_agent = ""
        self._main_frame = ""
        # Track each document request URL so redirects can be checked.
        self._document_request_urls: dict[str, str] = {}
        # Use network IDs to distinguish page failures from frame failures.
        self._document_network_ids: set[str] = set()

    def attach(self) -> None:
        """Attach to the page, set the User-Agent, block downloads and track redirects."""
        targets = self.call("Target.getTargets", in_page=False)["targetInfos"]
        pages = [target["targetId"] for target in targets if target["type"] == "page"]
        target_id = (
            pages[0]
            if pages
            else self.call("Target.createTarget", in_page=False, url="about:blank")["targetId"]
        )
        # A flat session carries a session id on every command to the page, as the protocol advises.
        self._target_id = target_id
        self._session = self.call(
            "Target.attachToTarget", in_page=False, targetId=target_id, flatten=True
        )["sessionId"]
        self._sessions.add(self._session)
        self.call("Browser.setDownloadBehavior", in_page=False, behavior="deny")
        self.call("Page.enable")
        self.call("Network.enable")
        self._main_frame = self.call("Page.getFrameTree")["frameTree"]["frame"]["id"]
        agent = self.call("Browser.getVersion", in_page=False)["userAgent"]
        self._user_agent = f"{agent} {downloader.USER_AGENT}"
        self.call("Network.setUserAgentOverride", userAgent=self._user_agent)
        # Apply the override to each new target because it only covers one target.
        self.call("Target.setAutoAttach", **_AUTO_ATTACH)
        # Pause document requests to reject HTTPS downgrades before sending them.
        self.call("Fetch.enable", patterns=_DOCUMENT_REQUESTS)
        # Browser-level requests can bypass the page's User-Agent override.
        self.call("Fetch.enable", in_page=False, patterns=_HTTP_REQUESTS)

    def close(self) -> None:
        """Close the page and its workers before releasing their User-Agent settings."""
        if not self._session:
            return
        deadline = time.monotonic() + _CLOSE_SECONDS
        # Stop requests before closing sessions so none use the browser's own User-Agent.
        with suppress(_PipeClosed, TimeoutError):
            targets = self._wait_for_answer(
                self._send("Target.getTargets", {}, session=None), deadline
            )
            workers = [
                target["targetId"]
                for target in targets.get("result", {}).get("targetInfos", [])
                if target["type"] in _WORKER_TARGET_TYPES
            ]
            for target_id in workers:
                self._wait_for_answer(
                    self._send("Target.closeTarget", {"targetId": target_id}, session=None),
                    deadline,
                )
            self._send("Target.closeTarget", {"targetId": self._target_id}, session=None)
            while self._session in self._sessions:
                self._handle(self.browser.receive(deadline))

    def call(self, method: str, *, in_page: bool = True, **parameters: object) -> DevToolsMessage:
        """Process incoming events while waiting for a command to complete.

        Args:
            method: DevTools method name.
            in_page: Target the page session instead of the browser.
            **parameters: Arguments sent to the DevTools method.

        Returns:
            DevToolsMessage: The result object returned by the browser.

        Raises:
            _ProtocolError: If the browser reports a command error.
            TimeoutError: If the page deadline expires.
        """
        sent = self._send(method, parameters, session=self._session if in_page else None)
        while True:
            message = self._receive()
            if message.get("id") == sent:
                if "error" in message:
                    raise _ProtocolError(f"{method}: {message['error'].get('message')}")
                result: DevToolsMessage = message.get("result", {})
                return result

    def wait_until_time_is_up(self) -> None:
        """Wait for the virtual time budget to expire, resetting it on navigation."""
        while True:
            # The page's timers run fast, and its clock stands still while a request is under way.
            self.is_time_up = False
            granted_to = self.document_response
            self.call(
                "Emulation.setVirtualTimePolicy",
                policy="pauseIfNetworkFetchesPending",
                budget=VIRTUAL_TIME_BUDGET_MILLISECONDS,
            )
            while not self.is_time_up:
                self._receive()
            # A new document in another process starts with its virtual clock stopped.
            if not self.is_loading and self.document_response is granted_to:
                return

    def check_selector(self, selector: str) -> None:
        """Ask the browser to validate a selector before navigation.

        Args:
            selector: CSS selector supplied with --wait-for.

        Raises:
            InvalidSelectorError: If the browser rejects the selector.
        """
        result = self.call("Runtime.evaluate", expression=_match_expression(selector))
        if "exceptionDetails" in result:
            raise InvalidSelectorError(f"Invalid wait-for selector: '{selector}'")

    def wait_for_element(self, selector: str) -> None:
        """Wait in real time until a page element matches the selector.

        Args:
            selector: CSS selector supplied with --wait-for.

        Raises:
            RemoteFetchError: If no element matches before the deadline.
        """
        expression = _match_expression(selector)
        try:
            while not self.call("Runtime.evaluate", expression=expression, returnByValue=True)[
                "result"
            ].get("value"):
                if time.monotonic() >= self.deadline:
                    raise TimeoutError
                self._listen(_SELECTOR_POLL_SECONDS)
        except TimeoutError:
            seconds = downloader.REQUEST_TIMEOUT_SECONDS
            raise RemoteFetchError(
                f"No element matched the --wait-for selector '{selector}' within {seconds} seconds."
            ) from None

    def check_document(self, *, accounting: ResponseAccounting) -> None:
        """Apply the standard response checks to the current document.

        Args:
            accounting: Byte limits for the page response.

        Raises:
            RemoteFetchError: If the browser reports no usable HTML response.
        """
        if self.document_response is None:
            raise downloader.unavailable_response("the browser reported no response.")
        while self.document_response["requestId"] not in self._finished_request_ids:
            self._receive()
        document = self.document_response
        if document["requestId"] == self._checked_request_id:
            return
        response = document["response"]
        headers = _response_headers(response)
        downloader.check_final_response(response["status"], headers)
        accounting.check_declared_size(headers)
        try:
            body = self.call("Network.getResponseBody", requestId=document["requestId"])["body"]
        except _ProtocolError:
            # A discarded response body gives no evidence that it was empty.
            body = None
        if body is not None:
            downloader.check_has_content(len(body))
        self._checked_request_id = document["requestId"]

    def navigation_failure(self, navigation: DevToolsMessage) -> RemoteFetchError:
        """Translate a failed navigation into a page retrieval error.

        Args:
            navigation: Response to the DevTools navigation command.

        Returns:
            RemoteFetchError: The download refusal or browser-reported failure.
        """
        if navigation.get("isDownload"):
            return RemoteFetchError(
                "Final response is a download, which the browser refuses, not a page."
            )
        return downloader.unavailable_response(navigation["errorText"])

    def _listen(self, seconds: float) -> None:
        """Handle browser events during a short wait so requests can proceed.

        Args:
            seconds: Number of seconds to listen, bounded by the page deadline.
        """
        end = min(time.monotonic() + seconds, self.deadline)
        with suppress(TimeoutError):
            while True:
                self._receive(end)

    def _receive(self, deadline: float | None = None) -> DevToolsMessage:
        """Process the next event and surface any page failure.

        Args:
            deadline: Explicit monotonic deadline, or None to use the page deadline.

        Returns:
            DevToolsMessage: The message after updating page state.

        Raises:
            RemoteFetchError: If the page reports a retrieval failure.
            TimeoutError: If no message arrives before the deadline.
        """
        message = self.browser.receive(self.deadline if deadline is None else deadline)
        self._handle(message)
        if self.failure is not None:
            raise self.failure
        return message

    def _send(self, method: str, parameters: DevToolsMessage, *, session: str | None) -> int:
        """Send a command without waiting for the reply.

        Args:
            method: DevTools method name.
            parameters: Method arguments.
            session: Target session ID, or None to address the browser.

        Returns:
            int: Command ID used to associate the reply with this request.
        """
        self._next_id += 1
        message: DevToolsMessage = {"id": self._next_id, "method": method, "params": parameters}
        if session is not None:
            message["sessionId"] = session
        self.browser.send(message)
        return self._next_id

    def _wait_for_answer(self, sent: int, deadline: float) -> DevToolsMessage:
        """Handle intervening events without propagating a pending page failure.

        Args:
            sent: Command ID whose reply is expected.
            deadline: Absolute deadline on the monotonic clock.

        Returns:
            DevToolsMessage: The entire reply with the matching command ID.

        Raises:
            TimeoutError: If the deadline expires before the browser responds.
            _PipeClosed: If the browser closes its output pipe.
        """
        while (message := self.browser.receive(deadline)).get("id") != sent:
            self._handle(message)
        return message

    def _handle(self, message: DevToolsMessage) -> None:
        """Update page state for a relevant DevTools event.

        Args:
            message: Incoming event or command reply.
        """
        method = message.get("method")
        parameters = message.get("params", {})
        if method == "Page.javascriptDialogOpening":
            # A dialog stops the page, and every command to it, until it is answered.
            self._send("Page.handleJavaScriptDialog", {"accept": False}, session=self._session)
        elif method == "Fetch.requestPaused" and "sessionId" not in message:
            self._give_user_agent(parameters)
        elif method == "Fetch.requestPaused":
            self._answer_request(parameters)
        elif method == "Target.detachedFromTarget":
            self._sessions.discard(parameters["sessionId"])
        elif method == "Target.attachedToTarget" and message.get("sessionId") in self._sessions:
            self._set_up_target(parameters["sessionId"])
        elif (
            method == "Network.responseReceived"
            and parameters.get("type") == "Document"
            and parameters.get("frameId") == self._main_frame
        ):
            self.document_response = parameters
        elif method == "Network.loadingFinished":
            self._finished_request_ids.add(parameters["requestId"])
        elif (
            method == "Network.loadingFailed"
            and parameters.get("requestId") in self._document_network_ids
        ):
            # A navigation that another one replaces is cancelled, and is not a failure.
            if not parameters.get("canceled") and self.failure is None:
                self.failure = downloader.unavailable_response(parameters["errorText"])
        elif method in ("Page.frameStartedLoading", "Page.frameStoppedLoading") and (
            parameters.get("frameId") == self._main_frame
        ):
            self.is_loading = method == "Page.frameStartedLoading"
        elif method == "Emulation.virtualTimeBudgetExpired":
            self.is_time_up = True

    def _answer_request(self, parameters: DevToolsMessage) -> None:
        """Allow a document request unless it downgrades HTTPS to HTTP.

        Args:
            parameters: Paused request details from the browser.
        """
        request_id = parameters["requestId"]
        url = parameters["request"]["url"]
        if parameters.get("frameId") == self._main_frame:
            self._document_network_ids.add(parameters.get("networkId", ""))
            earlier = self._document_request_urls.get(parameters.get("redirectedRequestId", ""))
            if earlier is None and self.document_response is not None:
                # Without a redirect, the current page initiated this request.
                earlier = self.document_response["response"]["url"]
            self._document_request_urls[request_id] = url
            try:
                if earlier is not None:
                    downloader.check_no_downgrade(earlier, url)
            except RemoteFetchError as error:
                self.failure = error
                self._send(
                    "Fetch.failRequest",
                    {"requestId": request_id, "errorReason": "BlockedByClient"},
                    session=self._session,
                )
                return
        self._send("Fetch.continueRequest", {"requestId": request_id}, session=self._session)

    def _give_user_agent(self, parameters: DevToolsMessage) -> None:
        """Continue a browser request with the page's User-Agent.

        Args:
            parameters: Paused request details from the browser.
        """
        headers = parameters["request"]["headers"]
        command: DevToolsMessage = {"requestId": parameters["requestId"]}
        if headers.get("User-Agent") != self._user_agent:
            # The headers that come with the command replace all of the request's.
            kept = [
                {"name": name, "value": value}
                for name, value in headers.items()
                if name.lower() != "user-agent"
            ]
            command["headers"] = [*kept, {"name": "User-Agent", "value": self._user_agent}]
        self._send("Fetch.continueRequest", command, session=None)

    def _set_up_target(self, session: str) -> None:
        """Apply the page's User-Agent and attachment rules before resuming a target.

        Args:
            session: DevTools session ID of the new target.
        """
        self._sessions.add(session)
        self._send("Network.setUserAgentOverride", {"userAgent": self._user_agent}, session=session)
        self._send("Target.setAutoAttach", _AUTO_ATTACH, session=session)
        self._send("Runtime.runIfWaitingForDebugger", {}, session=session)


def _match_expression(selector: str) -> str:
    """Build a browser expression to check for a matching element.

    Args:
        selector: CSS selector supplied with --wait-for.

    Returns:
        str: JavaScript that tests the quoted selector against the current document.
    """
    return f"document.querySelector({json.dumps(selector)}) !== null"


def _app_paths(name: str) -> Iterator[str]:
    """Look up browser executables in the Windows registry.

    Args:
        name: Executable name under the App Paths key.

    Returns:
        Iterator[str]: Registered paths from both registry views, system entries first.
    """
    if sys.platform != "win32":
        return
    # Imported here because the module exists only on Windows.
    import winreg

    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for software in ("SOFTWARE", r"SOFTWARE\WOW6432Node"):
            key_name = rf"{software}\Microsoft\Windows\CurrentVersion\App Paths\{name}"
            try:
                with winreg.OpenKey(hive, key_name) as key:
                    yield str(winreg.QueryValueEx(key, "")[0])
            except OSError:
                continue


def _candidates() -> Iterator[str | None]:
    """Locate possible browser installations for this platform.

    Returns:
        Iterator[str | None]: Chrome, Edge and Chromium paths in preference order, with None for
            missing commands.
    """
    if sys.platform == "win32":
        yield from _app_paths("chrome.exe")
        yield from _app_paths("msedge.exe")
        # Chromium shares Chrome's registry key, so check its installation path.
        yield str(
            Path(os.environ.get("LOCALAPPDATA", "")) / "Chromium" / "Application" / "chrome.exe"
        )
    elif sys.platform == "darwin":
        yield "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        yield "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"
        yield "/Applications/Chromium.app/Contents/MacOS/Chromium"
    else:
        # Prefer browser executables because launchers on PATH redirect standard streams.
        yield "/opt/google/chrome/chrome"
        yield from map(shutil.which, ("google-chrome-stable", "google-chrome"))
        yield "/opt/microsoft/msedge/msedge"
        yield from map(shutil.which, ("microsoft-edge-stable", "microsoft-edge"))
    yield from map(shutil.which, ("chromium", "chromium-browser"))


def _browser_environment(temp_folder: Path) -> dict[str, str]:
    """Prepare temporary paths and restore the browser's own library search path.

    Args:
        temp_folder: Folder for temporary files created by the browser.

    Returns:
        dict[str, str]: A copy of the environment suitable for launching the browser.
    """
    environment = dict(os.environ)
    environment.update(TMPDIR=str(temp_folder), TMP=str(temp_folder), TEMP=str(temp_folder))
    if getattr(sys, "frozen", False):
        # Undo PyInstaller's path override so the browser loads its own libraries.
        original = environment.pop("LD_LIBRARY_PATH_ORIG", None)
        if original is None:
            environment.pop("LD_LIBRARY_PATH", None)
        else:
            environment["LD_LIBRARY_PATH"] = original
    return environment


def _start(
    program: str,
    profile: Path,
    log: BinaryIO,
    commands_read: int,
    answers_write: int,
    environment: Mapping[str, str],
) -> _Process:
    """Launch the browser with separate DevTools command and response pipes.

    Args:
        program: Path of the executable.
        profile: User data directory.
        log: Destination for the browser's standard error.
        commands_read: Read end of the command pipe.
        answers_write: Write end of the response pipe.
        environment: Environment variables for the child process.

    Returns:
        _Process: The running process with platform-specific shutdown support.

    Raises:
        OSError: If pipe setup or process creation fails.
    """
    arguments = [program, *BROWSER_SWITCHES, f"--user-data-dir={profile}"]
    if sys.platform == "win32":
        # Imported here because the module exists only on Windows.
        import msvcrt

        handles = [msvcrt.get_osfhandle(commands_read), msvcrt.get_osfhandle(answers_write)]
        for handle in handles:
            os.set_handle_inheritable(handle, True)
        # Only these two handles reach the browser, and it is told which they are.
        popen = subprocess.Popen(
            [*arguments, f"--remote-debugging-io-pipes={handles[0]},{handles[1]}", "about:blank"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=log,
            env=environment,
            startupinfo=subprocess.STARTUPINFO(lpAttributeList={"handle_list": handles}),
        )
        return _Process(popen.pid, popen)
    # Imported here because the module exists only on Unix.
    import fcntl

    # Copy the pipe ends first in case they already occupy descriptors 3 or 4.
    commands_child = fcntl.fcntl(commands_read, fcntl.F_DUPFD_CLOEXEC, 10)
    answers_child = fcntl.fcntl(answers_write, fcntl.F_DUPFD_CLOEXEC, 10)
    try:
        pid = os.posix_spawn(
            program,
            [*arguments, "about:blank"],
            environment,
            file_actions=[
                (os.POSIX_SPAWN_OPEN, 0, os.devnull, os.O_RDONLY, 0),
                (os.POSIX_SPAWN_OPEN, 1, os.devnull, os.O_WRONLY, 0),
                (os.POSIX_SPAWN_DUP2, log.fileno(), 2),
                (os.POSIX_SPAWN_DUP2, commands_child, 3),
                (os.POSIX_SPAWN_DUP2, answers_child, 4),
            ],
            setpgroup=0,
        )
    finally:
        os.close(commands_child)
        os.close(answers_child)
    return _Process(pid, None)


def _response_headers(response: DevToolsMessage) -> Message[str, str]:
    """Collect the headers used by the shared HTML response checks.

    Args:
        response: Response object from the DevTools network event.

    Returns:
        Message[str, str]: Content-Type and Content-Length when present.
    """
    headers = Message()
    for name, value in response.get("headers", {}).items():
        if name.lower() in ("content-type", "content-length"):
            headers[name] = value
    return headers


def _read_page(
    browser: _Browser,
    url: str,
    *,
    accounting: ResponseAccounting,
    deadline: float,
    wait_for: str | None,
) -> tuple[str, str]:
    """Navigate and collect the document after the page's scripts have run.

    Args:
        browser: Running browser to use.
        url: Requested page address.
        accounting: Response limits to apply to the page.
        deadline: Absolute deadline on the monotonic clock.
        wait_for: Element selector to wait for, or None to use virtual time.

    Returns:
        tuple[str, str]: The final URL and rendered HTML.

    Raises:
        InvalidSelectorError: If the browser rejects the selector.
        RemoteFetchError: If navigation or document validation fails.
        TimeoutError: If browser operations exceed the deadline.
    """
    page = _Page(browser, deadline=deadline)
    try:
        page.attach()
        if wait_for is not None:
            # Validate the selector on the blank page before sending a request.
            page.check_selector(wait_for)
        navigation = page.call("Page.navigate", url=url)
        if navigation.get("errorText"):
            raise page.navigation_failure(navigation)
        page.check_document(accounting=accounting)
        if wait_for is None:
            page.wait_until_time_is_up()
        else:
            page.wait_for_element(wait_for)
        # The page may have moved on, and its last document has to pass as well.
        page.check_document(accounting=accounting)
        result = page.call("Runtime.evaluate", expression=_READ_DOCUMENT, returnByValue=True)
        if "exceptionDetails" in result:
            raise downloader.unavailable_response("the page could not be read.")
        final_url, markup = result["result"]["value"]
        return final_url, markup
    finally:
        page.close()


def _remove_folder(folder: Path) -> None:
    """Delete the temporary folder after the browser releases its files.

    Args:
        folder: The temporary directory created for this browser run.

    Raises:
        BrowserCleanupError: If the directory still cannot be removed after retrying.
    """
    for attempt in range(_REMOVE_ATTEMPTS):
        try:
            shutil.rmtree(folder)
        except FileNotFoundError:
            return
        except OSError as error:
            if attempt == _REMOVE_ATTEMPTS - 1:
                raise BrowserCleanupError(
                    f"Could not remove the browser's temporary folder '{folder}': {error}"
                ) from error
            time.sleep(0.1)
        else:
            return


def find_browser() -> str:
    """Locate the configured browser or an installed Chromium-based browser.

    Returns:
        str: The executable selected by SITE2MD_BROWSER or the first available Chrome, Edge or
            Chromium.

    Raises:
        RemoteFetchError: If the configured program is invalid or no browser is available.
    """
    configured = os.environ.get("SITE2MD_BROWSER")
    if configured:
        program = shutil.which(configured)
        if program is None:
            raise RemoteFetchError(f"SITE2MD_BROWSER names '{configured}', which is not a program.")
        return program
    for candidate in _candidates():
        if candidate and Path(candidate).is_file():
            return candidate
    raise RemoteFetchError(
        "No Chrome, Edge or Chromium found. "
        "Set SITE2MD_BROWSER to the path of a Chromium-based browser."
    )


def fetch_with_browser(
    url: str,
    *,
    max_page_size_mib: int,
    content_path: Path,
    wait_for: str | None = None,
    profile: Path | None = None,
) -> RemotePage:
    """Fetch rendered HTML through an installed browser.

    Args:
        url: HTTP or HTTPS page to open.
        max_page_size_mib: Maximum document size in mebibytes.
        content_path: Workspace file for the rendered HTML.
        wait_for: Optional CSS selector to wait for before reading the page.
        profile: Existing profile to preserve, or None to use a disposable profile.

    Returns:
        RemotePage: The rendered UTF-8 page and its final URL.

    Raises:
        InvalidSelectorError: If the browser rejects the requested selector.
        RemoteFetchError: If the page cannot be retrieved within the fetch limits.
        BrowserCleanupError: If cleanup fails after a successful fetch.
        OSError: If creating the workspace or saving the page fails.
    """
    program = find_browser()
    accounting = ResponseAccounting(max_page_size_mib * downloader.BYTES_PER_MIB, None)
    folder = Path(tempfile.mkdtemp(prefix=_FOLDER_PREFIX))
    try:
        deadline = time.monotonic() + downloader.REQUEST_TIMEOUT_SECONDS
        browser = _Browser(program, folder, profile.resolve() if profile else folder / "profile")
        try:
            final_url, markup = _read_page(
                browser, url, accounting=accounting, deadline=deadline, wait_for=wait_for
            )
        except TimeoutError:
            raise downloader.unavailable_response("timed out") from None
        except _PipeClosed:
            reason = browser.stopped_reason()
            message = "The browser stopped before the page was read"
            if profile is not None and not browser.has_answered:
                # Each browser reports profile locks differently.
                message += (
                    f"{f': {reason}' if reason else ''}. "
                    f"Another browser may have the folder '{profile}' open."
                )
            else:
                message += f": {reason}" if reason else "."
            raise RemoteFetchError(message) from None
        except _ProtocolError as error:
            raise downloader.unavailable_response(error) from error
        finally:
            browser.close()
    except BaseException:
        # Preserve the original failure if removing the folder also fails.
        with suppress(BrowserCleanupError):
            _remove_folder(folder)
        raise
    _remove_folder(folder)

    content = markup.encode("utf-8")
    accounting.check_whole_response(len(content))
    content_path.write_bytes(content)
    # The page comes out of the browser as text, so it is UTF-8 whatever its <meta charset> says.
    return RemotePage(
        content_path=content_path,
        source_url=final_url,
        encoding="utf-8",
        body_bytes=len(content),
        content=content,
    )
