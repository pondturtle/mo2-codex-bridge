"""Bounded in-memory results with durable, non-expiring mutation deduplication.

Read receipts expire. A mutation claim is durable BEFORE enqueue and never
automatically deleted. Incomplete claims survive restart as recovery-required,
never as executable work. The on-disk ledger is intentionally not RAM bounded.
"""
import hashlib
import json
import os
import re
import threading
import time
from collections.abc import MutableMapping
from pathlib import Path

from .common import atomic_write, contained_path

TERMINAL = {"done", "failed"}
READ_LIMIT = 128
MUTATION_LIMIT = 64
READ_TTL = 300
MUTATION_TTL = 1800
CACHE_BYTES = 8 * 1024 * 1024
RECEIPT_BYTES = 128 * 1024
_DETAIL_JOURNAL_BYTES = 2 * 1024 * 1024
_BACKUP_ID = re.compile(r"[0-9]{8}-[0-9]{6}-[a-f0-9]{8}")
_SHA256 = re.compile(r"[a-f0-9]{64}")
_REMOVAL_RECOVERY_FLAGS = ("payload_backup_created", "restoring_mod_files_requires_user_backup")
_RESULT_FLAGS = ("native_request_attempted", "plugin_lists_verified", "payload_verified", "no_op", "new_download_submitted", "persisted", "modlist_persisted", "exact_match", "installed", "removed", "active", "resumed",
                 "previous_mod_preserved", "previous_mod_active", "update_activated", "pending",
                 "changes_may_have_occurred", "verified", "external_references_changed", *_REMOVAL_RECOVERY_FLAGS)
_RESULT_TEXT = ("reason", "download_id", "previous_download_id", "status", "name", "mod", "plugin", "previous_mod", "payload_sha256", "archive_sha256",
                "original_job_id", "original_backup_id", "resume_job_id", "resume_backup_id")
_FAILURE_FLAGS = ("model_refresh_required", "checkpoint_invalidation_failed", "changes_may_have_occurred", "automatic_rollback_attempted", "error_recorded",
                  *_REMOVAL_RECOVERY_FLAGS)
_FAILURE_TEXT = ("reverse_rename_blocked", "detail", "refresh_phase", "next_step", "phase", "reason", "error_type", "stage", "original_job_id", "original_backup_id",
                 "resume_job_id", "resume_backup_id")
_NEXUS_PHASES = {
    "collecting-nexus-evidence": "Checking the saved download observation and the current Downloads folder.",
    "rechecking-nexus-result": "Checking that the archive and metadata still match before returning the result.",
}
_OPERATION_PHASES = {
    "nexus_find_archive": _NEXUS_PHASES,
    "nexus_download_status": _NEXUS_PHASES,
    "remove_mod": {
        "validating-removal-target": "Checking the mod folder before native removal.",
        "removing-mod": "Waiting for MO2 to remove the mod.",
        "refreshing-after-removal": "Waiting for MO2 to refresh its mod and plugin models.",
        "verifying-removal-saved-state": "Verifying the saved mod and plugin lists.",
    },
    "inspect_staged_update": {
        "checking-staged-receipt": "Checking the original update receipt, backup, and current profile.",
        "verifying-staged-payload": "Verifying the existing staged files.",
        "rechecking-staged-evidence": "Checking that the verified stage and profile are still current.",
    },
    "resume_staged_update": {
        "checking-staged-receipt": "Checking the original update receipt, backup, and approved profile.",
        "verifying-staged-payload": "Rechecking the existing staged files before activation.",
        "rechecking-staged-evidence": "Checking that the verified stage and approval are still current.",
    },
}


class SubmissionQueueFull(ValueError):
    """The request ID was checked and no job was reserved."""


class WritePermissionDenied(ValueError):
    """A new write was refused before its job was reserved."""


