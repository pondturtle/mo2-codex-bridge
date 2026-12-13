"""Read-only local archive workflow. Use real MO2-style sidecars and the MCP adapter."""
import hashlib
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mo2_codex_bridge import nexus_archive as archive, nexus_downloads as downloads
from mo2_codex_bridge.agent_reads import action_help
from mo2_codex_bridge.operations import Operations
from mcp_server import dispatch
import test_nexus_downloads as fx


def exact(number, mod=91):
    return {"url": fx.MOD_URL.rsplit("/", 1)[0] + "/" + str(mod), "file_id": number}


def batch(*ids):
    return {"items": [exact(n) for n in ids]}


class LocalBatch(unittest.TestCase):
    def setUp(self):
        self.f = fx.DownloadsFixture()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.b = self.f.bridge
        self.b.catalog = lambda *_: self.fail("Unexpected catalog lookup")
        self.addCleanup(self.check_native)

    def check_native(self):
        self.assertEqual(self.f.native.queued, [])
        self.assertEqual(self.f.native.requests, [])

    def lookup(self, params, engine=None):
        call = (engine or self.b).find_archive
        pending = call(params)
        self.assertEqual(pending["status"], "checking_archive")
        self.assertEqual(pending["next_read_only_check"]["action"], "nexus_find_archive")
        return call(pending["next_read_only_check"]["params"])

    def test_batch_mcp_is_local_ordered_exact_and_has_no_transfer_side_effects(self):
        self.f.make_download("Copy1.zip", file_id=41)
        self.f.make_download("Copy2.zip", file_id=41)
        selected = self.f.make_download("Exact.7z", file_id=42)
        self.f.make_download("Other.7z", file_id=42, game="Skyrim")
        self.f.make_download("Partial.7z", file_id=43, incomplete=True)
        self.f.make_download("Gone.7z", file_id=44).unlink()
        different = self.f.make_download("Different.7z", file_id=42, mod_id=92)
        different.write_bytes(b"other")
        ops = Operations(self.f.organizer, None, self.f.data, None)
        ops.nexus = self.b
        client = SimpleNamespace(call=lambda action, params, timeout: ops.dispatch(action, params))
        def inspect(args):
            req = {"method": "tools/call", "params": {"name": "mo2_inspect", "arguments": args}}
            reply = dispatch(req, client)
            self.assertFalse(reply["isError"], reply)
            self.assertNotIn("private-url", str(reply))
            return json.loads(reply["content"][0]["text"])
        params = batch(43, 42, 44, 41, 46)
        params["items"].append(exact(42, 92))
        pending = inspect({"action": "nexus_find_archive", "params": params})
        self.assertEqual(pending["status"], "checking_archive")
        result = inspect(pending["next_read_only_check"])
        self.assertEqual(result["status"], "complete")
        self.assertTrue(result["compact"])
        self.assertEqual(result["game"], "skyrimspecialedition")
        rows = result["items"]
        self.assertEqual([r["status"] for r in rows],
                         ["incomplete", "verified", "metadata_only", "ambiguous", "not_found", "verified"])
        self.assertEqual([(r["mod_id"], r["file_id"]) for r in rows],
                         [(91, 43), (91, 42), (91, 44), (91, 41), (91, 46), (92, 42)])
        for i, row in enumerate(rows):
            single = self.lookup(params["items"][i])
            self.assertEqual(single["status"], row["status"])
            self.assertEqual(single.get("archive"), row.get("archive"))
            if row["status"] != "verified":
                self.assertNotIn("archive", row)
                self.assertTrue(row["message"])
        for i, path in [(1, selected), (5, different)]:
            self.assertEqual(rows[i]["archive"], {"name": path.name, "path": str(path),
                "bytes": path.stat().st_size, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
        self.assertNotIn("_proof", str(result))
        self.assertFalse(self.b.store.exists())

    def test_invalid_or_duplicate_requests_do_no_disk_work(self):
        cases = [batch(), batch(*range(1, 10)), batch(42, 42), {"items": "42"}, {"items": None},
                 {"items": [exact(42), {"url": fx.FILE_URL}]}, {"items": [{"url": fx.MOD_URL}]},
                 {"items": [None]}, {"items": [dict(exact(42), mode="premium")]},
                 {"items": [{"url": fx.FILE_URL, "file_id": 41}]}, dict(batch(42), url=fx.FILE_URL),
                 {"items": [{"url": fx.FILE_URL.replace("skyrimspecialedition", "skyrim")}]},
                 dict(batch(42), compact=0), dict(exact(42), compact="true"), batch(False)]
        with patch.object(self.b, "_submit_optional_disk") as submit:
            for params in cases:
                with self.subTest(params=params), self.assertRaises(ValueError):
                    self.b.find_archive(params)
            submit.assert_not_called()
        self.assertEqual(self.b.existing_checks, {})

    def test_eight_ordered_results_detailed_and_compact(self):
        for i in range(1, 9):
            self.f.make_download(f"Test{i}.zip", file_id=i)
        params = batch(*range(8, 0, -1))
        compact = self.lookup(params)
        detail = self.lookup(dict(params, compact=False))
        self.assertEqual(len(detail["items"]), 8)
        self.assertIn("archive_timings_ms", detail)
        self.assertNotIn("archive_timings_ms", compact)
        self.assertGreater(len(json.dumps(detail)), len(json.dumps(compact)))
        for row, short in zip(detail["items"], compact["items"]):
            self.assertEqual(short["status"], "verified")
            self.assertEqual({k:v for k,v in row.items() if k != "message"}, short)

    def test_single_and_batch_do_not_consume_each_others_checks(self):
        self.f.make_download("Exact.7z")
        first, second = batch(42, 41), batch(41, 42)
        for arg in [first, second, exact(42), batch(42)]:
            self.assertEqual(self.b.find_archive(arg)["status"], "checking_archive")
        full = self.b.find_archive(batch(43))
        self.assertEqual(full["reason"], "archive_check_capacity")
        self.assertNotIn("items", full)
        self.assertEqual(self.b.find_archive(second)["items"][0]["status"], "not_found")
        self.assertEqual(self.b.find_archive(exact(42))["status"], "verified")
        self.assertEqual(self.b.find_archive(first)["items"][0]["status"], "verified")
        self.assertEqual(len(self.b.find_archive(batch(42))["items"]), 1)
        self.assertEqual(self.lookup(full["next_read_only_check"]["params"])["items"][0]["status"], "not_found")

    def test_completed_work_expires_before_collection(self):
        first = self.b.find_archive(batch(42))
        self.f.now += first["result_retention_seconds"]
        latest = self.b.find_archive(batch(42))
        self.assertEqual(latest["reason"], "result_expired")
        self.assertNotIn("items", latest)
        self.assertEqual(latest["next_read_only_check"], first["next_read_only_check"])

    def test_no_result_survives_cancellation_or_a_new_bridge(self):
        self.b.find_archive(batch(42))
        self.b.cancel_archive_reads()
        self.assertFalse(self.b.existing_checks)
        self.f.make_download("Exact.zip")
        self.assertEqual(self.b.find_archive(batch(42))["status"], "checking_archive")
        fresh = self.f.open_bridge()
        self.assertEqual(self.lookup(batch(42), fresh)["items"][0]["status"], "verified")

    def test_running_tool_and_disk_priority_prevent_new_work(self):
        self.b.read_blocked = lambda: True
        self.assertEqual(self.b.find_archive(batch(42))["reason"], "game_or_tool_running")
        self.b.read_blocked = lambda: False
        self.b.disk_work = SimpleNamespace(read_available=lambda: False)
        result = self.b.find_archive(batch(42))
        self.assertEqual(result["reason"], "disk_work_busy")
        self.assertEqual(result["next_read_only_check"]["action"], "nexus_find_archive")
        self.assertFalse(self.b.existing_checks)

    def test_cancellation_during_delivery_never_returns_a_path(self):
        self.f.make_download("X.zip")
        original = downloads.revalidate_existing_archives
        def cancel(*args, **kwargs):
            ok = original(*args, **kwargs)
            self.b.cancel_archive_reads()
            self.b.read_blocked = lambda: True
            return ok
        with patch.object(downloads, "revalidate_existing_archives", side_effect=cancel) as guard:
            result = self.lookup(batch(42, 41))
        guard.assert_called_once()
        self.assertEqual(result["reason"], "game_or_tool_running")
        self.assertNotIn("items", result)

    def test_new_competitor_at_delivery_blocks_the_group(self):
        self.f.make_download("X.zip")
        params = batch(42, 41)
        self.assertEqual(self.b.find_archive(params)["status"], "checking_archive")
        self.f.make_download("Other.zip")
        result = self.b.find_archive(params)
        self.assertEqual(result["status"], "unverified")
        self.assertNotIn("items", result)
        self.assertEqual(self.lookup(result["next_read_only_check"]["params"])["items"][0]["status"], "ambiguous")

    def test_same_size_competitor_changed_after_worker_blocks_all_paths(self):
        self.f.make_download("X.zip")
        self.f.make_download("Y.zip", file_id=41)
        other = self.f.make_download("Rival.zip", file_id=44)
        sidecar = other.with_name(other.name + ".meta")
        original = downloads.revalidate_existing_archives
        def rewrite(*args, **kwargs):
            ok = original(*args, **kwargs)
            self.assertTrue(ok)
            previous = sidecar.stat()
            text = sidecar.read_bytes()
            self.assertIn(b"fileID=44", text)
            sidecar.write_bytes(text.replace(b"fileID=44", b"fileID=42"))
            os.utime(sidecar, ns=(previous.st_atime_ns, previous.st_mtime_ns))
            return ok
        with patch.object(downloads, "revalidate_existing_archives", side_effect=rewrite) as guard:
            result = self.lookup(batch(41, 42))
        guard.assert_called_once()
        self.assertEqual(result["status"], "unverified")
        self.assertNotIn("items", result)
        self.assertNotIn("X.zip", str(result))
        self.assertEqual(self.lookup(batch(42))["items"][0]["status"], "ambiguous")

    def test_scope_and_expiry_rechecked_after_worker(self):
        self.f.make_download("X.zip")
        original = self.b._wait_for_disk
        for change in ("scope", "time"):
            def alter(*args, **kwargs):
                verified = original(*args, **kwargs)
                if change == "scope":
                    self.f.organizer.downloadsPath = lambda: str(self.f.root / "different")
                else:
                    self.f.now += 181
                return verified
            with self.subTest(change=change), patch.object(self.b, "_wait_for_disk", side_effect=alter):
                result = self.lookup(batch(42))
                self.assertEqual(result["status"], "unverified")
                self.assertNotIn("items", result)
            self.f.organizer.downloadsPath = lambda: str(self.f.downloads)

    def test_failed_or_malformed_worker_result_never_claims_absence(self):
        for raw in [None, (None, {}), ({}, []), ({}, [{"status": "verified"}])]:
            with self.subTest(raw=raw), patch.object(self.b, "_inspect_existing_archive", return_value=raw):
                result = self.lookup(batch(42, 41))
                self.assertEqual(result["status"], "unverified")
                self.assertNotIn("items", result)

    def test_empty_payload_never_borrows_a_sibling_verification(self):
        broken = self.f.make_download("Empty.zip")
        broken.write_bytes(b"")
        valid = self.f.make_download("Valid.zip", file_id=41)
        for request in (batch(42), batch(42, 41), batch(41, 42)):
            with self.subTest(request=request):
                result = self.lookup(request)
                self.assertEqual(result["status"], "complete")
                for row in result["items"]:
                    if row["file_id"] == 42:
                        self.assertEqual(row["status"], "unverified")
                        self.assertIn("message", row)
                        self.assertNotIn("archive", row)
                    else:
                        self.assertEqual(row["status"], "verified")
                        self.assertEqual(row["archive"]["path"], str(valid))

    def test_limit_is_not_a_negative_or_an_automatic_retry(self):
        self.f.make_download("X.7z")
        (self.f.downloads / "unrelated.txt").write_bytes(b"")
        with patch.object(archive, "_MAX_DIRECTORY_ENTRIES", 2):
            for req in [batch(42, 41), exact(42)]:
                result = self.lookup(req)
                self.assertEqual(result["reason"], "downloads_directory_limit")
                self.assertEqual(result["status"], "unverified")
                self.assertEqual(result["entry_limit"], 2)
                self.assertEqual(result["coverage"], "incomplete")
                self.assertEqual(result["entries_seen_at_least"], 3)
                for k in ("next_read_only_check", "items", "archive"):
                    self.assertNotIn(k, result)
        self.assertFalse(self.b.store.exists())

    def test_directory_grows_after_background_observation(self):
        self.f.make_download("Target.7z")
        for request in (batch(41, 42), exact(42)):
            with self.subTest(request=request), patch.object(archive, "_MAX_DIRECTORY_ENTRIES", 2):
                self.assertEqual(self.b.find_archive(request)["status"], "checking_archive")
                extra = self.f.downloads / "unrelated.txt"
                extra.touch()
                try:
                    row = self.b.find_archive(request)
                    self.assertEqual(row.get("reason"), "downloads_directory_limit")
                    self.assertEqual(row["coverage"], "incomplete")
                    self.assertFalse({"archive", "items", "next_read_only_check"} & row.keys())
                finally:
                    extra.unlink()

    def test_directory_grows_during_tracked_delivery(self):
        receipt = self.f.start()["download_id"]
        params = {"download_id": receipt, "compact": True}
        disk = self.b._wait_for_disk
        extra = self.f.downloads / "extra.tmp"
        def cross_limit_after_validation(*args, **kwargs):
            proof = disk(*args, **kwargs)
            # A real directory write can trip the Windows watcher before the
            # final inventory. Force the limit in the inventory itself.
            archive._MAX_DIRECTORY_ENTRIES -= 1
            return proof
        (self.f.downloads / "unrelated.txt").touch()
        for ready in (False, True):
            if ready:
                self.f.make_download("Ready.7z")
            for late in (False, True):
                with self.subTest(ready=ready, late=late), patch.object(
                        archive, "_MAX_DIRECTORY_ENTRIES", 3 if ready else 1):
                    self.assertEqual(self.b.status(params)["status"], "checking_archive")
                    if not late:
                        extra.touch()
                    try:
                        with patch.object(self.b, "_wait_for_disk", side_effect=cross_limit_after_validation if late else disk):
                            row = self.b.status(params)
                        self.assertEqual(row.get("reason"), "downloads_directory_limit", row)
                        self.assertEqual(row["download_id"], receipt)
                        self.assertEqual(row["status"], "unverified")
                        self.assertFalse({"archive", "queue_idle", "next_read_only_check"} & row.keys())
                    finally:
                        extra.unlink(missing_ok=True)

    def test_single_compact_preserves_path_digest_and_pending_identity(self):
        self.f.make_download("Exact.zip")
        p = self.b.find_archive(dict(exact(42), compact=True))
        self.assertTrue(p["next_read_only_check"]["params"]["compact"])
        row = self.b.find_archive(p["next_read_only_check"]["params"])
        full = self.lookup(exact(42))
        self.assertTrue(row.pop("compact"))
        self.assertEqual(row, {k:v for k,v in full.items() if k not in ("evidence","archive_timings_ms")})
        self.assertIn("items", action_help({"action":"nexus_find_archive"})["guidance"])

    def test_compact_receipt_status_retains_safe_next_steps(self):
        previous = self.f.start()["download_id"]
        with self.assertRaises(ValueError):
            self.b.status({"download_id":previous, "compact":1})
        for state in ("no_archive", "verified"):
            if state == "verified":
                self.f.make_download("Ready.7z")
            pending = self.b.status({"download_id":previous, "compact":True})
            self.assertEqual(pending["download_id"], previous)
            self.assertTrue(pending["next_read_only_check"]["params"]["compact"])
            row = self.b.status(pending["next_read_only_check"]["params"])
            full = self.f.status(previous)
            self.assertEqual(row["status"], state)
            self.assertEqual(row["download_id"], previous)
            if state == "verified":
                self.assertEqual(row["archive"], full["archive"])
                self.assertNotIn("next_read_only_check", row)
            else:
                self.assertEqual(row["message"], full["message"])
                self.assertEqual(row["next_read_only_check"], full["next_read_only_check"])
                self.assertTrue(row["queue_idle"])
            self.assertNotIn("archive_timings_ms", row)
