"""Exact Nexus file selection, at-most-once handoff and offline archive proof."""
import hashlib
import json
import math
import os
import re
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .common import atomic_write, contained_path
from .disk_work import defer_disk_read
from .nexus_archive import (
    DownloadDirectoryLimit, IncompleteDownloadIdentity,
    capture_archive_baseline, capture_nexus_transfer_start, capture_retry_baseline,
    current_nexus_handoff, current_nexus_handoffs, current_nexus_start_root, inspect_existing_nexus_archive, inspect_nexus_archive,
    inspect_existing_nexus_archives, inspect_nexus_submission, revalidate_existing_archives,
    release_nexus_pins, revalidate_existing_archive, revalidate_nexus_start_baseline, revalidate_nexus_transfer_start,
    revalidate_retry_baseline, revalidate_verified_archive,
)
from .nexus_archive_hashes import ArchiveDigests
from .nexus_catalog import (
    CatalogCancellation, PublicCatalogBackoff, PublicCatalogCooldown, _check_cancelled, fetch_public_files,
)
from .nexus_links import NexusLink, managed_nexus_game, normalize_nexus_file, normalize_nexus_files, parse_nexus_link
from .nexus_native import NexusNative


_LOOKUP_TIMEOUT = 40
_LOOKUP_TTL = 300
_MAX_LOOKUPS = 16
_MAX_EXACT_TIMEOUTS = 256
_MAX_CHECKS = 8
_MAX_EXISTING_CHECKS = 4
_MAX_ARCHIVE_ITEMS = 8
_LOCAL_RESULTS = {"not_found", "incomplete", "ambiguous", "metadata_only", "verified"}
_ARCHIVE_RESULT_RETENTION = 180
_DOWNLOAD_DISK_WAIT_MS = 15_000
_MAX_RECEIPT = 4 * 1024 * 1024
_DOWNLOAD_ID = re.compile(r"[a-f0-9]{64}")
_NATIVE_START_INTERVAL = 5
_EXACT_TIMEOUT = {
    "status": "unavailable", "lookup_timed_out": True,
    "message": "MO2 did not return exact-file metadata in time. Use nexus_files with retry_lookup=true to request a new lookup.",
}


class _NativeEvidenceChanged(ValueError):
    """The reserved request is safe to block before the native handoff."""


class _DownloadDiskTimeout(RuntimeError):
    """The worker could not finish within the bounded final check."""


class _DownloadDiskInterrupted(RuntimeError):
    """The caller stopped waiting while the worker may still be closing files."""


def _identity(game, mod_id, file_id):
    return hashlib.sha256(f"{game}/{mod_id}/{file_id}".encode("ascii")).hexdigest()


def _retry_identity(previous):
    if not isinstance(previous, str) or not _DOWNLOAD_ID.fullmatch(previous):
        raise ValueError("An exact prior Nexus download ID is required")
    return hashlib.sha256(("nexus-retry/" + previous).encode("ascii")).hexdigest()


def _download_status_check(download_id):
    return {"action": "nexus_download_status", "params": {"download_id": download_id}}


def _search_page(info, fragment, offset, limit, now, result):
    """Page the validated public rows. Never narrow the data used for handoff."""
    rows = info["data"]["files"]
    # Keep one bounded index per catalog for repeated pages. Never cache URLs
    # or derive identity from a filename or the number of matches.
    key = _catalog_id(info, fragment)
    match = info.get("matches")
    if match is None or match[0] != key:
        selected = []
        unnamed = 0
        for row in rows:
            name = row["name"]
            if not name or not name.strip():
                unnamed += 1
            elif fragment not in name.casefold():
                continue
            selected.append(row)
        match = info["matches"] = (key, selected, unnamed)
    _, selected, unnamed = match
    result.update(catalog_total=len(rows), matched=len(selected) - unnamed, unnamed=unnamed,
                  age_seconds=max(0, int(now + _LOOKUP_TTL - info["expires"])))
    if offset + limit < len(selected):
        result["catalog_id"] = key
    return selected


def _catalog_id(info, fragment):
    if "nonce" not in info:
        info["nonce"] = os.urandom(16)
    return hashlib.sha256(info["nonce"] + fragment.encode("utf-8")).hexdigest()[:24]


def _read_options(params, *, default=False):
    compact = params.get("compact", default)
    if type(compact) is not bool:
        raise ValueError("compact must be a boolean")
    return {k: v for k, v in params.items() if k != "compact"}, compact


def _archive_reply(result, compact):
    """Reduce only presentation fields. Never shorten failures or authorization steps."""
    if not compact:
        return result
    result = dict(result, compact=True)
    result.pop("archive_timings_ms", None)
    if result["status"] == "verified":
        result.pop("message", None)
        result.pop("evidence", None)
    elif result["status"] == "checking_archive" and "reason" not in result:
        result.pop("message", None)
    check = result.get("next_read_only_check")
    if check and check["action"] in ("nexus_download_status", "nexus_find_archive"):
        result["next_read_only_check"] = dict(check, params=dict(check["params"], compact=True))
    return result


def _pending_file_lookup(link):
    params = {"url": link.files_url}
    subject = "The public Nexus file list"
    if link.file_id is not None:
        params = {"url": link.file_url, "file_id": link.file_id}
        subject = "Metadata for the exact Nexus file"
    return {
        "status": "file_lookup_pending",
        "next_read_only_check": {"action": "nexus_files", "params": params},
        "message": f"{subject} is pending. No tracking receipt has been created for this attempt. "
                   "Check the lookup with nexus_files. Once available, take a fresh snapshot "
                   "and repeat the exact approved request.",
    }


def _unsubmitted(result, request_id, *, retry_of=None):
    result = dict(result, provisional_download_id=request_id, new_download_submitted=False,
                  request_id_hint="After this job completes, recheck approval and use a fresh request_id to proceed. "
                                  "The same ID replays this answer. Recover uncertain jobs by their original ID.")
    if retry_of is not None:
        previous = result.setdefault("previous_download_id", retry_of)
        if previous != retry_of:
            result["retry_of_download_id"] = retry_of
    return result


def _finish_file_observation(root, baseline, handoff, handoffs):
    witness = (root, baseline, handoff)
    if handoffs is None:
        return current_nexus_handoff(*witness)
    handoffs.append(witness)
    return True


def _elapsed_ms(started):
    return round((time.perf_counter_ns() - started) / 1_000_000, 3)


