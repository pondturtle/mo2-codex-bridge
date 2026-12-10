"""Archive digests can be shared without sharing proof of a Nexus transfer."""
from concurrent.futures import Future, ThreadPoolExecutor
import hashlib
import os
from threading import Event
from time import sleep
from unittest import TestCase
from unittest.mock import patch

from mo2_codex_bridge import nexus_archive, nexus_archive_hashes
from mo2_codex_bridge.nexus_downloads import NexusDownloads
import test_nexus_downloads as fixtures


class ArchiveHashReuseTests(TestCase):
    def setUp(self):
        self.fixture = fixtures.DownloadsFixture()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.bridge = self.fixture.bridge
        self.params = {"url": fixtures.FILE_URL}
        self.hash_payload = nexus_archive._hash_payload

    def lookup(self, bridge=None):
        bridge = self.bridge if bridge is None else bridge
        self.assertEqual(bridge.find_archive(self.params)["status"], "checking_archive")
        return bridge.find_archive(self.params)

    def test_exact_lookup_and_tracked_status_share_only_the_payload_digest(self):
        request = self.fixture.start()
        self.fixture.make_download("Same.zip")
        with patch.object(nexus_archive, "_hash_payload", wraps=self.hash_payload) as hashes:
            first = self.lookup()
            tracked = self.fixture.status(request["download_id"])
            repeated = self.lookup()
        self.assertEqual((first["status"], tracked["status"], repeated["status"]), ("verified",) * 3)
        self.assertEqual(tracked["download_id"], request["download_id"])
        self.assertNotIn("download_id", first)
        self.assertEqual(first["archive"], tracked["archive"])
        self.assertEqual(first["archive"], repeated["archive"])
        hashes.assert_called_once()

    def test_cached_lookup_does_not_attribute_a_preexisting_file_to_a_request(self):
        path = self.fixture.make_download("Existing.zip")
        selector = {"game": "skyrimspecialedition", "game_short": "SkyrimSE", "mod_id": 91, "file_id": 42}
        baseline = nexus_archive.capture_archive_baseline(path.parent, selector)
        with patch.object(nexus_archive, "_hash_payload", wraps=self.hash_payload) as hashes:
            self.assertEqual(self.lookup()["status"], "verified")
            result = nexus_archive.inspect_nexus_archive(path.parent, selector, baseline,
                                                         digests=self.bridge.archive_digests)
        self.assertEqual(result["status"], "preexisting")
        self.assertNotIn("archive", result)
        hashes.assert_called_once()

    def test_restored_last_write_time_does_not_hide_rewrite_or_replacement(self):
        path = self.fixture.make_download("Mutable.zip")
        stamp = path.stat()
        with patch.object(nexus_archive, "_hash_payload", wraps=self.hash_payload) as hashes:
            self.assertEqual(self.lookup()["archive"]["sha256"], hashlib.sha256(b"archive").hexdigest())

            # Allow for NTFS change timestamp granularity and preserve LastWriteTime.
            sleep(0.03)
            path.write_bytes(b"rewrite")
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            self.assertEqual(path.stat().st_mtime_ns, stamp.st_mtime_ns)
            self.assertEqual(self.lookup()["archive"]["sha256"], hashlib.sha256(b"rewrite").hexdigest())

            replacement = path.with_name("replacement.tmp")
            replacement.write_bytes(b"replace")
            os.utime(replacement, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            replacement.replace(path)
            self.assertEqual(path.stat().st_mtime_ns, stamp.st_mtime_ns)
            self.assertEqual(self.lookup()["archive"]["sha256"], hashlib.sha256(b"replace").hexdigest())
        self.assertEqual(hashes.call_count, 3)

    def test_metadata_only_edit_reuses_digest_and_refreshes_exact_attribution(self):
        path = self.fixture.make_download("Metadata.zip")
        meta = path.with_name(path.name + ".meta")
        stamp = meta.stat()
        with patch.object(nexus_archive, "_hash_payload", wraps=self.hash_payload) as hashes:
            first = self.lookup()
            self.assertEqual(first["status"], "verified")
            meta.write_bytes(meta.read_bytes().replace(b"private-url", b"changed-url"))
            os.utime(meta, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            self.assertEqual(self.lookup()["archive"], first["archive"])

            meta.write_bytes(meta.read_bytes().replace(b"fileID=42", b"fileID=43"))
            os.utime(meta, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            result = self.lookup()
            self.assertEqual(result["status"], "not_found")
            self.assertNotIn("archive", result)
        hashes.assert_called_once()

    def test_competing_file_and_partial_are_still_detected_after_warming_cache(self):
        path = self.fixture.make_download("Winner.zip")
        with patch.object(nexus_archive, "_hash_payload", wraps=self.hash_payload) as hashes:
            self.assertEqual(self.lookup()["status"], "verified")
            duplicate = self.fixture.make_download("Competitor.zip")
            ambiguous = self.lookup()
            self.assertEqual(ambiguous["status"], "ambiguous")
            self.assertNotIn("archive", ambiguous)
            duplicate.unlink()
            duplicate.with_name(duplicate.name + ".meta").unlink()
            partial = path.with_name(path.name + ".unfinished")
            partial.write_bytes(b"partial")
            incomplete = self.lookup()
            self.assertEqual(incomplete["status"], "incomplete")
            self.assertNotIn("archive", incomplete)
            partial.unlink()
            self.assertEqual(self.lookup()["status"], "verified")
        hashes.assert_called_once()

    def test_cache_hit_worker_does_not_bypass_delivery_revalidation(self):
        path = self.fixture.make_download("Changed.zip")
        with patch.object(nexus_archive, "_hash_payload", wraps=self.hash_payload) as hashes:
            self.assertEqual(self.lookup()["status"], "verified")
            self.assertEqual(self.bridge.find_archive(self.params)["status"], "checking_archive")
            path.write_bytes(b"late change")
            result = self.bridge.find_archive(self.params)
        self.assertEqual(result["status"], "unverified")
        self.assertNotIn("archive", result)
        hashes.assert_called_once()

    def test_new_bridge_or_unverified_filesystem_rehashes(self):
        self.fixture.make_download("Scope.zip")
        with patch.object(nexus_archive, "_hash_payload", wraps=self.hash_payload) as hashes:
            self.assertEqual(self.lookup()["status"], "verified")
            self.assertEqual(self.lookup(self.fixture.open_bridge())["status"], "verified")
            with patch.object(nexus_archive, "supports_archive_hash_reuse", return_value=False):
                self.assertEqual(self.lookup()["status"], "verified")
                self.assertEqual(self.lookup()["status"], "verified")
        self.assertEqual(hashes.call_count, 4)

    def test_concurrent_exact_and_tracked_workers_hash_once(self):
        request = self.fixture.start()
        self.fixture.make_download("Shared.zip")
        engine = NexusDownloads(self.fixture.organizer, self.fixture.data, native=self.fixture.native)
        self.addCleanup(engine.close)
        hashing = Event()
        follower_waiting = Event()
        release = Event()

        class ObservableFuture(Future):
            def result(self, timeout=None):
                if timeout is not None:
                    follower_waiting.set()
                return super().result(timeout=timeout)

        def hold_payload(*args):
            hashing.set()
            if not release.wait(5):
                raise AssertionError("Fixture did not release its archive hash")
            return self.hash_payload(*args)

        status = {"download_id": request["download_id"]}
        with (patch.object(nexus_archive_hashes, "Future", ObservableFuture),
              patch.object(nexus_archive, "_hash_payload", side_effect=hold_payload) as hashes):
            try:
                self.assertEqual(engine.find_archive(self.params)["status"], "checking_archive")
                self.assertTrue(hashing.wait(5))
                self.assertEqual(engine.status(status)["status"], "checking_archive")
                self.assertTrue(follower_waiting.wait(5))
            finally:
                release.set()
            next(iter(engine.existing_checks.values())).result(5)
            engine.checks[request["download_id"]].result(5)
            existing = engine.find_archive(self.params)
            tracked = engine.status(status)
        self.assertEqual((existing["status"], tracked["status"]), ("verified", "verified"))
        self.assertEqual(existing["archive"], tracked["archive"])
        hashes.assert_called_once()

    def test_cancelling_a_hash_and_waiter_frees_handles_and_does_not_cache_failure(self):
        baseline = nexus_archive.capture_archive_baseline(self.fixture.downloads)
        path = self.fixture.make_download("Cancelled.zip")
        selector = {"game": "skyrimspecialedition", "game_short": "SkyrimSE", "mod_id": 91, "file_id": 42}
        cancelled = Event()
        hashing = Event()
        follower_waiting = Event()
        release = Event()

        class ObservableFuture(Future):
            def result(self, timeout=None):
                if timeout is not None:
                    follower_waiting.set()
                return super().result(timeout=timeout)

        def hold_payload(*args):
            hashing.set()
            if not release.wait(5):
                raise AssertionError("Fixture did not release its archive hash")
            return self.hash_payload(*args)

        digests = self.bridge.archive_digests
        with (ThreadPoolExecutor(2) as workers,
              patch.object(nexus_archive_hashes, "Future", ObservableFuture),
              patch.object(nexus_archive, "_hash_payload", side_effect=hold_payload) as hashes):
            owner = workers.submit(nexus_archive.inspect_nexus_archive, path.parent, selector, baseline,
                                   cancelled=cancelled.is_set, digests=digests)
            try:
                self.assertTrue(hashing.wait(5))
                follower = workers.submit(nexus_archive.inspect_nexus_archive, path.parent, selector, baseline,
                                          cancelled=cancelled.is_set, digests=digests)
                self.assertTrue(follower_waiting.wait(5))
                cancelled.set()
                self.assertEqual(follower.result(5)["status"], "cancelled")
            finally:
                release.set()
            self.assertEqual(owner.result(5)["status"], "cancelled")
            self.assertEqual(self.lookup()["status"], "verified")
            self.assertEqual(hashes.call_count, 2)
        moved = path.with_name("Renamed.zip")
        path.rename(moved)
        path.with_name(path.name + ".meta").rename(moved.with_name(moved.name + ".meta"))

    def test_new_verification_does_not_join_cancelled_generation(self):
        request = self.fixture.start()
        self.fixture.make_download("New generation.zip")
        guarded = Event()
        engine = NexusDownloads(self.fixture.organizer, self.fixture.data, native=self.fixture.native,
                                read_blocked=guarded.is_set)
        self.addCleanup(engine.close)
        old_started, old_release = Event(), Event()
        new_started, new_release = Event(), Event()
        follower_waiting = Event()
        generations = iter(((old_started, old_release), (new_started, new_release)))

        class ObservableFuture(Future):
            def result(self, timeout=None):
                if timeout is not None:
                    follower_waiting.set()
                return super().result(timeout=timeout)

        def hold_payload(*args):
            started, release = next(generations)
            started.set()
            if not release.wait(5):
                raise AssertionError("Fixture did not release its archive hash")
            return self.hash_payload(*args)

        status = {"download_id": request["download_id"]}
        with (patch.object(nexus_archive_hashes, "Future", ObservableFuture),
              patch.object(nexus_archive, "_hash_payload", side_effect=hold_payload) as hashes):
            try:
                self.assertEqual(engine.find_archive(self.params)["status"], "checking_archive")
                old_work = next(iter(engine.existing_checks.values()))
                self.assertTrue(old_started.wait(5))

                guarded.set()
                engine.cancel_archive_reads()
                self.assertEqual(engine.status(status)["status"], "deferred")
                guarded.clear()
                self.assertEqual(engine.find_archive(self.params)["status"], "checking_archive")
                self.assertTrue(new_started.wait(5))

                old_release.set()
                old_evidence = old_work.result(5)[0]
                self.assertEqual(old_evidence[1]["status"], "cancelled")
                self.assertEqual(engine.status(status)["status"], "checking_archive")
                self.assertTrue(follower_waiting.wait(5))
            finally:
                old_release.set()
                new_release.set()
            next(iter(engine.existing_checks.values())).result(5)
            engine.checks[request["download_id"]].result(5)
            self.assertEqual(engine.find_archive(self.params)["status"], "verified")
            self.assertEqual(engine.status(status)["status"], "verified")
        self.assertEqual(hashes.call_count, 2)

    def test_cache_eviction_and_expiration_bound_reuse(self):
        digests = self.bridge.archive_digests
        attempts = []

        def observe(identity):
            attempts.append(identity)
            return identity

        def resolve(identity):
            return digests.resolve(identity, lambda: observe(identity), lambda: None)

        with patch.object(nexus_archive_hashes, "_CAPACITY", 2):
            for value in ("one", "two", "one", "three", "two", "two"):
                self.assertEqual(resolve(value), value)
            self.assertEqual(attempts, ["one", "two", "three", "two"])
            self.fixture.now += 300
            self.assertEqual(resolve("two"), "two")
            self.assertEqual(attempts, ["one", "two", "three", "two", "two"])
