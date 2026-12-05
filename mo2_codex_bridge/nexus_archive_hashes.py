"""Share stable payload digests without sharing request-specific download evidence."""
from collections import OrderedDict
from concurrent.futures import Future
from threading import Lock


_CAPACITY = 32
_RETENTION_SECONDS = 300
_WAIT_SECONDS = 0.05


class ArchiveDigests:
    """A session-local cache keyed by evidence gathered from pinned file handles."""

    def __init__(self, clock):
        self._clock = clock
        self._lock = Lock()
        self._completed = OrderedDict()
        self._pending = {}

    def invalidate_pending(self):
        """Detach old work so a fresh launch generation can start its own hash."""
        with self._lock:
            self._pending.clear()

    def invalidate_evidence(self):
        """Discard hashes when the filesystem reports changes despite matching file facts."""
        with self._lock:
            self._completed.clear()
            self._pending.clear()

    def resolve(self, key, compute, check_cancelled):
        with self._lock:
            check_cancelled()
            cached = self._completed.pop(key, None)
            if cached is not None:
                digest, completed = cached
                if 0 <= self._clock() - completed < _RETENTION_SECONDS:
                    self._completed[key] = cached
                    return digest
            future = self._pending.get(key)
            owns_hash = future is None
            if owns_hash:
                future = Future()
                self._pending[key] = future

        if not owns_hash:
            while not future.done():
                check_cancelled()
                try:
                    future.result(timeout=_WAIT_SECONDS)
                except TimeoutError:
                    pass
            check_cancelled()
            return future.result()

        try:
            digest = compute()
            check_cancelled()
            with self._lock:
                if self._pending.get(key) is future:
                    self._completed[key] = (digest, self._clock())
                    if len(self._completed) > _CAPACITY:
                        self._completed.popitem(last=False)
            future.set_result(digest)
            return digest
        except BaseException as error:
            future.set_exception(error)
            raise
        finally:
            with self._lock:
                if self._pending.get(key) is future:
                    del self._pending[key]
