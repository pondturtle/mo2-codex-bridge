"""Public file metadata via the official Nexus GraphQL API."""
from contextlib import contextmanager
from email.utils import format_datetime, parsedate_to_datetime
from functools import lru_cache
from hashlib import sha256
import http.client
import json
import math
import os
from pathlib import Path
import re
import socket
import stat
from threading import Condition, Lock, Thread
from time import monotonic, time
from weakref import WeakValueDictionary

from .common import VERSION, atomic_write, contained_path
from .nexus_links import _game_text, _id


_HOST = "api.nexusmods.com"
_PATH = "/v2/graphql"
_MAX_BYTES = 2 * 1024 * 1024
_MAX_ROWS = 5000
_TIMEOUT = 12
_NUMERIC_TEXT = re.compile(r"[0-9]{1,19}")
_BACKOFF_STATUSES = {429, 503}
_COOLDOWN_FILE = "nexus-public-cooldown.json"
_COOLDOWN_SCOPE = f"https://{_HOST}{_PATH}"

# https://graphql.nexusmods.com/#query-game
_GAME_QUERY = """
query BridgeGame($domain: String!) {
  game(domainName: $domain) { id domainName }
}
"""
# https://graphql.nexusmods.com/#query-modFiles
# No URL, description, viewer, or account fields are requested.
_FILES_QUERY = """
query BridgeFiles($gameId: ID!, $modId: ID!) {
  mod(gameId: $gameId, modId: $modId) {
    modId adultContent directDownloadEnabled game { id domainName }
  }
  modFiles(gameId: $gameId, modId: $modId) {
    modId game { id domainName } fileId name version category categoryId
    primary sizeInBytes date
  }
}
"""


class PublicCatalogError(ValueError):
    """The requested public Nexus catalog could not be verified."""


class PublicCatalogBackoff(PublicCatalogError):
    """Nexus returned a valid wait for a later request."""

    def __init__(self, retry_after_seconds):
        if type(retry_after_seconds) is not int or retry_after_seconds < 0:
            raise ValueError("Invalid Nexus catalog wait")
        self.retry_after_seconds = retry_after_seconds
        super().__init__("Nexus asked the bridge to wait before requesting its public file catalog again")


class _CooldownChanged(ValueError):
    """The active record was replaced while being examined or updated."""


# The bridge runs on Windows. The in-process lock also supports portable
# fixture runs without emulating the Windows kernel API.
_PORTABLE_LOCKS = WeakValueDictionary()
_PORTABLE_LOCKS_GUARD = Lock()


@lru_cache(maxsize=1)
def _mutex_api():
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexExW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    kernel.CreateMutexExW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    for function in (kernel.ReleaseMutex, kernel.CloseHandle):
        function.argtypes = [wintypes.HANDLE]
        function.restype = wintypes.BOOL
    return kernel


def _check_cancelled(cancelled):
    if cancelled is not None and cancelled():
        raise PublicCatalogError("The local Nexus catalog request was canceled")


def _next_wait(deadline, cancelled):
    _check_cancelled(cancelled)
    return min(0.1, max(0, deadline - monotonic()))


@contextmanager
def _catalog_dispatch(name, timeout, cancelled=None):
    deadline = monotonic() + timeout
    if os.name != "nt":
        with _PORTABLE_LOCKS_GUARD:
            lock = _PORTABLE_LOCKS.get(name)
            if lock is None:
                _PORTABLE_LOCKS[name] = lock = Lock()
        while True:
            wait = _next_wait(deadline, cancelled)
            acquired = lock.acquire(timeout=wait)
            if acquired or not wait:
                break
        try:
            yield acquired
        finally:
            if acquired:
                lock.release()
        return

    kernel = _mutex_api()
    # Request only SYNCHRONIZE and MUTEX_MODIFY_STATE. The name is scoped
    # to the resolved bridge data directory, including across Windows sessions.
    handle = kernel.CreateMutexExW(None, name, 0, 0x00100001)
    if not handle:
        raise OSError("Nexus catalog dispatch mutex is unavailable")
    acquired = False
    try:
        while True:
            wait = _next_wait(deadline, cancelled)
            status = kernel.WaitForSingleObject(handle, math.ceil(wait * 1000))
            if status in {0, 0x80}:  # Normal or abandoned ownership. Recheck disk either way.
                acquired = True
                break
            if status != 0x102:
                raise OSError("Nexus catalog dispatch mutex wait failed")
            if not wait:
                break
        yield acquired
    finally:
        if acquired:
            kernel.ReleaseMutex(handle)
        kernel.CloseHandle(handle)