def request_fingerprint(action, params):
    encoded = json.dumps({"action": action, "params": params}, sort_keys=True,
                         ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _completion(job):
    """Report the operation separately from durable receipt storage or downstream effects."""
    action = job['action']
    if job['status'] == 'failed':
        failure = job.get('failure') or {}
        entered = (failure.get('phase') not in ('preflight', 'queued', 'backup')
                   and failure.get('reason') not in ('zip_activation_capacity_exceeded',
                                                     'zip_activation_directory_unverified'))
        possible = failure.get('changes_may_have_occurred') is not False
        return {'requested': action, 'attempted': entered, 'outcome': 'unconfirmed' if possible else 'refused',
                'saved': 'unverified' if possible else 'not_claimed'}
    data = job.get('result')
    data = data if isinstance(data, dict) else {}
    state, saved = 'completed', 'unverified'
    if data.get('no_op') is True:
        state = 'no_op'
    if action in ('nexus_download', 'nexus_download_retry'):
        # Returning an existing ID or a manual URL is not a new transfer.
        state = 'not_submitted' if data.get('new_download_submitted') is False else 'check_download_status'
        return {'requested': action, 'attempted': data.get('native_request_attempted') is True,
                'outcome': state, 'saved': 'not_applicable'}
    elif action == 'installer_choose':
        state, saved = 'check_parent_job', 'not_applicable'
    elif data.get('installed') is False or data.get('changes_may_have_occurred') is True:
        state = 'unconfirmed'
    elif data.get('plugin_lists_verified') is False:
        state, saved = 'partial', 'modlist_only'
    elif data.get('verified_profiles') and data.get('mod_files_verified') is True:
        saved = 'affected_profiles'
    elif data.get('recovery_verified') is True and action in ('write_config', 'restore_config'):
        saved = 'config'
    elif data.get('persisted') is True or data.get('plugin_lists_verified') is True:
        saved = 'listed_files'
    elif data.get('modlist_persisted') is True:
        saved = 'modlist'
    if data.get('installed') is True and state == 'completed' and data.get('active') is False:
        state = 'staged'
    return {'requested': action, 'attempted': state != 'no_op',
            'outcome': state, 'saved': saved}


def public_job(job, *, clock=time.monotonic):
    # Capture the phase and its start time from the same observation while the
    # GUI thread may be entering the next phase or completing the job.
    job = job.copy()
    result = {key: value for key, value in job.items()
              if key not in {"params", "created", "finished"} and not key.startswith("_")}
    # A cold replay must use the recorded verdict. Never infer one from a
    # compact or legacy receipt which may lack crucial original evidence.
    if job.get("_mutation") and "params" in job and job.get("status") in TERMINAL:
        result["completion"] = _completion(job)
    if job.get("status") == "running" and "_operation_phase" in job:
        phase, started = job["_operation_phase"]
        result["operation_phase"] = {
            "name": phase,
            "message": _OPERATION_PHASES[job["action"]][phase],
            "elapsed_ms": _elapsed_ms(started, clock()),
            "next_read_only_check": {"tool": "mo2_job", "params": {"job_id": job["job_id"]}},
        }
    return result


def _elapsed_ms(started, finished):
    return round(max(0.0, finished - started) * 1000, 3)


def _unique_pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("Duplicate mutation receipt metadata key")
        result[key] = value
    return result


def receipt_path(root, job_id):
    if not isinstance(job_id, str) or not job_id or len(job_id) > 80:
        raise ValueError("Invalid request ID")
    if root.is_symlink() or (hasattr(root, "is_junction") and root.is_junction()):
        raise ValueError("Linked mutation receipt store refused")
    key = hashlib.sha256(job_id.encode("utf-8")).hexdigest()
    return contained_path(root, key[:2] + "/" + key + ".json")


def _decode_receipt(raw, job_id):
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)
    if (not isinstance(value, dict) or type(value.get("schema")) is not int or value["schema"] != 1
            or value.get("job_id") != job_id
            or not isinstance(value.get("fingerprint"), str) or len(value["fingerprint"]) != 64
            or any(c not in "0123456789abcdef" for c in value["fingerprint"])
            or not isinstance(value.get("action"), str)
            or value.get("state") not in {"claimed", "terminal"}):
        raise ValueError("Mutation receipt identity is invalid; refusing request ID reuse")
    if "backup_id" in value and (
            not isinstance(value["backup_id"], str) or not _BACKUP_ID.fullmatch(value["backup_id"])):
        raise ValueError("Mutation receipt backup ID is invalid; refusing request ID reuse")
    if value["state"] == "terminal":
        outcome = value.get("outcome")
        if (not isinstance(outcome, dict) or outcome.get("job_id") != job_id
                or outcome.get("action") != value["action"] or outcome.get("status") not in TERMINAL):
            raise ValueError("Mutation receipt outcome is invalid; refusing request ID reuse")
        if outcome.get("receipt_compacted") is True:
            key = "result" if outcome["status"] == "done" else "failure"
            summary = outcome.get(key)
            backup_id = value.get("backup_id")
            if (not isinstance(summary, dict) or summary.get("receipt_compacted") is not True
                    or outcome.get("backup_id") != backup_id or summary.get("backup_id") != backup_id):
                raise ValueError("Compact mutation receipt identity is invalid; refusing request ID reuse")
            if "receipt_details" in summary:
                journal = "result.json" if key == "result" else "error.json"
                detail_hash = summary.get("receipt_details_sha256")
                if (backup_id is None or summary["receipt_details"] != {"backup_id": backup_id, "file": journal}
                        or not isinstance(detail_hash, str) or not _SHA256.fullmatch(detail_hash)):
                    raise ValueError("Compact mutation receipt backup link is invalid; refusing request ID reuse")
    return value