class NexusDownloads:
    """Organizer calls stay on its GUI thread. Workers inspect files and fetch public metadata."""

    def __init__(self, organizer, data, *, window=None, native=None, catalog=fetch_public_files,
                 executor=None, wait_until=None, clock=time.monotonic, wall_clock=time.time,
                 read_blocked=None):
        self.organizer = organizer
        self.store = Path(data) / "nexus-download-intents"
        self.native = NexusNative(organizer, window=window) if native is None else native
        self.catalog = catalog
        self.executor = (ThreadPoolExecutor(max_workers=2, thread_name_prefix="mo2-nexus")
                         if executor is None else executor)
        # A queued or slow catalog/predecessor check must not delay the disk
        # check for a different request that already reached the GUI thread.
        self.disk_executor = (ThreadPoolExecutor(max_workers=1, thread_name_prefix="mo2-nexus-disk")
                              if executor is None else executor)
        self.wait_until = wait_until
        self.clock = clock
        self.started_at = self.clock()
        self.archive_digests = ArchiveDigests(clock)
        self.pacing = None
        self._partial_seen = None
        self.catalog_cooldown = PublicCatalogCooldown(data, clock=clock, wall_clock=wall_clock)
        self._catalog_cancel = CatalogCancellation()
        self.lookups = {}
        self._pending_selections = {}
        self._native_timeouts = set()
        self.checks = {}
        self.existing_checks = {}
        self.cancelled = threading.Event()
        self.read_blocked = read_blocked
        self.archive_read_cancel = threading.Event()
        self.report_job_phase = None
        self.disk_work = None

    def _archive_read_cancelled(self):
        # Capture this event on the GUI thread before submission. A later
        # launch cannot revive queued or running work from an old generation.
        generation = self.archive_read_cancel
        return lambda: generation.is_set() or self.cancelled.is_set()

    def cancel_archive_reads(self):
        """Cancel verification from an earlier launch state without touching transfers."""
        self.archive_read_cancel.set()
        self.archive_digests.invalidate_pending()
        self._partial_seen = None
        self.archive_read_cancel = threading.Event()
        for checks in (self.existing_checks, self.checks):
            for work in checks.values():
                work.cancel()
            checks.clear()
        if self.pacing is not None:
            for state in (self.pacing, self.pacing.get("relocation", {})):
                work = state.pop("future", None)
                if work is not None:
                    work.cancel()

    def _archive_read_deferred(self, response):
        if self.read_blocked is not None and self.read_blocked():
            return dict(response, status="deferred", reason="game_or_tool_running",
                        message="Archive verification is deferred until the game or tools have closed "
                                "and launch tracking is clear. Then repeat this same check.")
        return None

    def cancel_catalog_reads(self):
        """Cancel pending public metadata only. MO2's own transfers are independent."""
        self._catalog_cancel.cancel()
        self._pending_selections.clear()
        for key, entry in list(self.lookups.items()):
            if "future" in entry:
                entry["future"].cancel()
                del self.lookups[key]
        if not self.cancelled.is_set():
            self._catalog_cancel = CatalogCancellation()

    def close(self):
        self.cancelled.set()
        self.cancel_catalog_reads()
        self.cancel_archive_reads()
        for entry in self.lookups.values():
            cancel = entry.get("cancel")
            if cancel is not None:
                cancel()
        self.lookups.clear()
        self.executor.shutdown(wait=False, cancel_futures=True)
        if self.disk_executor is not self.executor:
            self.disk_executor.shutdown(wait=False, cancel_futures=True)

    def _observe_archive(self, operation, *args, cancelled):
        # Even a failed observation has a bounded collection window.
        started = time.perf_counter_ns()
        try:
            evidence = operation(*args, cancelled=cancelled)
        except Exception:
            evidence = None
        return evidence, self.clock(), _elapsed_ms(started)

    def _archive_phase(self, phase):
        if self.report_job_phase is not None:
            self.report_job_phase(phase)

    def _result_expired(self, observed_at):
        return not 0 <= self.clock() - observed_at < _ARCHIVE_RESULT_RETENTION

    def _submit_optional_disk(self, operation, *args, **kwargs):
        work = self.disk_work
        if work is not None and not work.read_available():
            return None
        future = self.executor.submit(operation, *args, **kwargs)
        if work is not None:
            work.optional_future = future
        return future

    def _disk_read_deferred(self, future, result, action, params):
        if (self.disk_work is not None and (future is None or future.done())
                and not self.disk_work.read_available()):
            return defer_disk_read(result, action, params)
        return None

    def _schedule_archive_check(self, entries, key, capacity, operation, *args):
        if len(entries) >= capacity:
            for previous, work in list(entries.items()):
                if work.cancelled() or (work.done() and self._result_expired(work.result()[1])):
                    del entries[previous]
        if len(entries) >= capacity:
            return False
        future = self._submit_optional_disk(self._observe_archive, operation, *args,
                                            cancelled=self._archive_read_cancelled())
        if future is None:
            return False
        entries[key] = future
        return True

    @staticmethod
    def _archive_check_response(result, status, message, *, work=None, repeated=False, **details):
        # Advisory only. A caller can always collect a ready result immediately.
        # A fresh observation or a progress refresh starts at the shorter interval.
        if work is not None and not work.done():
            details["retry_after_seconds"] = 1 if repeated else 0.25
        return dict(result, status=status, message=message,
                    result_retention_seconds=_ARCHIVE_RESULT_RETENTION, **details)

    def _wait_for_disk(self, operation, *args, **kwargs):
        """Run bounded file work without holding up MO2's event loop."""
        if self.cancelled.is_set():
            raise RuntimeError("The Nexus worker is closing")
        if self.disk_work is not None and not self.disk_work.read_available():
            raise RuntimeError("Another bridge storage operation owns the Downloads recheck")
        generation_cancelled = self._archive_read_cancelled()
        stopped_waiting = threading.Event()

        def cancelled():
            return stopped_waiting.is_set() or generation_cancelled()

        future = self.disk_executor.submit(operation, *args, cancelled=cancelled, **kwargs)
        if self.disk_work is not None:
            self.disk_work.nexus_recheck = future
        try:
            if self.wait_until is not None and not future.done():
                self.wait_until(lambda: future.done() or cancelled(), _DOWNLOAD_DISK_WAIT_MS)
                if not future.done() and not cancelled():
                    raise _DownloadDiskTimeout("Downloads verification did not finish during the wait")
            if cancelled():
                raise _DownloadDiskInterrupted("Downloads verification was interrupted")
            try:
                result = future.result(timeout=_DOWNLOAD_DISK_WAIT_MS / 1000)
            except TimeoutError as error:
                raise _DownloadDiskTimeout("The Downloads verification wait expired") from error
            if cancelled():
                raise _DownloadDiskInterrupted("Downloads verification was interrupted")
            return result
        finally:
            if not future.done():
                stopped_waiting.set()
                # The slot belongs to the Future until the worker actually exits.
                future.cancel()

    def _download_disk_deferred(self, download_id, *, retry_of=None):
        if self.disk_work is None or self.disk_work.read_available():
            return None
        return _unsubmitted({
            "status": "deferred", "reason": "disk_work_busy",
            "next_read_only_check": {"action": "status", "params": {}},
            "message": "Another bridge storage operation is active. Check status and take a fresh snapshot "
                       "before repeating this exact approved request.",
        }, download_id, retry_of=retry_of)

    def _link(self, params, keys):
        if set(params) - keys:
            raise ValueError("Unsupported Nexus request parameters")
        return parse_nexus_link(params.get("url"), self.organizer.managedGame(),
                                file_id=params.get("file_id"))

    def _scope(self):
        try:
            supported = self.organizer.appVersion().displayString(3) == "2.5.2"
        except (AttributeError, RuntimeError):
            supported = False
        if not supported:
            raise ValueError("Nexus archive tracking is verified for MO2 2.5.2 only")
        managed = self.organizer.managedGame()
        return managed_nexus_game(managed), managed.gameShortName(), self.organizer.downloadsPath()

    def _receipt_path(self, download_id, *, create_store=False):
        if not isinstance(download_id, str) or not _DOWNLOAD_ID.fullmatch(download_id):
            raise ValueError("An exact Nexus download ID is required")
        if self.store.is_symlink() or self.store.is_junction():
            raise ValueError("Linked Nexus download receipt store refused")
        if create_store:
            # Bind the path after the directory exists, including when a
            # competing client creates it between the two path resolutions.
            self.store.mkdir(parents=True, exist_ok=True)
            if self.store.is_symlink() or self.store.is_junction():
                raise ValueError("Linked Nexus download receipt store refused")
        else:
            try:
                self.store.lstat()
            except FileNotFoundError:
                return None
        return contained_path(self.store, download_id + ".json")

    def _read_record(self, download_id):
        path = self._receipt_path(download_id)
        if path is None:
            return None
        try:
            with path.open("rb") as stream:
                raw = stream.read(_MAX_RECEIPT + 1)
        except FileNotFoundError:
            return None
        try:
            if len(raw) > _MAX_RECEIPT:
                raise ValueError()
            record = json.loads(raw)
            target = record["target"]
            NexusLink(target["game"], target["mod_id"], target["file_id"], target["game_short"])
            schema = record["schema"]
            if (type(schema) is not int or schema not in {1, 2} or record["download_id"] != download_id
                    or record["mode"] not in ("manual", "premium") or target["file_id"] is None
                    or not isinstance(record["downloads_root"], str)
                    or not isinstance(record["baseline"], dict)):
                raise ValueError()
            if schema == 1:
                if ("previous_download_id" in record
                        or _identity(target["game"], target["mod_id"], target["file_id"]) != download_id):
                    raise ValueError()
            elif _retry_identity(record["previous_download_id"]) != download_id:
                raise ValueError()
        except (ValueError, TypeError, KeyError, AttributeError):
            raise ValueError("Nexus download reservation is unreadable. Inspect the MO2 queue before any manual retry.") from None
        return record

    @staticmethod
    def _validate_parent(child, parent):
        if (parent is None or child["previous_download_id"] != parent["download_id"]
                or child["mode"] != parent["mode"]
                or Path(child["downloads_root"]) != Path(parent["downloads_root"])
                or any(child["target"][key] != parent["target"][key]
                       for key in ("game", "game_short", "mod_id", "file_id"))):
            raise ValueError("Nexus retry receipt does not match its original file and location")

    def _read(self, download_id):
        record = self._read_record(download_id)
        if record is not None and record["schema"] == 2:
            self._validate_parent(record, self._read_record(record["previous_download_id"]))
        return record

    def _successor(self, record):
        child = self._read_record(_retry_identity(record["download_id"]))
        if child is not None:
            if child["schema"] != 2:
                raise ValueError("Unexpected receipt at the Nexus retry ID")
            self._validate_parent(child, record)
        return child

    def _reserve(self, record):
        encoded = json.dumps(record, allow_nan=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > _MAX_RECEIPT:
            raise ValueError("Nexus download baseline exceeds its receipt size limit")
        path = self._receipt_path(record["download_id"], create_store=True)
        # Publish a complete, flushed receipt without replacing a competing
        # reservation. No native submission has occurred before this point.
        fd, temporary = tempfile.mkstemp(prefix=".nexus-intent-", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(encoded)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                if os.name == "nt":
                    os.rename(temporary, path)  # Windows refuses an existing destination.
                else:
                    os.link(temporary, path)
            except FileExistsError:
                return False
            return True
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _expire_native_lookup(self, key, item):
        self._native_timeouts.add(key)
        del self.lookups[key]
        item.update(_EXACT_TIMEOUT)
        cancel = item.pop("cancel", None)
        if cancel is not None:
            cancel()

    @staticmethod
    def _fetch_catalog(game, mod_id, catalog, cooldown, cancelled):
        # A resolver can finish after close. The task must not retain MO2 objects.
        if catalog is fetch_public_files:
            payload = catalog(game, mod_id, cooldown=cooldown, cancelled=cancelled)
        else:
            payload = cooldown.request(lambda: catalog(game, mod_id), cancelled=cancelled)
        # A GUI poll can collect several catalogs at once. Validate every row
        # on its existing worker, including rows beyond the requested page.
        _check_cancelled(cancelled)
        return normalize_nexus_files(payload)

    def _catalog_result(self, key, item):
        cooled = self._public_backoff(self.clock())
        if cooled is not None:
            return cooled
        del self.lookups[key]
        result = self._rate_limited(0)
        if item["retry_after_seconds"]:
            result["message"] = "The Nexus catalog cooldown ended. Repeat the lookup if needed."
        return result

    def _make_lookup_room(self, key, selection, now):
        # A Premium caller needs the public list and exact reply together.
        # Protect both slots between polls, including not-yet-dispatched
        # exact requests. Shared catalogs count once. No background queue.
        protected = {key}
        for pair, deadline in list(self._pending_selections.items()):
            catalog = (*pair[:2], None)
            if (now >= deadline or catalog not in self.lookups or pair in self._native_timeouts
                    or any(self.lookups.get(k, {}).get("status") in {"unavailable", "rate_limited"}
                           for k in (catalog, pair))):
                del self._pending_selections[pair]
            else:
                protected.update((catalog, pair))
        if selection is not None:
            protected.update(((*selection[:2], None), selection))
        excess = len(self.lookups.keys() | protected) - _MAX_LOOKUPS
        if excess <= 0:
            return True
        replaceable = [k for k, item in self.lookups.items()
                       if k not in protected and item["status"] != "pending"]
        if len(replaceable) < excess:
            return False
        for cached in replaceable[:excess]:
            del self.lookups[cached]
        return True

    def _lookup(self, link, *, retry_lookup=False, selection=None):
        now = self.clock()
        key = (link.game, link.mod_id, link.file_id)
        for cached, item in list(self.lookups.items()):
            self._poll_catalog(item, now)
            if item["status"] == "rate_limited":
                if item["retry_after_seconds"] and self._public_backoff(self.clock()) is None:
                    del self.lookups[cached]
                # A zero delay is reported once to the requester.
                continue
            if now < item["expires"]:
                continue
            if item.get("future") is not None:
                continue
            if item["status"] == "pending" and cached[2] is not None:
                self._expire_native_lookup(cached, item)
            else:
                del self.lookups[cached]
        if ((selection is not None or key not in self.lookups)
                and not self._make_lookup_room(key, selection, now)):
            return {"status": "busy", "reason": "lookup_capacity", "lookup_limit": _MAX_LOOKUPS,
                    "message": "Nexus metadata slots are full. Finish a pending selection first. "
                               "No download was submitted."}
        item = self.lookups.get(key)
        if item is not None:
            if item["status"] == "rate_limited":
                return self._catalog_result(key, item)
            if link.file_id is None and item["status"] == "pending":
                cooled = self._public_backoff(self.clock())
                if cooled is not None:
                    return cooled
            if not retry_lookup or item["status"] != "unavailable":
                return item
            del self.lookups[key]
        retrying_timeout = key in self._native_timeouts
        if retrying_timeout and not retry_lookup:
            return dict(_EXACT_TIMEOUT)
        if link.file_id is not None and not retrying_timeout and len(self._native_timeouts) >= _MAX_EXACT_TIMEOUTS:
            raise ValueError("Too many exact Nexus lookups have timed out. Retry one existing lookup or restart MO2.")
        if link.file_id is None:
            cooled = self._public_backoff(now)
            if cooled is not None:
                return cooled
        # Bound public metadata age from dispatch, even if nobody collects the completed future.
        ttl = _LOOKUP_TTL if link.file_id is None else _LOOKUP_TIMEOUT
        item = {"status": "pending", "expires": now + ttl}
        self.lookups[key] = item
        self._native_timeouts.discard(key)

        def still_pending():
            if self.lookups.get(key) is not item or item["status"] != "pending":
                return False
            if self.clock() >= item["expires"]:
                self._expire_native_lookup(key, item)
                return False
            return True

        def failed(_reason=None):
            if still_pending():
                item.pop("cancel", None)
                item.update(status="unavailable", message="MO2 did not confirm metadata for the exact Nexus file.",
                            expires=self.clock() + _LOOKUP_TIMEOUT)

        def succeeded(raw):
            if not still_pending():
                return
            try:
                result = normalize_nexus_file(raw, requested_file_id=link.file_id)
            except (ValueError, TypeError):
                failed()
                return
            item.pop("cancel", None)
            item.update(status="available", data={"file": result}, expires=self.clock() + _LOOKUP_TTL)

        try:
            if link.file_id is None:
                item["future"] = self.executor.submit(self._fetch_catalog, link.game, link.mod_id,
                                                      self.catalog, self.catalog_cooldown, self._catalog_cancel)
            else:
                cancel = self.native.request_file(link.game, link.mod_id, link.file_id, succeeded, failed)
                if item["status"] == "pending":
                    item["cancel"] = cancel
        except Exception:
            failed()
        self._poll_catalog(item, now)
        return self._catalog_result(key, item) if item["status"] == "rate_limited" else item

    @staticmethod
    def _rate_limited(seconds):
        return {"status": "rate_limited", "retry_after_seconds": seconds,
                "message": "Nexus requested a pause before another public catalog request."
                           if seconds else "Nexus declined the catalog request without specifying a wait. Repeat the lookup if needed."}

    def _public_backoff(self, now):
        remaining = self.catalog_cooldown.remaining(now)
        return self._rate_limited(remaining) if remaining else None

    def _poll_catalog(self, item, now):
        future = item.get("future")
        if future is None or not future.done():
            return item
        item.pop("future")
        try:
            item.update(status="available", data=future.result())
        except PublicCatalogBackoff as delay:
            item.update(self._rate_limited(delay.retry_after_seconds))
        except Exception:
            item.update(status="unavailable",
                        message="Public Nexus file metadata is unavailable. Use the Nexus Files page.",
                        expires=now + _LOOKUP_TIMEOUT)
        return item

    def files(self, params):
        link = self._link(params, {"url", "file_id", "offset", "limit", "retry_lookup", "compact",
                                   "search", "catalog_id"})
        compact = params.get("compact", False)
        if type(compact) is not bool:
            raise ValueError("compact must be a boolean")
        offset, limit = params.get("offset", 0), params.get("limit", 30)
        retry_lookup = params.get("retry_lookup", False)
        if type(retry_lookup) is not bool or (link.file_id is None and "retry_lookup" in params):
            raise ValueError("Retry requires an exact Nexus file and a boolean retry_lookup value")
        if (type(offset) is not int or not 0 <= offset <= 5000
                or type(limit) is not int or not 1 <= limit <= 50
                or (link.file_id is not None and {"offset", "limit"} & params.keys())):
            raise ValueError("Use an offset from 0 to 5000 and a file-list limit from 1 to 50")
        fragment = None
        if "search" in params:
            search = params["search"]
            if (link.file_id is not None or not isinstance(search, str) or not 1 <= len(search) <= 256
                    or not search.isprintable() or not search.strip()):
                raise ValueError("Use search with a public list and a printable name fragment up to 256 characters")
            fragment = search.casefold()
        if offset:
            # A continuation never dispatches a new network request. An
            # expired or replaced catalog must be searched from the start.
            info = self.lookups.get((link.game, link.mod_id, None))
            if (not info or info["status"] != "available" or self.clock() >= info["expires"]
                    or "nonce" not in info or params.get("catalog_id") != _catalog_id(info, fragment or "")):
                raise ValueError("Use the same search and catalog_id or restart at offset 0")
        else:
            if "catalog_id" in params:
                raise ValueError("Use catalog_id only to continue a Nexus list")
            info = self._lookup(link, retry_lookup=retry_lookup)
        result = {"status": info["status"], "game": link.game, "mod_id": link.mod_id,
                  "file_id": link.file_id, "files_url": link.files_url}
        if "message" in info:
            result["message"] = info["message"]
        for field in ("retry_after_seconds", "lookup_timed_out", "reason", "lookup_limit"):
            if field in info:
                result[field] = info[field]
        if info["status"] == "available":
            data = info["data"]
            if "files" in data:
                rows = (data["files"] if fragment is None else
                        _search_page(info, fragment, offset, limit, self.clock(), result))
                total = len(rows)
                # Search excludes the empty string. Reserve it for the full listing.
                if fragment is None and offset + limit < total:
                    result["catalog_id"] = _catalog_id(info, "")
                page = rows[offset:offset + limit]
                result.update(total=total, offset=offset, next_offset=offset + limit if offset + limit < total else None)
                if compact:
                    # The shared files_url and each file_id suffice for an exact lookup.
                    result["compact"] = True
                    result["files"] = [{k: v for k, v in row.items() if v is not None} for row in page]
                else:
                    result["files"] = [dict(row, url=link.file_page(row["file_id"])) for row in page]
            else:
                result["file"] = dict(data["file"], url=link.file_page(link.file_id))
        return result

    def find_archive(self, params):
        batch = "items" in params
        params, compact = _read_options(params, default=batch)
        if batch and set(params) != {"items"}:
            raise ValueError("Supply items or a single Nexus URL, not both")
        items = params["items"] if batch else [params]
        if (not isinstance(items, list) or not 1 <= len(items) <= _MAX_ARCHIVE_ITEMS
                or not all(isinstance(item, dict) for item in items)):
            raise ValueError(f"Supply 1 to {_MAX_ARCHIVE_ITEMS} exact Nexus file requests")
        links = tuple(self._link(item, {"url", "file_id"}) for item in items)
        if any(link.file_id is None for link in links):
            raise ValueError("An exact Nexus file ID is required")
        if len(set(links)) != len(links):
            raise ValueError("Duplicate Nexus file identity in items")
        return _archive_reply(self._find_local(links, batch, compact), compact)

    def _find_local(self, links, batch, compact):
        game, short, root = self._scope()
        if not Path(root).is_absolute() or any((game, short) != (link.game, link.game_short) for link in links):
            raise ValueError("The current MO2 game or Downloads path could not be verified")
        targets = [{"game": game, "game_short": short, "mod_id": link.mod_id, "file_id": link.file_id}
                   for link in links]
        if batch:
            target = targets
            public = {"game": game}
            repeat = {"items": [{"url": link.file_url} for link in links]}
            if not compact:
                repeat["compact"] = False
        else:
            target = targets[0]
            public = {"game": game, "mod_id": target["mod_id"], "file_id": target["file_id"]}
            repeat = {"url": links[0].file_url, "file_id": links[0].file_id}
        check = {"action": "nexus_find_archive", "params": repeat}
        pending = dict(public, next_read_only_check=check)
        deferred = self._archive_read_deferred(pending)
        if deferred is not None:
            return deferred

        def recheck(status, message, **details):
            return self._archive_check_response(pending, status, message, **details)

        def expired():
            return recheck("unverified", "The completed observation expired. Repeat the exact lookup.",
                           reason="result_expired")

        def changed(rows):
            if any(row["status"] == "verified" for row in rows):
                self.archive_digests.invalidate_evidence()
            return recheck("unverified", "Archive evidence changed during the check. Repeat the exact lookup.")

        key = (root, links if batch else links[0])
        future = self.existing_checks.get(key)
        deferred = self._disk_read_deferred(future, pending, check["action"], check["params"])
        if deferred is not None:
            return deferred
        if future is not None and future.done():
            del self.existing_checks[key]
            self._archive_phase("collecting-nexus-evidence")
            collecting = time.perf_counter_ns()
            try:
                observed, observed_at, background_ms = future.result()
                timings = {"background_verification": background_ms}
                if self._result_expired(observed_at):
                    return expired()
                baseline, result = observed
                if batch and baseline is None:
                    if result.get("coverage") == "incomplete":
                        return dict(public, **result)
                    self.archive_digests.invalidate_evidence()
                    return recheck("unverified", "The Downloads batch could not be verified. Repeat the exact lookup.")
                rows = result if batch else [result]
                if len(rows) != len(links) or (batch and any(
                        row["status"] not in _LOCAL_RESULTS and row["status"] != "unverified" for row in rows)):
                    return changed(rows)
                if any(row["status"] in _LOCAL_RESULTS for row in rows):
                    handoff = {}
                    verify = revalidate_existing_archives if batch else revalidate_existing_archive
                    if not self._wait_for_disk(verify, root, target, baseline, result,
                                               handoff=handoff, raise_on_limit=True):
                        return changed(rows)
                    deferred = self._archive_read_deferred(pending)
                    if deferred is not None:
                        return deferred
                    if self._scope() != (game, short, root):
                        return recheck("unverified", "MO2's game or Downloads path changed. Repeat the exact lookup.")
                    timings["delivery_evidence"] = _elapsed_ms(collecting)
                    self._archive_phase("rechecking-nexus-result")
                    rechecking = time.perf_counter_ns()
                    if not current_nexus_handoff(root, baseline, handoff, read_only=True, raise_on_limit=True):
                        return changed(rows)
                    timings["gui_file_recheck"] = _elapsed_ms(rechecking)
                    if self._result_expired(observed_at):
                        return expired()
            except DownloadDirectoryLimit as error:
                self.archive_digests.invalidate_evidence()
                return dict(public, **error.report())
            except _DownloadDiskTimeout:
                return dict(public if batch else pending, status="unverified", reason="archive_recheck_timeout",
                            message="Final archive check timed out. Check one file at a time when the disk is idle. "
                                    "Do not infer absence or queue another download.")
            except _DownloadDiskInterrupted:
                return (self._archive_read_deferred(pending)
                        or recheck("unverified", "Archive verification was interrupted. Repeat the exact lookup."))
            except Exception:
                return recheck("unverified", "The existing-archive check could not be completed.")
            if batch:
                items = []
                for link, row in zip(links, rows):
                    item = {"mod_id": link.mod_id, "file_id": link.file_id, "status": row["status"]}
                    if row["status"] == "verified":
                        item["archive"] = dict(row["archive"])
                    if not compact or row["status"] != "verified":
                        item.update({k: v for k, v in row.items() if k in ("message", "reason")})
                    items.append(item)
                return dict(public, status="complete", items=items, archive_timings_ms=timings)
            if result["status"] != "verified":
                response = (pending if result["status"] == "unverified"
                            and result.get("coverage") != "incomplete" else public)
                return dict(response, **{name: value for name, value in result.items() if not name.startswith("_")},
                            archive_timings_ms=timings)
            return dict(public, status="verified", archive=dict(result["archive"]),
                        archive_timings_ms=timings,
                        evidence="Matching local MO2 Nexus metadata and SHA-256 of the local archive")

        if future is None and not self._schedule_archive_check(
                self.existing_checks, key, _MAX_EXISTING_CHECKS, self._inspect_existing_archive, root, target):
            return recheck("busy", "Collect already-started existing-archive checks, then repeat this lookup.",
                           reason="archive_check_capacity")
        return recheck("checking_archive", "Checking the requested files in MO2 Downloads." if batch
                       else "Checking this exact file in MO2 Downloads.",
                       work=self.existing_checks[key], repeated=future is not None)

    def _inspect_existing_archive(self, root, target, *, cancelled):
        inspect = inspect_existing_nexus_archives if isinstance(target, list) else inspect_existing_nexus_archive
        return inspect(root, target, cancelled=cancelled, digests=self.archive_digests, defer_warm_recheck=True)

    @staticmethod
    def _public(record):
        target = record["target"]
        download_id = record["download_id"]
        result = {"download_id": download_id, "mode": record["mode"],
                  "game": target["game"], "mod_id": target["mod_id"], "file_id": target["file_id"],
                  "next_read_only_check": _download_status_check(download_id)}
        if record["schema"] == 2:
            result["previous_download_id"] = record["previous_download_id"]
        baseline = record["baseline"]
        if baseline.get("existing"):
            result.update(status="preexisting", message="MO2 already has evidence for this exact file. Inspect its existing download before any further action.")
        elif record["mode"] == "manual":
            link = NexusLink(target["game"], target["mod_id"], target["file_id"], target["game_short"])
            result.update(status="awaiting_browser", url=link.manual_download_url,
                          message="Use Mod Manager Download on this exact Nexus file, then check this download ID.")
        else:
            result.update(status="tracking_native_request",
                          message="This ID is reserved. Check its status or the MO2 Downloads pane. It will not be submitted again.")
        return result

    def _existing(self, record):
        result = self._public(record)
        if result["status"] == "awaiting_browser":
            result.pop("url")
            result.update(status="already_tracking",
                          message="Check this download ID before taking any further action in the browser or MO2.")
        child = self._successor(record)
        if child is not None:
            result.update(status="superseded", next_download_id=child["download_id"],
                          next_read_only_check=_download_status_check(child["download_id"]),
                          message="This attempt has an explicit retry. Check the successor download ID.")
        return result

    def _premium_info(self, link):
        catalog_link = NexusLink(link.game, link.mod_id, None, link.game_short)
        selection = (link.game, link.mod_id, link.file_id)
        self._pending_selections.pop(selection, None)
        catalog = self._lookup(catalog_link, selection=selection)
        if catalog["status"] == "busy":
            return catalog
        cooled = self._public_backoff(self.clock())
        if cooled is not None or catalog["status"] == "rate_limited":
            delay = cooled or catalog
            return {"status": "rate_limited", "retry_after_seconds": delay["retry_after_seconds"],
                    "message": delay["message"],
                    "next_read_only_check": {"action": "nexus_files", "params": {"url": catalog_link.files_url}}}
        if catalog["status"] != "available":
            if catalog["status"] == "pending":
                self._pending_selections[selection] = self.clock() + _LOOKUP_TIMEOUT
                return _pending_file_lookup(catalog_link)
            raise ValueError("The public Nexus catalog could not be verified. Use the manual Mod Manager Download workflow.")
        info = self._lookup(link, selection=selection)
        if info["status"] == "busy":
            return info
        if info["status"] == "pending":
            self._pending_selections[selection] = info["expires"]
            return _pending_file_lookup(link)
        if info["status"] != "available":
            raise ValueError("MO2 could not confirm this exact Nexus file. Use nexus_files with retry_lookup=true "
                             "to retry metadata explicitly, or use the manual Mod Manager Download workflow.")
        file_info = info["data"]["file"]
        if file_info.get("category_id") not in {1, 2, 3, 4, 5}:
            raise ValueError("This file is not confirmed as a direct-download category. Use its Nexus Files page.")
        public_row = next((row for row in catalog["data"]["files"] if row["file_id"] == link.file_id), None)
        if public_row is None or public_row.get("category_id") != file_info["category_id"]:
            raise ValueError("The public catalog and MO2 did not confirm the same file category. Inspect its Files page.")
        # Native MO2 and Nexus authorize the transfer after the catalog and
        # native metadata have bound us to the same exact file.
        sizes = {size for size in (file_info.get("size_in_bytes"), public_row.get("size_in_bytes"))
                 if type(size) is int and size > 0}
        if len(sizes) > 1:
            raise ValueError("Nexus metadata disagrees on the exact file size. Refresh its Files page.")
        return {"size_bytes": next(iter(sizes), None), "expected_name": file_info.get("file_name"),
                "expires": min(info["expires"], catalog["expires"])}

    def _pacing_path(self):
        directory = self.store.parent
        if directory.is_symlink() or directory.is_junction():
            raise ValueError("Linked Nexus download data directory refused")
        return contained_path(directory, "nexus-native-start.json")

    def _pacing_marker(self):
        try:
            self.store.parent.lstat()
        except FileNotFoundError:
            return None
        path = self._pacing_path()
        try:
            with path.open("rb") as handle:
                raw = handle.read(129)
        except FileNotFoundError:
            return None
        try:
            value = json.loads(raw)
            if (len(raw) > 128 or not isinstance(value, dict) or set(value) != {"download_id"}
                    or not isinstance(value["download_id"], str) or not _DOWNLOAD_ID.fullmatch(value["download_id"])):
                raise ValueError()
        except (TypeError, ValueError):
            raise ValueError("The previous automatic Nexus start record is unreadable. Inspect MO2 Downloads.") from None
        return value["download_id"]

    def _load_pacing(self, scope):
        previous = self._pacing_marker()
        if previous is None:
            if self.pacing is not None:
                raise ValueError("The previous automatic Nexus start record changed. Inspect MO2 Downloads.")
            return None
        if self.pacing is None or self.pacing["record"]["download_id"] != previous:
            record = self._read(previous)
            if record is None or record["mode"] != "premium" or record["baseline"].get("existing"):
                raise ValueError("The previous automatic Nexus start receipt could not be verified.")
            self.pacing = {"record": record, "submitted": self.started_at}
        state = self.pacing
        record = state["record"]
        self._ensure_scope(record, *scope[:2], record["downloads_root"])
        move = state.get("relocation")
        moved = Path(record["downloads_root"]) != Path(scope[2]).absolute()
        if move is not None and (not moved or move["scope"] != scope):
            if move.get("future") is not None:
                move["future"].cancel()
            del state["relocation"]
        if moved:
            state.setdefault("relocation", {"scope": scope})
        return state

    @staticmethod
    def _relocation_roots(record, scope, *, cancelled=None):
        from .nexus_archive import _UNFINISHED, _download_files, _matching_root, _root

        new, new_identity = _root(scope[2])
        if any(name.endswith(_UNFINISHED) for name in _download_files(new, cancelled)):
            # An incomplete payload copied without its sidecar can be absent
            # from the native queue and still belong to the preceding attempt.
            raise ValueError("The new Downloads folder contains an unfinished payload")
        original = Path(record["downloads_root"])
        baseline = record["baseline"]
        if not original.is_absolute() or Path(baseline["root"]) != original:
            raise ValueError("The preceding receipt has no matching original location")
        try:
            old, _ = _matching_root(original, baseline)
        except FileNotFoundError:
            # A rename preserves the original directory identity. The copy of
            # its baseline is used only for evidence, never to rebind a receipt.
            if new_identity != baseline["root_identity"]:
                raise
            baseline = {**baseline, "root": str(new)}
            _matching_root(new, baseline)
            old = new
        if old != new and new_identity == baseline["root_identity"]:
            raise ValueError("The two Downloads paths resolve to the same directory")
        return old, baseline, new, new_identity

    def _observe_relocation(self, record, scope, *, cancelled):
        old, baseline, new, new_identity = self._relocation_roots(record, scope, cancelled=cancelled)
        target, name = record["target"], record.get("expected_name")
        terminal = inspect_nexus_archive(old, target, baseline, cancelled=cancelled)
        if terminal["status"] in {"waiting", "metadata_only"}:
            absence = capture_retry_baseline(old, target, baseline, expected_name=name, cancelled=cancelled)
            if absence["_directory_proof"] != terminal.get("_directory_proof"):
                return None
            terminal = {"absence": absence}
        elif terminal["status"] != "verified":
            return None

        proof = {"old_root": old, "baseline": baseline, "terminal": terminal,
                 "new_root": new, "new_identity": new_identity}
        if old != new:
            new_baseline = capture_archive_baseline(new, target, cancelled=cancelled)
            if new_baseline["existing"]:
                copied_baseline, copied = inspect_existing_nexus_archive(new, target, cancelled=cancelled)
                if (copied["status"] != "verified" or "archive" not in terminal
                        or (name and name.casefold() in new_baseline["names"]
                            and copied["archive"]["name"].casefold() != name.casefold())
                        or any(copied["archive"][k] != terminal["archive"][k] for k in ("bytes", "sha256"))):
                    return None
                proof.update(new_baseline=copied_baseline, copied=copied)
            else:
                proof.update(new_baseline=new_baseline,
                             new_absence=capture_retry_baseline(new, target, new_baseline,
                                                               expected_name=name, cancelled=cancelled))
        return proof, self.clock()

    def _relocation_still_holds(self, state, *, handoffs=None):
        move = state["relocation"]
        saved = move.get("proof")
        record = state["record"]
        target = record["target"]
        if (not saved or self.clock() < move["due"] or self._scope() != move["scope"]
                or not self._queue_idle(target["game"])):
            return False
        witnesses = []
        try:
            same_proof = self._wait_for_disk(self._relocation_proof_matches, saved, record, move["scope"], witnesses)
            if (not same_proof or self._scope() != move["scope"] or not self._queue_idle(target["game"])
                    or self._pacing_marker() != record["download_id"]):
                return False
            if handoffs is None:
                return current_nexus_handoffs(witnesses)
            handoffs.extend(witnesses)
            return True
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            return False

    def _relocation_proof_matches(self, saved, record, scope, witnesses, *, cancelled):
        if cancelled():
            return False
        if self._read(record["download_id"]) != record:
            return False
        old, baseline, new, identity = self._relocation_roots(record, scope, cancelled=cancelled)
        if (old != saved["old_root"] or new != saved["new_root"] or identity != saved["new_identity"]
                or baseline != saved["baseline"]):
            return False
        target, name = record["target"], record.get("expected_name")
        terminal = saved["terminal"]

        def recheck(operation, root, baseline, proof, **kwargs):
            handoff = {}
            if not operation(root, target, baseline, proof, cancelled=cancelled, handoff=handoff, **kwargs):
                return False
            witnesses.append((root, baseline, handoff))
            return True

        if "absence" in terminal:
            if not recheck(revalidate_retry_baseline, old, baseline, terminal["absence"], expected_name=name):
                return False
        elif not recheck(revalidate_verified_archive, old, baseline, terminal):
            return False
        if "new_absence" in saved and not recheck(
                revalidate_retry_baseline, new, saved["new_baseline"], saved["new_absence"], expected_name=name):
            return False
        return "copied" not in saved or recheck(revalidate_verified_archive, new, saved["new_baseline"], saved["copied"])

    def _defer_relocated_start(self, state):
        move = state["relocation"]
        record = state["record"]
        status = {"status": "waiting_for_previous_download", "previous_download_id": record["download_id"]}
        if not self._queue_idle(record["target"]["game"]):
            return dict(status, reason="downloads_relocation_queue_busy",
                        message="Confirm MO2 is the only instance and finish or cancel unfinished downloads before changing locations.")
        future = move.get("future")
        if future is not None and future.done():
            del move["future"]
            try:
                checked = future.result()
            except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                checked = None
            if checked is None:
                return dict(status, reason="downloads_relocation_unverified",
                            message="The original request or new Downloads location could not be verified. "
                                    "Check the configured Downloads path and inspect both folders for unfinished files.")
            proof, checked_at = checked
            move["proof"] = proof
            started = max(state["submitted"], state.get("confirmed", state["submitted"]))
            if "archive" in proof["terminal"]:
                started = max(started, checked_at)
            move["due"] = started + _NATIVE_START_INTERVAL
            future = None
        if "proof" in move:
            now = self.clock()
            if now < move["due"]:
                return {"status": "download_paced", "previous_download_id": record["download_id"],
                        "retry_after_seconds": math.ceil(move["due"] - now),
                        "message": "Wait for the download start interval, take a fresh snapshot, "
                               "then repeat the exact approved request."}
            if self._relocation_still_holds(state):
                return None
            del move["proof"]
        if future is None:
            try:
                future = self._submit_optional_disk(self._observe_relocation, record, move["scope"],
                                                    cancelled=self._archive_read_cancelled())
                if future is None:
                    return dict(status, reason="disk_work_busy",
                                message="The location check is waiting for another bridge storage operation.")
                move["future"] = future
            except RuntimeError:
                return dict(status, reason="downloads_relocation_unverified",
                            message="The location check could not start. Check the configured Downloads path before trying again.")
        return dict(status, reason="downloads_relocation_checking",
                    message="Checking the previous download and the new Downloads location. Repeat this exact request for the result.")

    def _record_native_start(self, record, expected_previous, ready):
        path = self._pacing_path()

        def still_current():
            if self._pacing_marker() != expected_previous:
                raise ValueError("The preceding automatic download changed before submitting.")
            if not ready():
                raise _NativeEvidenceChanged()
            if self._pacing_marker() != expected_previous:
                raise _NativeEvidenceChanged()

        raw = json.dumps({"download_id": record["download_id"]}).encode("ascii")
        atomic_write(path, raw, before_replace=still_current)
        self.pacing = {"record": record, "submitted": self.clock()}

    def _observe_preceding_start(self, record, *, cancelled):
        evidence = capture_nexus_transfer_start(record["downloads_root"], record["target"], record["baseline"],
                                                expected_name=record.get("expected_name"), cancelled=cancelled)
        return evidence, self.clock()

    def _recheck_disk_evidence(self, operation, record, evidence, *, handoffs=None, **kwargs):
        root, target, baseline = record["downloads_root"], record["target"], record["baseline"]
        handoff = {}
        holds = self._wait_for_disk(operation, root, target, baseline, evidence, handoff=handoff, **kwargs)
        return holds and _finish_file_observation(root, baseline, handoff, handoffs)

    def _confirmed_absence_still_holds(self, state, *, handoffs=None):
        record = state["record"]
        if not self._queue_idle(record["target"]["game"]):
            return False
        witnesses = []
        try:
            if (not self._recheck_disk_evidence(revalidate_retry_baseline, record, state["absent"],
                                               handoffs=witnesses, expected_name=record.get("expected_name"))
                    or not self._queue_idle(record["target"]["game"])):
                return False
            if handoffs is None:
                return current_nexus_handoffs(witnesses)
            handoffs.extend(witnesses)
            return True
        except (OSError, ValueError, RuntimeError):
            return False

    def _preceding_start_still_holds(self, state, retry_of, *, handoffs=None):
        if state is None:
            return True
        if "relocation" in state:
            return self._relocation_still_holds(state, handoffs=handoffs)
        due = max(state["submitted"], state.get("confirmed", state["submitted"])) + _NATIVE_START_INTERVAL
        if self.clock() < due:
            return False
        record = state["record"]
        if retry_of == record["download_id"]:
            # The approved retry rechecks the exact absence and idle queue
            # in its own ready callback immediately before the handoff.
            return True
        if "absent" in state and self._confirmed_absence_still_holds(state, handoffs=handoffs):
            return True
        evidence = state.get("evidence")
        if evidence is None:
            return False
        try:
            return self._recheck_disk_evidence(revalidate_nexus_transfer_start, record, evidence,
                                               handoffs=handoffs, expected_name=record.get("expected_name"))
        except (OSError, ValueError, RuntimeError):
            return False

    def _defer_native_start(self, state, *, retry_of):
        if state is None:
            return None
        if "relocation" in state:
            return self._defer_relocated_start(state)
        now = self.clock()
        record = state["record"]
        previous = record["download_id"]
        future = state.get("future")
        if future is not None and future.done():
            del state["future"]
            try:
                evidence, observed = future.result()
            except Exception:
                evidence = None
            now = self.clock()
            if evidence is not None and state["submitted"] <= observed <= now:
                # This is a historical start fact. Slow polling does not
                # invalidate it, but the current transfer still has to match.
                state.setdefault("confirmed", observed)
                state["evidence"] = evidence

        due = max(state["submitted"], state.get("confirmed", state["submitted"])) + _NATIVE_START_INTERVAL
        if now < due and (retry_of == previous or "absent" in state or "confirmed" in state):
            return {"status": "download_paced", "previous_download_id": previous,
                    "retry_after_seconds": math.ceil(due - now),
                    "message": "Wait for the download start interval, take a fresh snapshot, "
                               "then repeat the exact approved request."}
        if self._preceding_start_still_holds(state, retry_of):
            return None
        state.pop("evidence", None)
        state.pop("absent", None)
        if "future" not in state:
            try:
                future = self._submit_optional_disk(self._observe_preceding_start, record,
                                                    cancelled=self._archive_read_cancelled())
                if future is not None:
                    state["future"] = future
            except RuntimeError:
                pass  # The bridge is closing or its worker is unavailable.
        return {"status": "waiting_for_previous_download", "previous_download_id": previous,
                "message": "No new download was submitted. Check previous_download_id with nexus_download_status. "
                           "Inspect an empty, paused or uncertain transfer in MO2. Wait for confirmed progress, "
                           "verification or absence before repeating the approved request with a fresh snapshot. "
                           "The start interval still applies."}

    def _claim_and_submit(self, record, scope, native_call, *, ready, revalidate, expires,
                          before_claim=None, retry_of=None):
        previous = None
        if native_call is not None:
            previous = self._load_pacing(scope)
            deferred = self._defer_native_start(previous, retry_of=retry_of)
            if deferred is not None:
                if deferred["status"] == "waiting_for_previous_download" and "relocation" not in previous:
                    check = _download_status_check(deferred["previous_download_id"])
                else:
                    check = {"action": "snapshot", "params": {"compact": True}}
                return _unsubmitted(dict(deferred, next_read_only_check=check), record["download_id"],
                                    retry_of=retry_of)
        if retry_of is None and not ready():
            raise ValueError("Downloads evidence changed before reservation. Check for the exact file in MO2 Downloads.")
        if native_call is not None and self.clock() >= expires:
            raise ValueError("Nexus file metadata expired before reservation. Check nexus_files again.")
        if before_claim is not None:
            before_claim()
        if not self._reserve(record):
            prior = self._read(record["download_id"])
            if prior is None:
                raise ValueError("A competing Nexus reservation could not be read. Inspect the MO2 queue.")
            self._ensure_scope(prior, *scope)
            return self._existing(prior)
        result = self._public(record)
        if native_call is None:
            try:
                if ready():
                    return result
            except (OSError, ValueError, RuntimeError):
                pass  # The receipt is reserved. Withhold the handoff and preserve its ID.
            result.pop("url", None)
            result.update(status="submission_blocked", new_download_submitted=False,
                          message="MO2 state or Downloads evidence changed after reserving this attempt. Check this ID before taking action.")
            return result
        expected = None if previous is None else previous["record"]["download_id"]
        approved = []
        needs_idle = retry_of is not None

        def final_ready():
            nonlocal needs_idle
            witnesses = []
            # An absence or relocation proof depends on an idle queue. The next
            # disk wait can process MO2 events, so retain that condition until submission.
            if previous is not None and ("absent" in previous or "relocation" in previous):
                needs_idle = True
            try:
                if (self._scope() != scope
                        or not self._preceding_start_still_holds(previous, retry_of, handoffs=witnesses)
                        or not ready(handoffs=witnesses)
                        or self._public_backoff(self.clock()) is not None
                        or self.clock() >= expires
                        or not current_nexus_handoffs(witnesses, retain_pins=True)):
                    return False
                approved[:] = witnesses
                return True
            except (OSError, ValueError, RuntimeError):
                return False
            finally:
                if not approved:
                    release_nexus_pins(witnesses)

        def before_native():
            try:
                revalidate()
                return (bool(approved) and self._scope() == scope
                        and (not needs_idle or self._queue_idle(record["target"]["game"]))
                        and self._public_backoff(self.clock()) is None
                        and self._pacing_marker() == record["download_id"]
                        and current_nexus_handoffs(approved) and self.clock() < expires)
            except (OSError, ValueError, RuntimeError):
                return False

        try:
            self._record_native_start(record, expected, final_ready)
            # Saving the durable marker can itself allow a competing file
            # change. Retain the reserved receipt if this final check refuses.
            if not before_native():
                raise _NativeEvidenceChanged()
        except _NativeEvidenceChanged:
            result.update(status="submission_blocked", new_download_submitted=False,
                          message="MO2 state or Downloads evidence changed before the handoff. "
                                  "This request was not submitted. Check the reserved ID.")
            return result
        except (OSError, ValueError, RuntimeError):
            result.update(status="submission_blocked", new_download_submitted=False,
                          message="The start interval record could not be saved. "
                                  "This request was not submitted. Check the reserved ID.")
            return result
        finally:
            release_nexus_pins(approved)
        submitted = self.pacing
        result["native_request_attempted"] = True
        try:
            native_call()
        except Exception:
            result.update(status="submission_uncertain",
                          message="MO2 may have received the request. Check this ID and the Downloads pane before taking action.")
        finally:
            # Marker durability precedes dispatch. Its preparation time cannot
            # count toward the fallback wait after a failed or uncertain attempt.
            if self.pacing is submitted and submitted["record"] is record:
                submitted["submitted"] = self.clock()
        return result

    def start(self, params, *, revalidate, before_claim=None):
        link = self._link(params, {"url", "file_id", "mode", "expected_profile", "expected_revision"})
        if link.file_id is None:
            raise ValueError("Select one exact Nexus file before requesting a download")
        mode = params.get("mode")
        if mode not in ("manual", "premium"):
            raise ValueError("Select manual browser handoff or Premium MO2 download")
        game, short_name, root = self._scope()
        if (link.game, link.game_short) != (game, short_name):
            raise ValueError("MO2's managed game changed during Nexus selection")
        download_id = _identity(game, link.mod_id, link.file_id)
        prior = self._read(download_id)
        if prior is not None:
            self._ensure_scope(prior, game, short_name, root)
            return self._existing(prior)
        deferred = self._download_disk_deferred(download_id)
        if deferred is not None:
            return deferred

        target = {"game": game, "game_short": short_name, "mod_id": link.mod_id, "file_id": link.file_id}
        expected_name = None
        if mode == "premium":
            info = self._premium_info(link)
            if info.get("status") in {"file_lookup_pending", "rate_limited", "busy"}:
                return _unsubmitted(info, download_id)
            if info["size_bytes"] is not None:
                target["size_bytes"] = info["size_bytes"]
            expected_name = info["expected_name"]
        try:
            baseline, evidence = self._wait_for_disk(inspect_nexus_submission, root, target, expected_name=expected_name)
        except IncompleteDownloadIdentity as error:
            return _unsubmitted(error.report(), download_id)
        native_call = None
        revalidate()
        scope = game, short_name, root
        if self._scope() != scope or not current_nexus_start_root(root, baseline):
            raise ValueError("The managed game or Downloads directory changed before the Nexus request")
        if mode == "premium" and not baseline.get("existing"):
            native_call = self.native.prepare_queue(game, link.mod_id, link.file_id)
        record = {"schema": 1, "download_id": download_id, "mode": mode,
                  "target": target, "downloads_root": str(Path(root).absolute()), "baseline": baseline,
                  "expected_name": expected_name}
        def ready(*, handoffs=None):
            handoff = {}
            holds = self._wait_for_disk(revalidate_nexus_start_baseline, root, target, baseline, evidence,
                                         expected_name=expected_name, handoff=handoff)
            revalidate()
            return (holds and self._scope() == scope
                    and _finish_file_observation(root, baseline, handoff, handoffs))

        return self._claim_and_submit(record, scope, native_call, ready=ready, revalidate=revalidate,
                                      expires=info["expires"] if mode == "premium" else None, before_claim=before_claim)

    def _queue_idle(self, game):
        return (self.native.only_live_mo2_instance() is True
                and self.native.download_queue_idle(game) is True)

    def retry(self, params, *, revalidate, before_claim=None):
        if set(params) != {"download_id", "expected_profile", "expected_revision"}:
            raise ValueError("Retry requires the exact prior download ID and the current profile and revision")
        prior = self._read(params["download_id"])
        if prior is None:
            raise ValueError("No tracked Nexus download exists for this ID")
        scope = self._scope()
        game, short_name, root = scope
        self._ensure_scope(prior, *scope)
        existing = self._successor(prior)
        if existing is not None:
            return self._existing(existing)
        deferred = self._download_disk_deferred(_retry_identity(prior["download_id"]), retry_of=prior["download_id"])
        if deferred is not None:
            return deferred
        if not self._queue_idle(game):
            raise ValueError("MO2's download queue must be confirmed idle before retrying. Finish or cancel unfinished downloads first.")

        target = dict(prior["target"])
        link = NexusLink(game, target["mod_id"], target["file_id"], short_name)
        native_call = None
        name = prior.get("expected_name")
        if prior["mode"] == "premium":
            info = self._premium_info(link)
            if info.get("status") in {"file_lookup_pending", "rate_limited", "busy"}:
                return _unsubmitted(info, _retry_identity(prior["download_id"]), retry_of=prior["download_id"])
            size = info["size_bytes"]
            name = info["expected_name"] or name
            if size is not None:
                if target.get("size_bytes", size) != size:
                    raise ValueError("The exact Nexus file's byte count disagrees with the original request")
                target["size_bytes"] = size
            native_call = self.native.prepare_queue(game, link.mod_id, link.file_id)
        try:
            baseline = self._wait_for_disk(capture_retry_baseline, root, target, prior["baseline"],
                                           expected_name=name)
        except IncompleteDownloadIdentity as error:
            return _unsubmitted(error.report(), _retry_identity(prior["download_id"]),
                                retry_of=prior["download_id"])
        revalidate()
        if self._scope() != scope or not current_nexus_start_root(root, baseline) or not self._queue_idle(game):
            raise ValueError("MO2's download queue or managed location changed before the retry")
        record = {"schema": 2, "download_id": _retry_identity(prior["download_id"]),
                  "previous_download_id": prior["download_id"], "mode": prior["mode"],
                  "downloads_root": prior["downloads_root"], "target": target,
                  "baseline": {key: value for key, value in baseline.items() if not key.startswith("_")},
                  "expected_name": name}

        def ready(*, handoffs=None):
            if self._scope() != scope or not self._queue_idle(game):
                return False
            handoff = {}
            holds = self._wait_for_disk(revalidate_retry_baseline, root, target, prior["baseline"], baseline,
                                         expected_name=name, handoff=handoff)
            revalidate()
            return (holds and self._scope() == scope and self._queue_idle(game)
                    and _finish_file_observation(root, baseline, handoff, handoffs))

        return self._claim_and_submit(record, scope, native_call, ready=ready, revalidate=revalidate,
                                      expires=info["expires"] if native_call is not None else None,
                                      before_claim=before_claim, retry_of=prior["download_id"])

    @staticmethod
    def _ensure_scope(record, game, short_name, root):
        target = record["target"]
        if target["game"] != game or target["game_short"] != short_name:
            raise ValueError("This Nexus download belongs to a different managed game.")
        if Path(record["downloads_root"]) != Path(root).absolute():
            raise ValueError("This Nexus download belongs to the original MO2 Downloads directory. "
                             "Restore that location to check or retry the same ID.")

    def _inspect_tracked_archive(self, record, refreshed=False, *, cancelled):
        try:
            result = inspect_nexus_archive(record["downloads_root"], record["target"], record["baseline"],
                                           cancelled=cancelled, digests=self.archive_digests,
                                           include_absence=True, expected_name=record.get("expected_name"))
        except DownloadDirectoryLimit as error:
            return error.report()
        if refreshed:
            result["_progress_recheck"] = True
        if result["status"] != "verified" or record["mode"] != "premium":
            return result

        # Archive status alone does not classify conflicting aliases of the
        # expected name. Collect the same strict proof used by pacing on this
        # worker, so a successful status need not trigger another worker.
        try:
            if self._pacing_marker() == record["download_id"]:
                proof, observed = self._observe_preceding_start(record, cancelled=cancelled)
                if (proof is not None and proof["ready"]
                        and proof["archive_key"] == result["archive"]["name"].casefold()):
                    result["_pacing_start"] = (proof, observed)
        except (OSError, ValueError, RuntimeError):
            pass  # Pacing evidence is optional for read-only archive status.
        return result

    def _pacing_for_status(self, record):
        try:
            if self._pacing_marker() == record["download_id"]:
                state = self._load_pacing(self._scope())
                if state is not None and "relocation" not in state and state["record"] == record:
                    return state
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            # A broken or concurrently changed marker cannot make this
            # read-only archive result unsafe or release a different request.
            pass
        return None

    def _remember_verified_start(self, state, proof, observed):
        if state is not None and state["submitted"] <= observed <= self.clock():
            # Preserve an earlier confirmation. An older worker result must
            # not replace the proof of the completed transfer.
            state.setdefault("confirmed", observed)
            state["evidence"] = proof
            state.pop("absent", None)
            superseded = state.pop("future", None)
            if superseded is not None:
                superseded.cancel()

    def _checked_absence(self, record, evidence, scope, handoffs):
        """Publish a terminal absence only if the worker proof and queue still agree."""
        absence = evidence.get("_absence")
        game = record["target"]["game"]
        witnesses = []
        try:
            same_absence = absence is not None and self._recheck_disk_evidence(
                revalidate_retry_baseline, record, absence, handoffs=witnesses,
                expected_name=record.get("expected_name"), raise_on_limit=True)
        except DownloadDirectoryLimit:
            raise
        except (OSError, ValueError, RuntimeError):
            same_absence = False
        if same_absence and self._scope() == scope and self._queue_idle(game):
            handoffs.extend(witnesses)
            return {
                "status": "no_archive", "queue_idle": True, "_absence": absence,
                "next_read_only_check": {"action": "snapshot", "params": {"compact": True}},
                "message": "The MO2 queue is idle and this receipt has no matching archive or partial file. "
                           "To continue a different approved request that was waiting on this one, take a fresh snapshot "
                           "and repeat that request. To try this same file again, use an explicitly approved retry.",
            }
        blocker = evidence.get("_absence_blocker")
        if blocker is not None:
            return {
                "status": "unverified", "reason": "download_identity_unverified", **blocker,
                "next_read_only_check": _download_status_check(record["download_id"]),
                "message": "The bridge could not prove this download is absent. Inspect the listed entries in MO2 Downloads "
                           "and confirm their Nexus file identities. If you independently verify an entry is unrelated and "
                           "MO2's queue is idle, you can move that entry and its matching sidecar outside Downloads. "
                           "Then check this same download ID again. Leave entries with uncertain identity in place.",
            }
        return {"status": "unverified",
                "message": "The bridge could not confirm the archive is absent. Check the same ID or inspect MO2 Downloads."}

    def status(self, params):
        params, compact = _read_options(params)
        return _archive_reply(self._tracked_status(params), compact)

    def _partial_status(self, record, evidence):
        # A single transient sample. It cannot confirm a native start, clear
        # pacing or authorize a retry. The worker's full proof stays private.
        prior = self._partial_seen
        self._partial_seen = None
        sample = evidence.get("_partial_sample")
        if not sample or not sample.get("stamp"):
            if evidence["status"] == "incomplete":
                evidence["message"] = ("Incomplete download without a confirmed partial pair. "
                                       "Inspect the exact file in MO2 before repeating any request.")
            return
        stamp = sample["stamp"]
        now = self.clock()
        size = stamp[2]
        identity = (record["download_id"], sample["name"], stamp[:2], sample["meta"])
        part = {"bytes": size, "metadata_paused": sample["paused"], "metadata_removed": sample["removed"],
                "observation": "sampled"}
        # Duration of matching observations in this process only. Neither
        # download age nor a pacing input. Lose the history on any drift.
        since = now
        if prior and prior[:2] == (identity, stamp) and now >= prior[2]:
            since = prior[3]
        part["observed_seconds"] = int(now - since)
        self._partial_seen = (identity, stamp, now, since)
        if prior and prior[0] == identity and now > prior[2]:
            if prior[1] == stamp:
                if now - prior[2] < 1:
                    self._partial_seen = prior  # Don't diagnose an immediate repeat.
                else:
                    part.update(observation="no_growth_observed", interval_seconds=int(now - prior[2]))
            elif size > prior[1][2]:
                part.update(observation="growth_observed", interval_seconds=round(now - prior[2], 3))
        evidence["partial"] = part
        expected = record["target"].get("size_bytes")
        if expected and size > expected:
            part["reason"] = "size_exceeded"
            evidence["message"] = ("This partial exceeds the expected file size. "
                                   "Inspect its identity in MO2. Do not resubmit it.")
        elif not size or sample["paused"] is not False or sample["removed"] is not False:
            part["reason"] = ("metadata_removed" if sample["removed"] is True else
                              "metadata_paused" if sample["paused"] is True else
                              "empty_partial" if not size else "metadata_uncertain")
            evidence["message"] = ("This partial cannot confirm a start. Inspect the row in MO2 Downloads. "
                                   "Check this ID after its state changes. Do not resubmit or delete it.")
        elif part["observation"] == "no_growth_observed":
            part["reason"] = "no_growth_observed"
            evidence["message"] = ("No growth observed between checks. Inspect MO2 Downloads. "
                                   "This does not prove a stall or cancellation.")

    def _tracked_status(self, params):
        if set(params) != {"download_id"}:
            raise ValueError("Check one exact Nexus download ID")
        download_id = params["download_id"]
        record = self._read(download_id)
        if record is None:
            raise ValueError("No tracked Nexus download exists for this ID")
        scope = self._scope()
        self._ensure_scope(record, *scope)
        result = self._existing(record)
        if result["status"] == "superseded":
            abandoned = self.checks.pop(download_id, None)
            if abandoned is not None:
                abandoned.cancel()
            return result
        deferred = self._archive_read_deferred(result)
        if deferred is not None:
            return deferred
        future = self.checks.get(download_id)
        deferred = self._disk_read_deferred(future, result, "nexus_download_status", {"download_id": download_id})
        if deferred is not None:
            return deferred
        refresh = None
        if future is not None and future.done():
            del self.checks[download_id]
            witnesses = []
            timings = {}
            self._archive_phase("collecting-nexus-evidence")
            collecting = time.perf_counter_ns()
            try:
                observed, observed_at, background_ms = future.result()
                timings["background_verification"] = background_ms
                evidence = self._check_tracked_delivery(record, scope, observed, observed_at, witnesses)
            except DownloadDirectoryLimit as error:
                self.archive_digests.invalidate_evidence()
                witnesses.clear()
                evidence = error.report()
            except _DownloadDiskTimeout:
                result.pop("next_read_only_check", None)
                return dict(result, status="unverified", reason="archive_recheck_timeout",
                            message="Final archive check timed out. Inspect Downloads and check this same ID "
                                    "when the disk is idle. Do not queue another download.")
            except _DownloadDiskInterrupted:
                return (self._archive_read_deferred(result)
                        or self._archive_check_response(result, "unverified", "Archive verification was interrupted. "
                                                        "Check this same download ID again."))
            except Exception:
                evidence = {"status": "unverified",
                            "message": "The download evidence could not be verified. Inspect the same MO2 download before retrying."}
            deferred = self._archive_read_deferred(result)
            if deferred is not None:
                return deferred
            self._ensure_scope(record, *self._scope())
            result = self._existing(record)
            if result["status"] == "superseded":
                return result
            if "_refresh" not in evidence:
                state = (self._pacing_for_status(record)
                         if "_pacing_start" in evidence or evidence["status"] == "no_archive" else None)
                idle = evidence["status"] != "no_archive" or self._queue_idle(record["target"]["game"])
                # Preserve the full handoff for evidence that can unblock a
                # subsequent native download. Optimize observation only.
                report_only = state is None and evidence["status"] != "no_archive"
                timings["delivery_evidence"] = _elapsed_ms(collecting)
                self._archive_phase("rechecking-nexus-result")
                rechecking = time.perf_counter_ns()
                try:
                    current = idle and current_nexus_handoffs(witnesses, read_only=report_only, raise_on_limit=True)
                except DownloadDirectoryLimit as error:
                    self.archive_digests.invalidate_evidence()
                    result.pop("next_read_only_check", None)
                    return dict(result, **error.report())
                if not current:
                    if evidence["status"] == "verified":
                        self.archive_digests.invalidate_evidence()
                    if (evidence.get("_progress_blocker")
                            or evidence["status"] in {"waiting", "metadata_only", "incomplete", "ambiguous"}):
                        evidence = {"_refresh": "progress_changed"}
                    else:
                        evidence = {"status": "unverified", "message": "Download files changed before delivery. Check this same ID again."}
                timings["gui_file_recheck"] = _elapsed_ms(rechecking)
            if evidence.get("_refresh") is not None:
                refresh = evidence["_refresh"]
                if refresh == "progress_changed" and observed.get("_progress_recheck"):
                    # Recheck once for genuine progress. An ordinary locked sidecar
                    # can stay unprovable indefinitely. Never infer absence from it.
                    result.pop("next_read_only_check", None)
                    return dict(result, status="unverified", reason="download_identity_unverified",
                                message="Downloads changed or metadata could not be read. Inspect MO2 Downloads "
                                        "and check this ID again once the files are stable and readable.")
                future = None
            else:
                self._partial_status(record, evidence)
                if "_pacing_start" in evidence:
                    self._remember_verified_start(state, *evidence["_pacing_start"])
                if evidence["status"] == "no_archive" and state is not None:
                    state["absent"] = evidence["_absence"]
                if evidence["status"] == "verified" or evidence.get("coverage") == "incomplete":
                    result.pop("next_read_only_check", None)
                return dict(result, **{key: value for key, value in evidence.items() if not key.startswith("_")},
                            archive_timings_ms=timings)
        if future is None and not self._schedule_archive_check(
                self.checks, download_id, _MAX_CHECKS, self._inspect_tracked_archive, record,
                refresh == "progress_changed"):
            return self._archive_check_response(
                result, "busy", "Collect already-started download checks, then check this same ID again.",
                reason="archive_check_capacity")
        if refresh is not None:
            message = ("The previous observation expired. Checking this same download ID again."
                       if refresh == "result_expired" else
                       "Download progress changed. Checking this same download ID again.")
            return self._archive_check_response(result, "checking_archive", message, reason=refresh,
                                                work=self.checks[download_id])
        return self._archive_check_response(
            result, "checking_archive", "Checking this exact file in MO2's Downloads directory.",
            work=self.checks[download_id], repeated=future is not None)

    def _check_tracked_delivery(self, record, scope, evidence, observed_at, handoffs):
        if self._result_expired(observed_at):
            return {"_refresh": "result_expired"}
        if evidence["status"] == "verified":
            if not self._recheck_disk_evidence(revalidate_verified_archive, record, evidence,
                                               handoffs=handoffs, raise_on_limit=True):
                self.archive_digests.invalidate_evidence()
                return {"status": "unverified", "message": "The archive changed after verification. Check this same download ID again."}
        elif evidence["status"] in {"waiting", "metadata_only", "incomplete", "ambiguous"}:
            if evidence["status"] in {"waiting", "metadata_only"} and self._queue_idle(record["target"]["game"]):
                absence = self._checked_absence(record, evidence, scope, handoffs)
                if ("blockers" in absence
                        and not self._recheck_disk_evidence(revalidate_existing_archive, record, evidence,
                                                            handoffs=handoffs, raise_on_limit=True)):
                    return {"_refresh": "progress_changed"}
                if "blockers" in absence:
                    absence["_progress_blocker"] = True
                evidence = absence
            elif not self._recheck_disk_evidence(revalidate_existing_archive, record, evidence,
                                                 handoffs=handoffs, raise_on_limit=True):
                return {"_refresh": "progress_changed"}
        return {"_refresh": "result_expired"} if self._result_expired(observed_at) else evidence
