"""Independent proofs for batched local lookups and tracked absence."""
from contextlib import contextmanager
from hashlib import sha256
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mo2_codex_bridge import nexus_archive as archive
from mo2_codex_bridge.nexus_archive_hashes import ArchiveDigests
import test_nexus_archive as fixture


def target(number, **attrs):
    return dict(fixture.TARGET, file_id=number, **attrs)


class SharedArchiveTests(unittest.TestCase):
    setUp = fixture.NexusArchiveTests.setUp
    capture = fixture.NexusArchiveTests.capture
    download = fixture.NexusArchiveTests.download
    metadata = fixture.NexusArchiveTests.metadata

    def tracked(self, name="Expected.zip", **options):
        return archive.inspect_nexus_archive(self.root, fixture.TARGET, self.baseline,
                                             include_absence=True, expected_name=name, **options)

    def test_absence_parses_once_but_still_checks_full_evidence_twice(self):
        for i in range(12):
            self.download(f"Other {i}.zip", fileID="318")
        with (patch.object(archive, "_metadata", wraps=archive._metadata) as parses,
              patch.object(archive, "_metadata_bytes", wraps=archive._metadata_bytes) as reads,
              patch.object(archive, "_hash_payload", side_effect=AssertionError("Unexpected payload read"))):
            result = self.tracked()
            self.assertEqual(result["status"], "waiting")
            proof = result["_absence"]
            self.assertEqual((parses.call_count, reads.call_count), (12, 24))
            self.assertTrue(archive.revalidate_retry_baseline(
                self.root, fixture.TARGET, self.baseline, proof, expected_name="Expected.zip"))
            self.assertEqual((parses.call_count, reads.call_count), (12, 36))
        self.assertEqual(proof, archive.capture_retry_baseline(
            self.root, fixture.TARGET, self.baseline, expected_name="Expected.zip"))

    def test_absence_keeps_required_identity_and_numbered_alias_blockers(self):
        self.download("1_Expected.zip", fileID="318")
        self.baseline = self.capture()
        self.assertEqual(self.tracked()["_absence_blocker"]["blockers"][0]["reason"], "expected_filename")
        self.metadata("1_Expected.zip", fileID="0")
        (self.root / "Unknown.zip.unfinished").write_bytes(b"partial")
        blocked = self.tracked()
        self.assertNotIn("_absence", blocked)
        with self.assertRaises(archive.NexusArchiveBlocker) as refusal:
            archive.capture_retry_baseline(self.root, fixture.TARGET, self.baseline, expected_name="Expected.zip")
        self.assertEqual(blocked["_absence_blocker"]["blockers"], refusal.exception.blockers)
        self.assertEqual({row["reason"] for row in refusal.exception.blockers},
                         {"unverified_metadata", "missing_metadata"})
        self.assertNotIn("_absence", self.tracked("../Unexpected.zip"))
        self.download("Exact.7z")
        self.assertEqual(self.tracked()["status"], "verified")

    def test_unchanged_clock_does_not_hide_competition_during_absence_proof(self):
        self.download("Other.zip", fileID="318")
        check = archive._classification_matches

        def race(*args, **kwargs):
            self.metadata("Other.zip")
            return check(*args, **kwargs)

        with (patch.object(archive, "_directory_signature", return_value=["constant"]),
              patch.object(archive, "_handle_signature", return_value=["constant"]),
              patch.object(archive, "_classification_matches", side_effect=race)):
            observation = self.tracked()
            self.assertNotIn("_absence", observation)
            self.assertFalse(archive.revalidate_existing_archive(
                self.root, fixture.TARGET, self.baseline, observation))

    def test_exact_orphan_still_has_an_independent_identity_check(self):
        alias = "1_Expected.zip.unfinished"
        self.metadata(alias)
        self.assertEqual(self.tracked()["_absence"]["names"], [])
        read = archive._read_meta
        count = 0

        def race(*args):
            nonlocal count
            count += 1
            if count == 2:
                self.metadata(alias, paused="true")
            return read(*args)

        with patch.object(archive, "_read_meta", side_effect=race):
            stale = self.tracked()
        self.assertEqual(count, 2)
        self.assertNotIn("_absence", stale)
        self.assertEqual(stale["status"], "metadata_only")
        self.download(alias, paused="true")
        paused = self.tracked()
        self.assertEqual(paused["status"], "incomplete")
        self.assertNotIn("_absence", paused)

    def query(self, targets, **options):
        return archive.inspect_existing_nexus_archives(self.root, targets, **options)

    def check(self, targets, baseline, results, **options):
        return archive.revalidate_existing_archives(self.root, targets, baseline, results, **options)

    def test_mixed_results_match_separate_exact_queries_in_order(self):
        self.download("Main.zip", fileID="100")
        self.metadata("Main.zip.unfinished", fileID="100")
        self.download("Main.zip.7z", modID="735", fileID="100", data=b"other mod")
        self.download("Paused.7z", paused="true", fileID="101")
        self.download("Partial.zip.unfinished", fileID="102")
        self.download("First.zip", fileID="103")
        self.download("Second.rar", fileID="103")
        self.metadata("Missing.rar", fileID="104")
        self.download("Wrong.zip", fileID="105")
        targets = [target(100, mod_id=735), target(100), target(101), target(102),
                   target(103), target(104), target(105, size_bytes=1), target(106)]
        baseline, rows = self.query(targets)
        self.assertEqual([r["status"] for r in rows], [
            "verified", "verified", "incomplete", "incomplete", "ambiguous",
            "metadata_only", "unverified", "not_found"])
        for request, row in zip(targets, rows):
            _, expected = archive.inspect_existing_nexus_archive(self.root, request)
            self.assertEqual(row["status"], expected["status"])
            self.assertEqual(row.get("archive"), expected.get("archive"))
            self.assertEqual("archive" in row, row["status"] == "verified")
        self.assertTrue(self.check(targets, baseline, rows))
        self.assertFalse(self.check(targets, baseline, rows[::-1]))
        self.assertFalse(self.check(targets, baseline, rows[:-1]))
        self.assertFalse(self.check(targets, baseline, [*rows[:-1], dict(rows[-1], status="ambiguous")]))
        self.assertFalse(self.check(targets, baseline, [*rows[:-1], dict(rows[-1], archive=rows[0]["archive"])]))

    def test_full_batch_shares_census_proofs_and_final_handoff_without_sharing_hashes(self):
        targets = [target(100 + n) for n in range(8)]
        for n in range(32):
            self.download(f"Item {n}.zip", fileID=str(100+n), data=bytes([n]))
        cache = ArchiveDigests(lambda: 0)
        for warm in (False, True):
            with (patch.object(archive, "supports_archive_hash_reuse", return_value=True),
                  patch.object(archive, "_metadata", wraps=archive._metadata) as parses,
                  patch.object(archive, "_metadata_matches", wraps=archive._metadata_matches) as proofs,
                  patch.object(archive, "_hash_payload", wraps=archive._hash_payload) as hashes,
                  patch.object(archive, "_download_files", wraps=archive._download_files) as scans):
                baseline, rows = self.query(targets, digests=cache, defer_warm_recheck=True)
                handoff = {}
                self.assertTrue(self.check(targets, baseline, rows, handoff=handoff))
                self.assertTrue(archive.current_nexus_handoff(self.root, baseline, handoff, read_only=True))
                self.assertEqual(len(handoff["signatures"]), 40)
                self.assertEqual([r["archive"]["sha256"] for r in rows],
                                 [sha256(bytes([n])).hexdigest() for n in range(8)])
                self.assertEqual((parses.call_count, proofs.call_count, hashes.call_count, scans.call_count),
                                 (32 + 16, 1 if warm else 2, 0 if warm else 8, 5))

    def test_competing_sidecar_during_second_hash_rejects_the_first_result_too(self):
        self.download("First.zip", fileID="100")
        self.download("Second.zip", fileID="101")
        self.download("Competitor.zip", fileID="102")
        targets = [target(100), target(101)]
        hashed = archive._hash_payload
        count = 0

        def race(*args):
            nonlocal count
            count += 1
            if count == 2:
                self.metadata("Competitor.zip", fileID="100")
            return hashed(*args)

        with (patch.object(archive, "_handle_signature", return_value=["unchanged"]),
              patch.object(archive, "_directory_signature", return_value=["unchanged"]),
              patch.object(archive, "_hash_payload", side_effect=race)):
            baseline, failed = self.query(targets, defer_warm_recheck=True)
        self.assertIsNone(baseline)
        self.assertEqual(failed["status"], "unverified")
        self.assertNotIn("archive", failed)
        self.assertEqual(self.query(targets)[1][0]["status"], "ambiguous")

    def test_drift_between_warm_inspection_and_delivery_rechecks_even_unrelated_sidecars(self):
        self.download("First.zip", fileID="100")
        self.download("Competitor.zip", fileID="102")
        targets = [target(100), target(101)]
        cache = ArchiveDigests(lambda: 0)
        with (patch.object(archive, "supports_archive_hash_reuse", return_value=True),
              patch.object(archive, "_download_signature", return_value=["unchanged"]),
              patch.object(archive, "pinned_path_change_signature", return_value=["unchanged"]),
              patch.object(archive, "_directory_signature", return_value=["unchanged"])):
            self.query(targets, digests=cache)
            with patch.object(archive, "_hash_payload", side_effect=AssertionError("Rehash")):
                baseline, rows = self.query(targets, digests=cache, defer_warm_recheck=True)
                self.metadata("Competitor.zip", fileID="101")
                self.assertFalse(self.check(targets, baseline, rows))
                self.metadata("Competitor.zip", fileID="102")
                self.assertTrue(self.check(targets, baseline, rows))
                (self.root / "Later.7z").write_bytes(b"new")
                self.assertFalse(self.check(targets, baseline, rows))

    def test_late_payload_and_competing_metadata_change_invalidate_joint_handoff(self):
        first = self.download("First.zip", fileID="100")
        self.download("Second.zip", fileID="101")
        self.download("Competitor.zip", fileID="102")
        targets = [target(100), target(101)]
        for leaf in (first, self.root / "Competitor.zip.meta"):
            baseline, rows = self.query(targets)
            handoff = {}
            self.assertTrue(self.check(targets, baseline, rows, handoff=handoff))
            self.assertTrue(archive.current_nexus_handoff(self.root, baseline, handoff, read_only=True))
            before = leaf.stat()
            raw = leaf.read_bytes()
            leaf.write_bytes(raw.replace(b"fileID=102", b"fileID=101") if leaf != first else b"X" * len(raw))
            os.utime(leaf, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertFalse(archive.current_nexus_handoff(self.root, baseline, handoff, read_only=True))

    def test_cancel_during_hash_releases_pins_and_delivery_cancel_yields_no_handoff(self):
        targets = [target(100), target(101)]
        path = self.download("First.zip", fileID="100")
        self.download("Second.zip", fileID="101")
        with patch.object(archive, "_hash_payload", wraps=archive._hash_payload) as hashes:
            baseline, error = self.query(targets, cancelled=lambda: hashes.call_count == 2)
        self.assertIsNone(baseline)
        self.assertEqual(error["status"], "cancelled")
        path.write_bytes(b"unlocked")
        baseline, rows = self.query(targets)
        handoff = {"stale": True}
        self.assertFalse(self.check(targets, baseline, rows, cancelled=lambda: True, handoff=handoff))
        self.assertEqual(handoff, {})

    def test_batch_and_physical_inventory_bounds_fail_closed_without_claiming_absence(self):
        with patch.object(archive, "_download_files", side_effect=AssertionError("Unexpected scan")):
            for invalid in ([], [target(100)] * 2, [target(i + 1) for i in range(9)],
                            [target(100), target(101, game="other")]):
                baseline, result = self.query(invalid)
                self.assertIsNone(baseline)
                self.assertEqual(result["status"], "unverified")

        count = 8192

        @contextmanager
        def census(root):
            self.assertEqual(root, self.root)
            yield (SimpleNamespace(name=f"{n}.txt") for n in range(count))

        with patch.object(archive.os, "scandir", side_effect=census):
            targets = [target(100), target(101)]
            baseline, rows = self.query(targets)
            self.assertEqual([r["status"] for r in rows], ["not_found", "not_found"])
            self.assertTrue(self.check(targets, baseline, rows))
            count += 1
            self.assertFalse(self.check(targets, baseline, rows))
            baseline, report = self.query(targets)
            self.assertIsNone(baseline)
            self.assertEqual(report["status"], "unverified")
            self.assertEqual(report["reason"], "downloads_directory_limit")
            self.assertEqual((report["entry_limit"], report["entries_seen_at_least"]), (8192, 8193))
            self.assertEqual(report["coverage"], "incomplete")

    def test_late_inventory_limit_is_explicit_only_when_requested(self):
        self.download("Alpha.zip", fileID="100")
        targets = [target(100), target(101)]
        baseline, rows = self.query(targets)
        absence = self.tracked()["_absence"]
        handoff = {}
        self.assertTrue(self.check(targets, baseline, rows, handoff=handoff))
        checks = (
            (archive.revalidate_verified_archive, (self.root, targets[0], baseline, rows[0]), {}),
            (archive.revalidate_existing_archive, (self.root, targets[0], baseline, rows[0]), {}),
            (archive.revalidate_existing_archive, (self.root, targets[1], baseline, rows[1]), {}),
            (archive.revalidate_existing_archives, (self.root, targets, baseline, rows), {}),
            (archive.revalidate_retry_baseline, (self.root, fixture.TARGET, self.baseline, absence),
             {"expected_name": "Expected.zip"}),
            (archive.current_nexus_handoff, (self.root, baseline, handoff), {"read_only": True}),
            (archive.current_nexus_handoffs, ([(self.root, baseline, handoff)],), {}),
        )
        for check, args, kwargs in checks:
            with self.subTest(check=check.__name__):
                self.assertTrue(check(*args, raise_on_limit=True, **kwargs))
                with patch.object(archive, "_MAX_DIRECTORY_ENTRIES", 1):
                    self.assertFalse(check(*args, **kwargs))
                    with self.assertRaises(archive.DownloadDirectoryLimit):
                        check(*args, raise_on_limit=True, **kwargs)
        with patch.object(archive, "_download_files", side_effect=AssertionError("Unnecessary re-scan")):
            for stale in (dict(handoff, _watch=SimpleNamespace(current=lambda: False)),
                          dict(handoff, directory=["changed"])):
                self.assertFalse(archive.current_nexus_handoff(self.root, baseline, stale, raise_on_limit=True))

    def test_limit_crossed_during_metadata_revalidation_never_delivers_proof(self):
        self.download("Alpha.zip", fileID="100")
        targets = [target(100), target(101)]
        handoff = {}
        validate = archive._metadata_matches

        def grow(*args, **kwargs):
            valid = validate(*args, **kwargs)
            (self.root / "overflow.txt").touch()
            return valid

        with (patch.object(archive, "_directory_signature", return_value=["constant"]),
              patch.object(archive, "_MAX_DIRECTORY_ENTRIES", 2)):
            baseline, rows = self.query(targets)
            with (patch.object(archive, "_metadata_matches", side_effect=grow),
                  self.assertRaises(archive.DownloadDirectoryLimit)):
                self.check(targets, baseline, rows, handoff=handoff, raise_on_limit=True)
            self.assertEqual(handoff, {})

    @unittest.skipUnless(os.name == "nt", "Windows directory notifications")
    def test_batch_uses_one_transient_observation_watch_and_one_delivery_watch(self):
        targets = [target(100 + i) for i in range(8)]
        for t in targets:
            self.download(f"{t['file_id']}.zip", fileID=str(t["file_id"]))
        watches = []
        watch = archive._TreeWatch

        def record(*args, **kwargs):
            watches.append(watch(*args, **kwargs))
            return watches[-1]

        with patch.object(archive, "_TreeWatch", side_effect=record):
            for group in (targets[:1], targets):
                watches.clear()
                handoff = {}
                baseline, rows = self.query(group)
                self.assertEqual(len(watches), 1)
                self.assertIsNone(watches[0]._handle)
                self.assertTrue(self.check(group, baseline, rows, handoff=handoff))
                self.assertTrue(archive.current_nexus_handoff(self.root, baseline, handoff))
                self.assertEqual(len(watches), 2)
                self.assertIs(handoff["_watch"], watches[1])
                handoff.pop("_watch").close()
                _, result = self.query(group, cancelled=lambda: len(watches) > 2)
                self.assertEqual(result["status"], "cancelled")
                with (patch.object(archive, "_MAX_DIRECTORY_ENTRIES", 1),
                      self.assertRaises(archive.DownloadDirectoryLimit)):
                    self.check(group, baseline, rows, handoff=handoff, raise_on_limit=True)
                self.assertEqual(len(watches), 4)
                self.assertEqual(handoff, {})
                self.assertTrue(all(w._handle is None for w in watches))

    def test_delivery_never_combines_different_scans_or_duplicate_payloads(self):
        self.download("Alpha.zip", fileID="100")
        self.download("Beta.zip", fileID="101")
        self.download("Elsewhere.zip", fileID="102")
        targets = [target(100), target(101)]
        with patch.object(archive, "_directory_signature", return_value=["constant"]):
            baseline, old = self.query(targets)
            self.metadata("Elsewhere.zip", fileID="103")
            _, new = self.query(targets)
            self.assertTrue(self.check(targets, baseline, new))
            self.assertFalse(self.check(targets, baseline, [new[0], old[1]]))
            swapped = dict(new[1], archive=new[0]["archive"])
            self.assertFalse(self.check(targets, baseline, [new[0], swapped]))

    def test_tracked_interruption_and_late_inventory_limit_never_report_absence(self):
        with patch.object(archive, "_classification_matches", wraps=archive._classification_matches) as check:
            cancelled = self.tracked(cancelled=lambda: check.called)
            self.assertEqual(cancelled["status"], "cancelled")
            self.assertNotIn("_absence", cancelled)
        self.download("Exact.zip")
        with patch.object(archive, "_finish_inventory_check", return_value=False):
            self.assertEqual(self.tracked()["status"], "unverified")
        with (patch.object(archive, "_finish_inventory_check", side_effect=archive.DownloadDirectoryLimit),
              self.assertRaises(archive.DownloadDirectoryLimit)):
            self.tracked()

    def test_matching_sidecar_must_still_match_at_pin_even_when_the_payload_did_not_change(self):
        self.download("Exact.zip")
        scan = archive._scan_targets
        for update in ({"paused": "true"}, {"extra": "nonidentity change"}):
            self.metadata("Exact.zip")

            def race(*args, **kwargs):
                result = scan(*args, **kwargs)
                self.metadata("Exact.zip", **update)
                return result

            with patch.object(archive, "_scan_targets", side_effect=race):
                _, stale = archive.inspect_existing_nexus_archive(self.root, fixture.TARGET)
            self.assertEqual(stale["status"], "unverified")
            self.assertNotIn("archive", stale)

    def test_handle_drift_during_hash_never_exposes_a_result(self):
        self.download("Exact.zip")
        original = archive._handle_signature
        hashed = archive._hash_payload
        with patch.object(archive, "_hash_payload", wraps=hashed) as read:
            with patch.object(archive, "_handle_signature", side_effect=lambda stream: (
                    ["changed"] if read.called else original(stream))):
                _, rows = self.query([fixture.TARGET])
        self.assertEqual(rows[0]["status"], "unverified")
        self.assertNotIn("archive", rows[0])

    def test_first_pair_is_unlocked_and_rechecked_during_next_hash(self):
        first = self.download("Alpha.zip", fileID="100")
        meta = first.with_name(first.name + ".meta")
        self.download("Beta.zip", fileID="101")
        targets = [target(100), target(101)]
        hashed = archive._hash_payload
        for changed in (first, meta):
            writes = []

            def race(*args):
                if read.call_count == 2:
                    old = changed.stat()
                    with first.open("r+b") as p, meta.open("r+b") as m:
                        if changed == first:
                            p.write(b"X" * old.st_size)
                        else:
                            data = m.read()
                            m.seek(0)
                            m.write(data.replace(b"fileID=100", b"fileID=101"))
                    os.utime(changed, ns=(old.st_atime_ns, old.st_mtime_ns))
                    writes.append(changed)
                return hashed(*args)

            with (patch.object(archive, "_directory_signature", return_value=["constant"]),
                  patch.object(archive, "_hash_payload", side_effect=race) as read):
                baseline, rejected = self.query(targets)
            self.assertEqual(writes, [changed])
            self.assertIsNone(baseline)
            self.assertEqual(rejected["status"], "unverified")
            self.assertNotIn("archive", rejected)