def _short_fields(value, flags, text):
    if not isinstance(value, dict):
        return {}
    fields = {key: value[key] for key in flags if type(value.get(key)) is bool}
    fields.update({key: value[key] for key in text if isinstance(value.get(key), str)
                   and len(value[key].encode("utf-8")) <= 256})
    return fields


def _compact_result(action, result):
    fields = _short_fields(result, _RESULT_FLAGS, _RESULT_TEXT)
    if not isinstance(result, dict):
        return fields
    if action == "rename_mod":
        warning = _short_fields(result.get("recovery"), (), ("reverse_rename_blocked",))
        if warning:
            fields["recovery"] = warning
    residual = result.get("residual_inactive_plugins")
    if result.get("plugin_lists_verified") is False and isinstance(residual, dict):
        fields["verified_plugin_files"] = []
        if result.get("verified_mod_files") == ["modlist.txt"]:
            fields["verified_mod_files"] = ["modlist.txt"]
        fields.update(_short_fields(result, ("audit_recorded",), ("job_id", "warning")))
        # A Windows filename may exceed the ordinary short field byte limit.
        # Never truncate an identity or copy unbounded follow-up arguments.
        mod = result.get("mod")
        if isinstance(mod, str) and len(mod) <= 255:
            fields["mod"] = mod
        check = result.get("next_read_only_check")
        params = check.get("params") if isinstance(check, dict) else None
        profile = params.get("expected_profile") if isinstance(params, dict) else None
        if isinstance(profile, str) and 0 < len(profile) <= 255:
            fields["next_read_only_check"] = {
                "action": "profile_state_diff", "params": {"expected_profile": profile, "compact": True}}
        count = residual.get("count")
        if type(count) is int and count > 0:
            examples = residual.get("examples")
            sample = ([name for name in examples[:min(5, count)] if isinstance(name, str) and 0 < len(name) <= 255]
                      if isinstance(examples, list) else [])
            fields["residual_inactive_plugins"] = {
                "count": count, "examples": sample, "omitted": count - len(sample)}
    verified = result.get("verified_files")
    if (isinstance(verified, list) and len(verified) <= 16
            and all(isinstance(name, str) and len(name.encode("utf-8")) <= 128 for name in verified)):
        fields["verified_files"] = verified
    if action == "set_plugin_order":
        for key in ("requested", "actual"):
            order = result.get(key)
            if isinstance(order, list) and all(isinstance(name, str) for name in order):
                encoded = json.dumps(order, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                fields[key + "_count"] = len(order)
                fields[key + "_order_sha256"] = hashlib.sha256(encoded).hexdigest()
    return fields


def _archive_effects(details, fields):
    """Keep only bounded facts about effects. Never equate a returned setter with a save."""
    def identity(row, key):
        value = row.get(key) if isinstance(row, dict) else None
        return value if isinstance(value, str) and 0 < len(value) <= 255 else None

    staged = details.get("staged_mod")
    name = identity(staged, "name")
    names = []
    if name:
        names.append(name)
        fields["staged_mod"] = {"name": name, **_short_fields(staged, ("active_when_staged",), ())}
    observations = details.get("observed_activation")
    if isinstance(observations, dict):
        observed = {}
        for role in ("original", "replacement", "installed"):
            row = observations.get(role)
            target = identity(row, "name")
            if target:
                if target not in names:
                    names.append(target)
                active = row.get("active")
                observed[role] = {"name": target, "active": active if type(active) is bool else None}
        if observed:
            fields["observed_activation"] = observed
    if names:
        fields["next_read_only_check"] = {"action": "inventory", "params": {"kind": "mods", "names": names}}
    steps = details.get("completed_steps")
    if isinstance(steps, list) and steps and isinstance(steps[-1], dict):
        last = steps[-1]
        effect = _short_fields(last, ("active", "previous_still_active", "native_remove_returned"), ())
        for key in ("installed", "mod", "created"):
            value = identity(last, key)
            if value:
                effect[key] = value
        if type(last.get("priority")) is int:
            effect["priority"] = last["priority"]
        if effect:
            fields["last_completed_step"] = effect


def _failure_summary(details):
    fields = _short_fields(details, _FAILURE_FLAGS, _FAILURE_TEXT)
    if isinstance(details, dict):
        for key in ("source_bytes", "limit_bytes", "unpacked_bytes"):
            if type(details.get(key)) is int and details[key] >= 0:
                fields[key] = details[key]
        _archive_effects(details, fields)
        wait = details.get("refresh_wait")
        if isinstance(wait, dict):
            summary = _short_fields(wait, ("callback_observed", "timer_fired", "queued"), ("outcome",))
            for key in ("elapsed_ms", "budget_ms", "callback_ms", "first_timer_ms", "early_wakes"):
                if type(wait.get(key)) in (int, float) and 0 <= wait[key] <= 2**53:
                    summary[key] = wait[key]
            fields["refresh_wait"] = summary
    return fields


def _compact_failure(action, outcome):
    failure = outcome.get("failure")
    failure = failure if isinstance(failure, dict) else {}
    fields = _failure_summary(failure)
    message = failure.get("message", outcome.get("error"))
    if isinstance(message, str):
        encoded = message.encode("utf-8")
        fields["message"] = message if len(encoded) <= 384 else encoded[:381].decode("utf-8", "ignore") + "..."
    recovery = _failure_summary(failure.get("recovery_details"))
    if recovery:
        fields["recovery_details"] = recovery
    completed = failure.get("completed_result")
    if isinstance(completed, dict):
        fields["completed_result"] = _compact_result(action, completed)
    return fields


class JobStore(MutableMapping):
    def __init__(self, data, initial=None, *, clock=time.monotonic, read_limit=READ_LIMIT,
                 mutation_limit=MUTATION_LIMIT, byte_limit=CACHE_BYTES,
                 read_ttl=READ_TTL, mutation_ttl=MUTATION_TTL):
        self.root = Path(data) / "mutation-receipts"
        self.cache = dict(initial or {})
        self.clock = clock
        self.read_limit, self.mutation_limit = read_limit, mutation_limit
        self.byte_limit, self.read_ttl, self.mutation_ttl = byte_limit, read_ttl, mutation_ttl
        self.lock = threading.RLock()

    def __getitem__(self, key):
        value = self.get(key)
        if value is None:
            raise KeyError(key)
        return value

    def __setitem__(self, key, value):
        self.cache[key] = value

    def __delitem__(self, key):
        # Removing a cache entry never removes a durable mutation identity.
        del self.cache[key]

    def __iter__(self):
        return iter(self.cache)

    def __len__(self):
        return len(self.cache)

    def report_phase(self, job, phase):
        """Set a bounded progress indicator for the active job only."""
        if job is None or not isinstance(phase, str):
            return
        with self.lock:
            if (job.get("status") == "running" and self.cache.get(job.get("job_id")) is job
                    and phase in _OPERATION_PHASES.get(job.get("action"), {})):
                previous = job.get("_operation_phase")
                if previous is not None and previous[0] == phase:
                    return
                now = self.clock()
                self._finish_phase(job, now)
                job["_operation_phase"] = (phase, now)

    @staticmethod
    def _finish_phase(job, now):
        previous = job.pop("_operation_phase", None)
        if previous is not None:
            phase, started = previous
            finished = job.get("phase_timings_ms", {})
            elapsed = round(finished.get(phase, 0) + _elapsed_ms(started, now), 3)
            job["phase_timings_ms"] = {**finished, phase: elapsed}

    def finish_phase(self, job):
        """Record the last operation phase before terminal audit and receipt I/O."""
        with self.lock:
            if self.cache.get(job.get("job_id")) is job:
                self._finish_phase(job, self.clock())

    def _file(self, job_id):
        return receipt_path(self.root, job_id)

    def cached_for_recovery(self, job_id):
        # The recovery reader independently checks the durable receipt.
        # Ordinary polling and submission deduplication still use get().
        with self.lock:
            self.prune()
            return self.cache.get(job_id)

    def _read(self, job_id):
        path = self._file(job_id)
        if not path.exists():
            return None
        if not path.is_file() or path.stat().st_size > RECEIPT_BYTES:
            raise ValueError("Mutation receipt unreadable or too large; refusing request ID reuse")
        with path.open("rb") as stream:
            raw = stream.read(RECEIPT_BYTES + 1)
        if len(raw) > RECEIPT_BYTES:
            raise ValueError("Mutation receipt exceeds its size limit")
        return _decode_receipt(raw, job_id)

    def get(self, job_id, default=None):
        with self.lock:
            self.prune()
            if job_id in self.cache:
                return self.cache[job_id]
            receipt = self._read(job_id)
            if receipt is None:
                return default
            if receipt["state"] == "terminal":
                return dict(receipt["outcome"], _fingerprint=receipt["fingerprint"], _mutation=True)
            # No running job is recreated after a restart. New clients surface
            # this unknown state before attempting any installer interaction.
            recovery = dict(receipt.get("recovery", {}))
            message = "This mutation has no durable terminal receipt. Inspect recovery backups and audit; do not resubmit."
            if "backup_id" in receipt:
                try:
                    self._verify_backup_link(receipt)
                except (OSError, ValueError):
                    recovery.pop("backup_id", None)
                    message = "This mutation has no durable terminal receipt and its backup link cannot be verified. Do not resubmit."
                else:
                    recovery["backup_id"] = receipt["backup_id"]
            return {**recovery, "job_id": job_id, "action": receipt["action"], "status": "unknown",
                    "pending": True, "recovery_required": True, "message": message,
                    "_fingerprint": receipt["fingerprint"], "_mutation": True}

    def lookup(self, job_id, action, params):
        with self.lock:
            previous = self.get(job_id)
            if previous is not None:
                fingerprint = previous.get("_fingerprint") or request_fingerprint(previous["action"], previous["params"])
                if fingerprint != request_fingerprint(action, params):
                    raise ValueError("Request ID already belongs to another operation")
            return previous

    def reserve(self, job, *, mutation):
        with self.lock:
            if self.lookup(job["job_id"], job["action"], job["params"]) is not None:
                raise ValueError("Request ID already reserved")
            job["_fingerprint"] = request_fingerprint(job["action"], job["params"])
            job["_mutation"] = mutation
            if mutation:
                claim = {"schema": 1, "job_id": job["job_id"], "action": job["action"],
                         "fingerprint": job["_fingerprint"], "state": "claimed"}
                path = self._file(job["job_id"])
                path.parent.mkdir(parents=True, exist_ok=True)
                raw = json.dumps(claim, sort_keys=True).encode("utf-8")
                with path.open("xb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                if path.read_bytes() != raw:
                    raise OSError("Mutation claim readback failed; no work enqueued")
            self.cache[job["job_id"]] = job

    def _backup_link_path(self, backup_id):
        root = self.root.parent / "backups"
        if not _BACKUP_ID.fullmatch(backup_id) or root.is_symlink() or (
                hasattr(root, "is_junction") and root.is_junction()):
            raise ValueError("Invalid recovery backup path")
        return contained_path(root, f"{backup_id}/job.json")

    @staticmethod
    def _backup_link_bytes(receipt):
        link = {key: receipt[key] for key in ("schema", "job_id", "action", "backup_id")}
        return json.dumps(link, sort_keys=True).encode("utf-8")

    def _verify_backup_link(self, receipt):
        path = self._backup_link_path(receipt["backup_id"])
        expected = self._backup_link_bytes(receipt)
        if not path.is_file():
            raise OSError("Recovery backup link readback failed")
        with path.open("rb") as stream:
            if stream.read(len(expected) + 1) != expected:
                raise OSError("Recovery backup link readback failed")

    def link_backup(self, job, backup):
        """Persist both identities before dispatch permits a native change."""
        with self.lock:
            job_id = job["job_id"]
            if self.cache.get(job_id) is not job or job["status"] != "running" or not job["_mutation"]:
                raise ValueError("Only the active mutation may link a recovery backup")
            prior = self._read(job_id)
            if (prior is None or prior["state"] != "claimed" or "backup_id" in prior
                    or prior["action"] != job["action"] or prior["fingerprint"] != job["_fingerprint"]):
                raise ValueError("Mutation claim changed before the recovery backup was linked")
            reverse_path = self._backup_link_path(backup.name)
            if reverse_path.parent != backup.resolve():
                raise ValueError("Recovery backup is outside the expected directory")
            linked = dict(prior, backup_id=backup.name)
            # A crash between these writes happens before any native change.
            with reverse_path.open("xb") as stream:
                stream.write(self._backup_link_bytes(linked))
                stream.flush()
                os.fsync(stream.fileno())

            def guard():
                self._verify_backup_link(linked)
                if self._read(job_id) != prior:
                    raise ValueError("Mutation claim changed during recovery link staging")

            raw = json.dumps(linked, sort_keys=True).encode("utf-8")
            atomic_write(self._file(job_id), raw, before_replace=guard)
            if self._read(job_id) != linked:
                raise OSError("Mutation receipt backup link readback failed")
            self._verify_backup_link(linked)

    def _verified_detail_journal(self, prior, outcome, key):
        """Advertise details only if the corresponding bounded backup journal agrees."""
        backup_id = prior.get("backup_id")
        details = outcome.get(key)
        if backup_id is None or not isinstance(details, dict):
            return None
        filename = "result.json" if key == "result" else "error.json"
        try:
            # Use the same non-linked, stable file read as the recovery tools.
            from .nexus_archive import _stable_read
            self._verify_backup_link(prior)
            path = contained_path(self.root.parent / "backups", f"{backup_id}/{filename}")
            with _stable_read(path, _DETAIL_JOURNAL_BYTES) as (stream, size):
                raw = stream.read(size + 1)
                if len(raw) != size:
                    return None
                journal = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)
            expected = dict(details)
            if expected.get("backup_id") != backup_id:
                return None
            # These job/audit fields can be added after the operation wrote its journal.
            if outcome.get("audit_recorded") is False:
                expected.pop("audit_recorded", None)
                expected.pop("audit_error", None)
            if key == "result":
                if (prior["action"] in ("update_archive", "set_mod_active")
                        and expected.get("job_id") == prior["job_id"]):
                    del expected["job_id"]
                matches = journal == {"action": prior["action"], "result": expected}
            else:
                if expected.get("error_recorded") is False:
                    return None
                if expected.get("error_recorded") is True:
                    del expected["error_recorded"]
                if isinstance(journal, dict):
                    for field, added in (("job_id", prior["job_id"]), ("pending", False)):
                        if field not in journal and expected.get(field) == added:
                            expected.pop(field, None)
                matches = journal == expected
            if matches:
                self._verify_backup_link(prior)
                return {"backup_id": backup_id, "file": filename}, hashlib.sha256(raw).hexdigest()
        except (OSError, ValueError, RecursionError):
            pass
        return None

    def _compact_terminal(self, prior, outcome):
        """Retain the known terminal verdict even when its full result cannot fit."""
        result = {key: outcome[key] for key in ("job_id", "action", "status")}
        if "completion" in outcome:
            result["completion"] = outcome["completion"]
        key = "result" if outcome["status"] == "done" else "failure"
        fields = (_compact_result(prior["action"], outcome.get(key)) if key == "result"
                  else _compact_failure(prior["action"], outcome))
        result["receipt_compacted"] = fields["receipt_compacted"] = True
        if "backup_id" in prior:
            result["backup_id"] = fields["backup_id"] = prior["backup_id"]
        source = self._verified_detail_journal(prior, outcome, key)
        if source is not None:
            fields["receipt_details"], fields["receipt_details_sha256"] = source
        else:
            fields["receipt_details_unavailable"] = True
        result[key] = fields
        return result

    def complete(self, job):
        with self.lock:
            if job.get("status") not in TERMINAL:
                return
            job["finished"] = self.clock()
            self._finish_phase(job, job["finished"])
            if job.get("_mutation"):
                try:
                    prior = self._read(job["job_id"])
                    if prior is None or prior["fingerprint"] != job["_fingerprint"]:
                        raise ValueError("Mutation claim changed before completion")
                    outcome = public_job(job)
                    final = dict(prior, state="terminal", outcome=outcome)
                    raw = json.dumps(final, ensure_ascii=False, sort_keys=True).encode("utf-8")
                    if len(raw) > RECEIPT_BYTES:
                        final["outcome"] = self._compact_terminal(prior, outcome)
                        raw = json.dumps(final, ensure_ascii=False, sort_keys=True,
                                         separators=(",", ":")).encode("utf-8")
                        if len(raw) > RECEIPT_BYTES:
                            raise ValueError("Compact terminal mutation receipt exceeds its size limit")
                    def guard():
                        current = self._read(job["job_id"])
                        if current != prior:
                            raise ValueError("Mutation claim changed during receipt staging")
                    atomic_write(self._file(job["job_id"]), raw, before_replace=guard)
                    if final["outcome"].get("receipt_compacted") is True and self._read(job["job_id"]) != final:
                        raise OSError("Compact terminal mutation receipt failed readback verification")
                    job["receipt_recorded"] = True
                except Exception as error:
                    # The initial durable claim still prevents reexecution.
                    job.update(receipt_recorded=False, receipt_error=f"{type(error).__name__}: {error}")
                    if isinstance(job.get("failure"), dict):
                        job["failure"].update(receipt_recorded=False, receipt_error=job["receipt_error"])
                    if isinstance(job.get("result"), dict):
                        job["result"] = dict(job["result"], receipt_recorded=False, receipt_error=job["receipt_error"])
            job["_retained_size"] = len(json.dumps(job, ensure_ascii=False, default=str).encode("utf-8"))
            if job["_retained_size"] > self.byte_limit and not job.get("_mutation"):
                job.pop("result", None)
                job.update(status="failed", error="Read result exceeds retention limit",
                           failure={"message": "Read result exceeds bounded retention limit; request a narrower view",
                                    "error_type": "ResultRetentionLimit", "job_id": job["job_id"],
                                    "pending": False, "changes_may_have_occurred": False})
                job["_retained_size"] = len(json.dumps(job, ensure_ascii=False).encode("utf-8"))
            self.prune()

    def prune(self):
        now = self.clock()
        reads, mutations = [], []
        for key, job in list(self.cache.items()):
            if job.get("status") not in TERMINAL:
                continue
            if "_retained_size" not in job:
                job["_retained_size"] = len(json.dumps(job, ensure_ascii=False, default=str).encode("utf-8"))
            mutation = job.get("_mutation", False)
            finished = job.get("finished", job.get("created", now))
            ttl = self.mutation_ttl if mutation else self.read_ttl
            if now - finished > ttl:
                del self.cache[key]
            else:
                (mutations if mutation else reads).append((finished, key))
        for group, limit in ((reads, self.read_limit), (mutations, self.mutation_limit)):
            for _, key in sorted(group)[:max(0, len(group) - limit)]:
                self.cache.pop(key, None)
        terminals = sorted((job.get("finished", now), key) for key, job in self.cache.items()
                           if job.get("status") in TERMINAL)
        total = sum(self.cache[key].get("_retained_size", 0) for _, key in terminals)
        for _, key in terminals:
            if total <= self.byte_limit:
                break
            job = self.cache.pop(key)
            total -= job.get("_retained_size", 0)

    def describe(self):
        return {"terminal_read_limit": self.read_limit, "terminal_mutation_limit": self.mutation_limit,
                "terminal_cache_bytes": self.byte_limit, "read_receipt_seconds": self.read_ttl,
                "active_jobs_evicted": False, "mutation_id_retention": "durable; no automatic expiry",
                "interrupted_mutation_policy": "recovery-required; never re-enqueued"}
