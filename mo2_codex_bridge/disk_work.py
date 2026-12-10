"""Admission for expensive bridge-owned file work in one MO2 instance.

The GUI thread is the sole admission owner. Workers report completion
through their futures. A cancellation request alone never clears a slot.
"""

from datetime import datetime, timezone
from time import monotonic

PRIORITY_DRAIN_MS = 1500


def defer_disk_read(result, action, params):
    return {**result, "status": "deferred", "reason": "disk_work_busy",
            "message": "Another bridge storage operation is active. Repeat this exact read when it finishes.",
            "next_read_only_check": {"action": action, "params": dict(params)}}


class DiskWork:
    def __init__(self, archive_worker_active):
        self._archive_worker_active = archive_worker_active
        self.optional_future = None
        self.nexus_recheck = None
        self.priority_action = None
        self._last_contention = None

    @property
    def optional_active(self):
        if self.optional_future is not None and self.optional_future.done():
            self.optional_future = None
        return self.optional_future is not None

    @property
    def recheck_active(self):
        if self.nexus_recheck is not None and self.nexus_recheck.done():
            self.nexus_recheck = None
        return self.nexus_recheck is not None

    def workers_idle(self):
        return not (self.optional_active or self.recheck_active or self._archive_worker_active())

    def read_available(self):
        return self.priority_action is None and self.workers_idle()

    def reserve(self, action):
        if self.priority_action is not None:
            raise RuntimeError("A priority bridge storage operation already owns admission")
        self.priority_action = action

    def release(self):
        self.priority_action = None

    def active_workers(self):
        return {"optional_read_active": self.optional_active,
                "nexus_recheck_active": self.recheck_active,
                "archive_worker_active": self._archive_worker_active()}

    def record_contention(self, workers, started, outcome):
        self._last_contention = {
            "priority_action": self.priority_action,
            "workers": tuple(name.removesuffix("_active") for name, active in workers.items() if active),
            "outcome": outcome,
            "duration_ms": round((monotonic() - started) * 1000),
            "finished_at_utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        }

    def describe(self):
        record = self._last_contention
        return {"priority_action": self.priority_action, **self.active_workers(),
                "last_contention": None if record is None else {**record, "workers": list(record["workers"])}}
