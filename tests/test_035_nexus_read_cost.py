"""Compare exact existing-archive read work without weakening attribution."""

from contextlib import contextmanager
from hashlib import sha256
import os
from unittest import TestCase, skipUnless
from unittest.mock import patch

from mo2_codex_bridge import nexus_archive as archive, nexus_downloads, nexus_file_identity as identity
import test_nexus_downloads as fixtures


class NexusReadCostTests(TestCase):
    def setUp(self):
        self.fixture = fixtures.DownloadsFixture()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.bridge = self.fixture.bridge
        self.params = {"url": fixtures.FILE_URL}

    def lookup(self):
        self.assertEqual(self.bridge.find_archive(self.params)["status"], "checking_archive")
        return self.bridge.find_archive(self.params)

    def assert_repeat_exact_lookup(self, result):
        self.assertEqual(result["status"], "unverified")
        self.assertNotIn("archive", result)
        self.assertEqual(result.get("next_read_only_check"), {
            "action": "nexus_find_archive",
            "params": {"url": fixtures.FILE_URL, "file_id": 42},
        })

    @staticmethod
    def sidecar(archive_path):
        return archive_path.with_name(archive_path.name + ".meta")

    def rewrite(self, sidecar, old, new):
        before = sidecar.stat()
        content = sidecar.read_bytes()
        self.assertIn(old, content)
        self.assertEqual(len(old), len(new))
        sidecar.write_bytes(content.replace(old, new))
        os.utime(sidecar, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(sidecar.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertEqual(sidecar.stat().st_size, before.st_size)

    @staticmethod
    def journaled(path):
        if os.name != "nt":
            return True
        with path.open("rb") as stream:
            return archive._download_signature(stream)[-1] is not None

    @skipUnless(os.name == "nt", "Windows native handle counts")
    def test_warm_lookup_without_change_records_rehashes_at_delivery(self):
        with patch.object(identity, "_file_usn", return_value=None):
            self.check_warm_cost()

    @skipUnless(os.name == "nt", "Windows native handle counts")
    def test_warm_exact_lookup_keeps_the_same_receipt_using_fewer_open_calls(self):
        self.check_warm_cost()

    def check_warm_cost(self):
        exact = self.fixture.make_download("Exact.7z")
        payload = b"A" * (8 * 1024 * 1024)
        exact.write_bytes(payload)
        for i in range(499):
            self.fixture.make_download(f"Unrelated {i:03d}.zip", file_id=41)
        first = self.lookup()
        self.assertEqual(first["status"], "verified")
        self.assertEqual(first["archive"]["sha256"], sha256(payload).hexdigest())
        # Unrelated journaled files use a handle check on the worker, then
        # another under the GUI's joint pins. All four selected reads remain.
        expected_metadata_bytes = sum(path.stat().st_size for path in exact.parent.glob("*.meta"))
        expected_metadata_bytes += 3 * self.sidecar(exact).stat().st_size
        stable_read = archive._stable_read
        metadata_bytes, payload_bytes = [], []

        class RecordedStream:
            def __init__(self, stream, reads):
                self.stream, self.reads = stream, reads

            def fileno(self):
                return self.stream.fileno()

            def read(self, size):
                raw = self.stream.read(size)
                self.reads.append(len(raw))
                return raw

        @contextmanager
        def recorded_read(path, limit):
            reads = metadata_bytes if path.suffix.casefold() == ".meta" else payload_bytes
            with stable_read(path, limit) as (stream, size):
                yield RecordedStream(stream, reads), size

        with (patch.object(archive, "_stable_read", side_effect=recorded_read),
              patch.object(archive, "_hash_payload", wraps=archive._hash_payload) as payload_hashes,
              patch.object(archive, "pinned_path_change_signature", wraps=identity.pinned_path_change_signature) as final,
              patch.object(identity, "_raw_windows_file", wraps=identity._raw_windows_file) as opens):
            warm = self.lookup()
        self.assertEqual(warm["status"], "verified")
        self.assertEqual(warm["archive"], first["archive"])
        self.assertEqual(warm["evidence"], first["evidence"])
        journaled = self.journaled(exact)
        self.assertEqual(payload_hashes.call_count, 0 if journaled else 2)
        self.assertEqual(sum(payload_bytes), 0 if journaled else 2 * len(payload))
        raw_metadata_opens = sum(call.args[1].suffix.casefold() == ".meta" for call in opens.call_args_list)
        metrics = (opens.call_count, raw_metadata_opens, len(metadata_bytes), sum(metadata_bytes), final.call_count)
        if journaled:
            self.assertEqual(metrics, (1505, 1502, 503, expected_metadata_bytes, 1000))
        else:
            # Without change records, both handoffs must re-read every sidecar.
            total = sum(path.stat().st_size for path in exact.parent.glob("*.meta"))
            self.assertEqual(metrics, (3006, 3002, 2002, 4 * total + 2 * self.sidecar(exact).stat().st_size, 1002))
        self.assertEqual(self.fixture.native.requests, [])
        self.assertEqual(self.fixture.native.queued, [])

    def test_benign_sidecar_drift_during_hash_requests_a_fresh_exact_lookup(self):
        exact = self.fixture.make_download("Exact.zip")
        other = self.fixture.make_download("Other.zip", file_id=41)
        sidecar = self.sidecar(other)
        hash_payload = archive._hash_payload

        def change_during_hash(*args):
            self.rewrite(sidecar, b"private-url", b"changed-url")
            return hash_payload(*args)

        with patch.object(archive, "_hash_payload", side_effect=change_during_hash):
            stale = self.lookup()
        self.assert_repeat_exact_lookup(stale)
        self.assertEqual(self.lookup()["archive"]["path"], str(exact))

    def test_competing_same_size_sidecar_during_hash_requires_exact_retry(self):
        self.fixture.make_download("Exact.zip")
        other = self.fixture.make_download("Other.zip", file_id=41)
        sidecar = self.sidecar(other)
        hash_payload = archive._hash_payload

        def change_during_hash(*args):
            self.rewrite(sidecar, b"fileID=41", b"fileID=42")
            return hash_payload(*args)

        with patch.object(archive, "_hash_payload", side_effect=change_during_hash):
            stale = self.lookup()
        self.assert_repeat_exact_lookup(stale)
        competing = self.lookup()
        self.assertEqual(competing["status"], "ambiguous")
        self.assertNotIn("archive", competing)

    def test_warm_lookup_fully_rechecks_competing_sidecars_before_handoff(self):
        self.fixture.make_download("Exact.zip")
        other = self.fixture.make_download("Other.zip", file_id=41)
        self.assertEqual(self.lookup()["status"], "verified")
        if not self.journaled(other):
            # The cache is deliberately bypassed. Inject at the equivalent hash boundary.
            original = archive._hash_payload

            def change_during_rehash(*args):
                digest = original(*args)
                self.rewrite(self.sidecar(other), b"fileID=41", b"fileID=42")
                return digest

            with patch.object(archive, "_hash_payload", side_effect=change_during_rehash) as hashes:
                self.assert_repeat_exact_lookup(self.lookup())
            hashes.assert_called_once()
            self.assertEqual(self.lookup()["status"], "ambiguous")
            return
        resolve = self.bridge.archive_digests.resolve

        def change_during_reuse(*args):
            digest = resolve(*args)
            self.rewrite(self.sidecar(other), b"fileID=41", b"fileID=42")
            return digest

        with (patch.object(self.bridge.archive_digests, "resolve", side_effect=change_during_reuse) as reuse,
              patch.object(archive, "_hash_payload", wraps=archive._hash_payload) as payload_hashes,
              patch.object(nexus_downloads, "revalidate_existing_archive",
                           wraps=nexus_downloads.revalidate_existing_archive) as delivery):
            stale = self.lookup()
        reuse.assert_called_once()
        payload_hashes.assert_not_called()
        delivery.assert_called_once()
        self.assert_repeat_exact_lookup(stale)
        self.assertEqual(self.lookup()["status"], "ambiguous")

    def test_late_competing_sidecar_still_fails_the_delivery_handoff(self):
        self.fixture.make_download("Exact.zip")
        other = self.fixture.make_download("Other.zip", file_id=41)
        sidecar = self.sidecar(other)
        revalidate = nexus_downloads.revalidate_existing_archive
        pinned = not self.journaled(sidecar)

        def change_after_worker(*args, **kwargs):
            valid = revalidate(*args, **kwargs)
            self.assertTrue(valid)
            if pinned:
                with self.assertRaises(PermissionError):
                    self.rewrite(sidecar, b"fileID=41", b"fileID=42")
            else:
                self.rewrite(sidecar, b"fileID=41", b"fileID=42")
            return valid

        with patch.object(nexus_downloads, "revalidate_existing_archive", side_effect=change_after_worker) as delivery:
            stale = self.lookup()
        delivery.assert_called_once()
        if pinned:
            self.assertEqual(stale["status"], "verified")
            self.rewrite(sidecar, b"fileID=41", b"fileID=42")
        else:
            self.assert_repeat_exact_lookup(stale)
        self.assertEqual(self.lookup()["status"], "ambiguous")

    def test_tracked_archive_keeps_its_existing_classification_rescan(self):
        target = {"game": "skyrimspecialedition", "game_short": "SkyrimSE", "mod_id": 91, "file_id": 42}
        baseline = archive.capture_archive_baseline(self.fixture.downloads, target)
        self.fixture.make_download("Tracked.zip")
        with patch.object(archive, "_scan", wraps=archive._scan) as classifications:
            result = archive.inspect_nexus_archive(self.fixture.downloads, target, baseline)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(classifications.call_count, 2)