class PublicCatalogCooldown:
    """Track Retry-After for this bridge data directory and its fixed public API."""

    def __init__(self, data, *, clock=monotonic, wall_clock=time):
        self.data = Path(os.path.abspath(data))
        self._clock = clock
        self._wall_clock = wall_clock
        identifier = sha256(os.path.normcase(str(self.data)).encode("utf-8", "surrogatepass")).hexdigest()
        self._dispatch_name = "Global\\MO2-Codex-PublicCatalog-" + identifier
        self._wait = (0, 0)
        self._stored = None
        self._reanchor = False
        self._persist_failed = False
        self._persist_retry = False
        # Keep clock-reset recovery across successive reopens. Startup must
        # never wait behind another instance's public request.
        try:
            with _catalog_dispatch(self._dispatch_name, 0) as acquired:
                if acquired:
                    self._refresh()
                    if self._reanchor:
                        self._save_wait()
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            pass  # The worker will verify the current record before dispatch.

    def _path(self):
        for directory in reversed((self.data, *self.data.parents)):
            try:
                info = directory.lstat()
            except FileNotFoundError:
                break
            if (not stat.S_ISDIR(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise ValueError("Linked Nexus cooldown directory refused")
        return contained_path(self.data, _COOLDOWN_FILE)

    @staticmethod
    def _valid_leaf(info):
        return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= 512
                and not (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))

    def _read(self):
        path = self._path()
        try:
            expected = path.lstat()
        except FileNotFoundError:
            return None
        if not self._valid_leaf(expected):
            raise ValueError("Invalid Nexus cooldown file")
        try:
            with path.open("rb") as stream:
                info = os.fstat(stream.fileno())
                if (not os.path.samestat(expected, info) or not self._valid_leaf(info)
                        or info.st_size != expected.st_size or info.st_mtime_ns != expected.st_mtime_ns):
                    raise _CooldownChanged("Nexus cooldown file changed while opening it")
                raw = stream.read(513)
        except FileNotFoundError as error:
            raise _CooldownChanged("Nexus cooldown file disappeared during observation") from error
        latest = path.lstat()
        if (len(raw) != expected.st_size or not os.path.samestat(expected, latest)
                or not self._valid_leaf(latest) or latest.st_size != expected.st_size
                or latest.st_mtime_ns != expected.st_mtime_ns):
            raise _CooldownChanged("Nexus cooldown file changed during observation")
        return raw

    def _refresh(self):
        try:
            raw = self._read()
        except _CooldownChanged:
            raw = self._read()
        if raw == self._stored:
            return
        if raw is None:
            raise ValueError("The previously observed Nexus cooldown record is missing")
        record = json.loads(raw, object_pairs_hook=_object, parse_constant=_nonfinite)
        if (len(raw) > 512 or not isinstance(record, dict)
                or set(record) != {"scope", "wall", "monotonic", "seconds"}
                or record["scope"] != _COOLDOWN_SCOPE
                or type(record["seconds"]) is not int or not 0 < record["seconds"] < 10**19
                or any(type(record[key]) not in {int, float} or not 0 <= record[key] < 10**19
                       for key in ("wall", "monotonic"))):
            raise ValueError("Invalid Nexus cooldown record")
        now, wall = self._clock(), self._wall_clock()
        # Count only elapsed time corroborated by both clocks. Clock resets
        # can lengthen the cooldown but cannot erase a known wait.
        mono_elapsed, wall_elapsed = now - record["monotonic"], wall - record["wall"]
        elapsed = max(0, min(mono_elapsed, wall_elapsed))
        remaining = max(0, record["seconds"] - math.floor(elapsed))
        if remaining > self._remaining(now):
            self._wait = (now, remaining)
        self._stored = raw
        self._reanchor = remaining > 0 and min(mono_elapsed, wall_elapsed) < 0

    def _persist(self, now, wall, seconds):
        def current():
            if self._read() != self._stored:
                raise _CooldownChanged("Nexus cooldown record changed during update")

        path = self._path()
        record = {"scope": _COOLDOWN_SCOPE, "wall": wall, "monotonic": now, "seconds": seconds}
        encoded = json.dumps(record, allow_nan=False, separators=(",", ":")).encode("utf-8")
        atomic_write(path, encoded, before_replace=current)
        self._stored = encoded
        self._reanchor = False
        self._persist_retry = False

    def _remaining(self, now):
        started, seconds = self._wait
        return max(0, seconds - math.floor(max(0, now - started)))

    def _save_wait(self):
        now = self._clock()
        seconds = self._remaining(now)
        if seconds:
            self._persist(now, self._wall_clock(), seconds)
        else:
            self._persist_retry = False

    def remaining(self, now=None):
        # The GUI can use cached evidence while a worker has the dispatch
        # lock. It never waits for a web request or persists a record here.
        try:
            with _catalog_dispatch(self._dispatch_name, 0) as acquired:
                if acquired:
                    self._refresh()
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            pass  # A worker will reject an unreadable record before dispatch.
        return self._remaining(self._clock() if now is None else now)

    def _remember(self, seconds):
        now = self._clock()
        if seconds <= self._remaining(now):
            return
        self._wait = (now, seconds)
        try:
            try:
                self._save_wait()
            except _CooldownChanged:
                self._refresh()
                self._save_wait()
        except _CooldownChanged:
            self._persist_retry = True
        except (OSError, ValueError, TypeError, OverflowError, RecursionError):
            # Keep the known wait in memory and refuse new calls if durability
            # could not be established. Never emit filesystem details.
            self._persist_failed = True

    def request(self, operation, *, cancelled=None, timeout=_TIMEOUT):
        with _catalog_dispatch(self._dispatch_name, timeout, cancelled) as acquired:
            if not acquired:
                raise PublicCatalogError("The local Nexus catalog request timed out waiting for another request")
            _check_cancelled(cancelled)
            try:
                self._refresh()
                if self._reanchor or self._persist_retry:
                    self._save_wait()
            except _CooldownChanged:
                # Another version or an external writer replaced the record.
                # Recheck on the next request, without overwriting its hold.
                raise PublicCatalogError("The local Nexus cooldown record changed. Repeat the lookup if needed.") from None
            except (OSError, ValueError, TypeError, OverflowError, RecursionError):
                raise PublicCatalogError("The local Nexus cooldown record could not be verified") from None
            wait = self._remaining(self._clock())
            if wait:
                raise PublicCatalogBackoff(wait)
            if self._persist_failed:
                raise PublicCatalogError("The local Nexus cooldown record could not be verified")
            _check_cancelled(cancelled)
            try:
                return operation()
            except PublicCatalogBackoff as delay:
                self._remember(delay.retry_after_seconds)
                raise


def _http_date(value):
    # Accept the canonical HTTP date, with UTC and a matching weekday.
    if len(value) != 29:
        return None
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None or format_datetime(parsed, usegmt=True) != value:
            return None
        return parsed.timestamp()
    except (OverflowError, OSError, TypeError, ValueError):
        return None


def _retry_after(response):
    headers = response.getheaders()
    values = [value.strip(" \t") for name, value in headers if name.casefold() == "retry-after"]
    if len(values) != 1:
        return None
    retry_after = values[0]
    if _NUMERIC_TEXT.fullmatch(retry_after):
        return int(retry_after)
    deadline = _http_date(retry_after)
    if deadline is None:
        return None
    dates = [value.strip(" \t") for name, value in headers if name.casefold() == "date"]
    server_clock = _http_date(dates[0]) if len(dates) == 1 else None
    # The server's Date can protect the requested interval from a fast local clock.
    earliest_clock = min(time(), server_clock) if server_clock is not None else time()
    return max(0, math.ceil(deadline - earliest_clock))


def _remaining(deadline):
    allowance = deadline - monotonic()
    if allowance <= 0:
        raise PublicCatalogError("The Nexus file catalog request timed out")
    return allowance


class CatalogCancellation:
    """One generation of public metadata reads, with no GUI or transfer references."""

    def __init__(self):
        self._wake = Condition()
        self._cancelled = False

    def __call__(self):
        return self._cancelled

    def cancel(self):
        with self._wake:
            self._cancelled = True
            self._wake.notify_all()

    def watch(self, sock, deadline):
        # Reuse the one deadline thread per request. Never call shutdown or
        # wait for network I/O on the thread closing the bridge.
        finished = False

        def watch_deadline():
            with self._wake:
                self._wake.wait_for(lambda: finished or self._cancelled, max(0, deadline - monotonic()))
                if finished:
                    return
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass  # The worker may already have closed this socket.

        def finish():
            nonlocal finished
            with self._wake:
                finished = True
                self._wake.notify_all()

        Thread(target=watch_deadline, daemon=True, name="mo2-nexus-deadline").start()
        return finish


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise PublicCatalogError("Nexus returned an ambiguous catalog response")
        result[key] = value
    return result


def _nonfinite(_):
    raise PublicCatalogError("Nexus returned an invalid catalog number")


def _graph(query, variables, deadline, cancelled=None):
    """POST a fixed query to a TLS-verified peer; leave redirects to the user."""
    transport = getattr(http.client, "HTTPSConnection", None)
    if transport is None:
        raise PublicCatalogError("HTTPS support is unavailable for the Nexus file catalog")
    body = json.dumps({"query": query, "variables": variables}, separators=(",", ":")).encode("utf-8")
    headers = {
        "Accept": "application/graphql-response+json, application/json",
        "Accept-Encoding": "identity",
        "Content-Type": "application/json",
        "Application-Name": "MO2 Codex Bridge",
        "Application-Version": VERSION,
    }
    _check_cancelled(cancelled)
    connection = transport(_HOST, timeout=_remaining(deadline))
    stop = None
    try:
        _check_cancelled(cancelled)
        connection.connect()
        # DNS and TLS connection setup may finish after cancellation.
        # Reject the late connection before sending a POST.
        _check_cancelled(cancelled)
        guard = cancelled if isinstance(cancelled, CatalogCancellation) else CatalogCancellation()
        stop = guard.watch(connection.sock, deadline)
        _remaining(deadline)
        _check_cancelled(cancelled)
        connection.request("POST", _PATH, body, headers)
        with connection.getresponse() as response:
            if response.status != 200:
                if response.status in _BACKOFF_STATUSES:
                    delay = _retry_after(response)
                    if delay is not None:
                        raise PublicCatalogBackoff(delay)
                raise PublicCatalogError("Nexus did not return a public file catalog")
            _check_cancelled(cancelled)
            mime = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
            encoding = response.getheader("Content-Encoding", "identity").lower()
            if mime not in {"application/graphql-response+json", "application/json"} or encoding != "identity":
                raise PublicCatalogError("Nexus returned an unsupported catalog response")
            length = response.getheader("Content-Length")
            if length is not None and (_NUMERIC_TEXT.fullmatch(length) is None or int(length) > _MAX_BYTES):
                raise PublicCatalogError("The Nexus catalog response exceeded the supported size")
            raw = response.read(_MAX_BYTES + 1)
        _check_cancelled(cancelled)
        _remaining(deadline)
        if not raw or len(raw) > _MAX_BYTES or (length is not None and len(raw) != int(length)):
            raise PublicCatalogError("The Nexus catalog response was incomplete or too large")
        result = json.loads(raw, object_pairs_hook=_object, parse_constant=_nonfinite)
    except PublicCatalogError:
        raise
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        raise PublicCatalogError("The public Nexus file catalog could not be read") from None
    finally:
        if stop is not None:
            stop()
        connection.close()
    _check_cancelled(cancelled)
    if (not isinstance(result, dict) or "errors" in result
            or not isinstance(result.get("data"), dict)):
        raise PublicCatalogError("Nexus did not return a verifiable public file catalog")
    return result["data"]


def _numeric(value):
    # GraphQL ID and BigInt scalars may be serialized as decimal strings.
    return int(value) if isinstance(value, str) and _NUMERIC_TEXT.fullmatch(value) else value


def _bound_game(row, domain):
    if not isinstance(row, dict) or row.get("domainName") != domain:
        raise PublicCatalogError("Nexus returned a different game than requested")
    try:
        return _id(_numeric(row.get("id")))
    except ValueError:
        raise PublicCatalogError("Nexus returned an invalid game identity") from None


def fetch_public_files(game, mod_id, *, cooldown=None, cancelled=None):
    """Return enough public metadata to choose an exact file. Makes two queries."""
    if _game_text(game).lower() != game:
        raise ValueError("A canonical Nexus game identifier is required")
    _id(mod_id)
    deadline = monotonic() + _TIMEOUT
    def query(document, variables):
        if cooldown is None:
            return _graph(document, variables, deadline, cancelled)
        return cooldown.request(lambda: _graph(document, variables, deadline, cancelled), cancelled=cancelled,
                                timeout=_remaining(deadline))

    game_data = query(_GAME_QUERY, {"domain": game})
    game_id = _bound_game(game_data.get("game"), game)
    data = query(_FILES_QUERY, {"gameId": str(game_id), "modId": str(mod_id)})
    mod = data.get("mod")
    if (not isinstance(mod, dict) or type(mod.get("modId")) is not int
            or mod["modId"] != mod_id or _bound_game(mod.get("game"), game) != game_id):
        raise PublicCatalogError("Nexus returned a different mod than requested")
    if mod.get("adultContent") is not False:
        raise PublicCatalogError("Use the Nexus Files page for this restricted or unclassified mod")
    direct_download = mod.get("directDownloadEnabled")
    if type(direct_download) is not bool:
        raise PublicCatalogError("Nexus returned an invalid mod download setting")
    source = data.get("modFiles")
    if not isinstance(source, list) or len(source) > _MAX_ROWS:
        raise PublicCatalogError("The Nexus catalog was unavailable or too large")
    files = []
    for raw in source:
        _check_cancelled(cancelled)
        if (not isinstance(raw, dict) or type(raw.get("modId")) is not int
                or raw["modId"] != mod_id or _bound_game(raw.get("game"), game) != game_id):
            raise PublicCatalogError("Nexus returned a file from a different game or mod")
        primary = raw.get("primary")
        if type(primary) is not int or primary not in {0, 1}:
            raise PublicCatalogError("Nexus returned an invalid primary-file marker")
        files.append({
            "file_id": raw.get("fileId"),
            "name": raw.get("name"),
            "version": raw.get("version"),
            "category_id": raw.get("categoryId"),
            "category_name": raw.get("category"),
            "is_primary": bool(primary),
            "size_in_bytes": _numeric(raw.get("sizeInBytes")),
            "uploaded_timestamp": raw.get("date"),
        })
    return {"files": files, "direct_download_enabled": direct_download}
