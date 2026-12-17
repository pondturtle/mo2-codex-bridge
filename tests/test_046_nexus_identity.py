"""Synthetic MO2 2.5.2 archive evidence. The fake native manager never connects."""
import json
from unittest import TestCase
from unittest.mock import patch

from mo2_codex_bridge import nexus_archive as archive
from test_nexus_downloads import FILE_URL
from test_rc9_nexus import fixture, local, pad, sidecar


TARGET = {"game": "skyrimspecialedition", "game_short": "SkyrimSE", "mod_id": 91, "file_id": 42}
NEXT = FILE_URL.replace("file_id=42", "file_id=43")


def legacy(payload, *, repository=None, mod="91", file="42", game="SkyrimSE"):
    values = "[General]\n" + ("" if repository is None else f"repository={repository}\n")
    sidecar(payload).write_text(
        values + f"gameName={game}\nmodID={mod}\nfileID={file}\npaused=false\nremoved=false\n"
        "url=fixture-private\n", encoding="utf-8")


class NexusRivals(TestCase):
    def test_explicit_different_repository_cannot_prove_a_nexus_match(self):
        values = dict(repository='Other', gamename='SkyrimSE', modid='91', fileid='42')
        self.assertFalse(archive._matches(values, ({'skyrimse'}, '91', '42')))
        self.assertTrue(archive._has_identity(archive._nexus_identity(values)))

    def assert_withheld(self, result):
        self.assertIn(result["status"], ("ambiguous", "unverified", "preexisting"), result)
        for key in ("archive", "url", "_absence", "_proof"):
            self.assertNotIn(key, result)
        self.assertNotIn("fixture-private", json.dumps(result))

    def test_inventory_pairs_any_stem_in_both_orders_without_promoting_imports(self):
        for stem in ("unknown", "custom.pack", ".zip", ".hidden"):
            for trailer in ("", ".unfinished"):
                for suffix in (".meta", ".unfinished.meta"):
                    names = [stem + trailer, stem.upper() + suffix]
                    for order in (names, names[::-1]):
                        with self.subTest(order=order), fixture() as f:
                            expected = names + ["bare.UNFINISHED", "raw.foo.unfinished"]
                            actual = [f.downloads / n for n in order + expected[2:] + ["ignore", "also.ignore"]]
                            with patch.object(archive.os, "scandir") as scan:
                                scan.return_value.__enter__.return_value = actual
                                self.assertEqual(archive._download_files(f.downloads), {n.casefold(): n for n in expected})
                                scan.assert_called_once_with(f.downloads)

    def test_extensionless_collisions_and_unrelated_entries_still_count(self):
        with fixture() as f:
            with patch.object(archive.os, "scandir") as scan:
                scan.return_value.__enter__.return_value = [f.downloads / n for n in
                                                            ("x.unfinished", "X.UNFINISHED")]
                with self.assertRaisesRegex(ValueError, "ambiguous"):
                    archive._download_files(f.downloads)
            with patch.object(archive, "_MAX_DIRECTORY_ENTRIES", 2):
                for name in ("irrelevant", "X.doc", "z"):
                    (f.downloads / name).touch()
                self.assertEqual(local(f)["reason"], "downloads_directory_limit")

    def test_noninstallable_names_block_duplicate_requests_and_warm_verification(self):
        for name in ("unknown.unfinished", "custom.pack.unfinished", ".zip", "bare", "part.001"):
            with self.subTest(name=name), fixture() as f:
                f.make_download(name)
                self.assert_withheld(local(f))
                for mode in ("manual", "premium"):
                    self.assert_withheld(f.start(mode=mode))
                self.assertEqual(f.native.queued, [])
            with self.subTest(warm=name), fixture() as f:
                ticket = f.start()["download_id"]
                f.make_download("Unique.zip")
                self.assertEqual(local(f)["status"], "verified")
                f.make_download(name)
                for result in (local(f), local(f, True)["items"][1],
                               f.status(ticket), f.status(ticket, f.open_bridge())):
                    self.assertEqual(result["status"], "ambiguous")
                    self.assert_withheld(result)

    def test_oversize_extensionless_companion_cannot_hide_behind_a_winner(self):
        with fixture() as f:
            f.make_download("Winner.zip")
            incomplete = f.make_download("unknown", incomplete=True)
            pad(sidecar(incomplete), 1048577)
            for result in (local(f), local(f, True), f.start(mode="premium")):
                self.assert_withheld(result)
                self.assertEqual(result["coverage"], "incomplete")
            self.assertFalse(f.native.queued)

    def test_default_and_integer_equivalents_prevent_absence_and_handoff(self):
        for kwargs in ({}, {"repository": "Nexus", "mod": "+91", "file": "00042"},
                       {"repository": "Nexus", "mod": '" 091 "', "file": '"+42"'},
                       {"repository": "nexus"}, {"game": "skyrimspecialedition"}, {"game": ""}):
            with self.subTest(kwargs=kwargs), fixture() as f:
                legacy(f.make_download("Ambiguous.7z"), **kwargs)
                self.assert_withheld(local(f))
                for mode in ("manual", "premium"):
                    result = f.start(mode=mode)
                    self.assert_withheld(result)
                    self.assertEqual(result["reason"], "download_identity_unverified")
                    self.assertFalse(result["new_download_submitted"])
                    self.assertNotIn("download_id", result)
                self.assertFalse(f.native.queued)
                self.assertIsNone(f.bridge._pacing_marker())

    def test_rival_is_per_target_and_independent_of_enumeration_order(self):
        for first in (True, False):
            with self.subTest(first=first), fixture() as f:
                ticket = f.start(mode="premium")["download_id"]
                if first:
                    legacy(f.make_download("Rival.zip"))
                f.make_download("A.zip")
                other = f.make_download("B.zip", file_id=43)
                if not first:
                    legacy(f.make_download("Rival.zip"))
                for item in (local(f), f.status(ticket), f.status(ticket, f.open_bridge())):
                    self.assert_withheld(item)
                batch = local(f, True)
                good, blocked = batch["items"]
                self.assertEqual(good["archive"]["path"], str(other))
                self.assert_withheld(blocked)
                self.assertNotIn("A.zip", json.dumps(batch))
                self.assert_withheld(f.retry(ticket))
                self.assertEqual(len(f.native.queued), 1)

    def test_default_or_alternate_ids_for_proven_other_files_do_not_block(self):
        with fixture() as f:
            for i, row in enumerate(({"game": "skyrim"}, {"mod": "92"}, {"file": "+00043"},
                                     {"repository": "Other"}, {"repository": "Nexus", "mod": "+92"})):
                legacy(f.make_download(f"other{i}.zip"), **row)
            self.assertEqual(local(f)["status"], "not_found")
            self.assertEqual(f.start(mode="premium")["status"], "tracking_native_request")
            exact = f.make_download("Found.zip")
            self.assertEqual(local(f)["archive"]["path"], str(exact))

    def test_rival_appearing_after_reservation_stops_manual_and_premium(self):
        for mode in ("manual", "premium"):
            for implicit in (True, False):
                with self.subTest(mode=mode, implicit=implicit), fixture() as f:
                    reserve = f.bridge._reserve

                    def arrive(record):
                        ok = reserve(record)
                        if implicit:
                            legacy(f.make_download("New.zip"))
                        else:
                            f.make_download("unknown", incomplete=True)
                        return ok

                    with patch.object(f.bridge, "_reserve", side_effect=arrive):
                        blocked = f.start(mode=mode)
                    self.assertEqual(blocked["status"], "submission_blocked")
                    self.assertFalse(blocked["new_download_submitted"])
                    self.assertNotIn("url", blocked)
                    self.assertEqual(f.start(mode=mode)["download_id"], blocked["download_id"])
                    self.assertFalse(f.native.queued)
                    self.assertIsNone(f.bridge._pacing_marker())

    def test_retry_distinguishes_another_complete_id_from_an_unresolved_rival(self):
        with fixture() as f:
            ticket = f.start(mode="premium")["download_id"]
            payload = f.make_download("Legacy.zip")
            legacy(payload, file="+00042")
            self.assert_withheld(f.status(ticket))
            self.assert_withheld(f.retry(ticket))
            self.assertEqual(len(f.native.queued), 1)
            legacy(payload, file="+00043")
            self.assertEqual(f.status(ticket)["status"], "no_archive")
            result = f.retry(ticket)
            self.assertEqual(result["status"], "tracking_native_request")
            self.assertEqual([x[2] for x in f.native.queued], [42, 42])

    def test_bare_unfinished_arrival_after_request_prevents_retry_and_absence(self):
        for name in ("unknown.unfinished", "bare.pack.unfinished", ".zip.unfinished"):
            with self.subTest(name=name), fixture() as f:
                ticket = f.start(mode="premium")["download_id"]
                (f.downloads / name).write_bytes(b"partial")
                self.assertNotEqual(f.status(ticket)["status"], "no_archive")
                with self.assertRaisesRegex(ValueError, "no readable identifying metadata"):
                    f.retry(ticket)
                self.assertEqual([x[2] for x in f.native.queued], [42])

    def test_unresolved_candidate_never_unlocks_an_orphan_or_prior_alias(self):
        with fixture() as f:
            baseline = archive.capture_archive_baseline(f.downloads, TARGET)
            partial = f.make_download("One.7z", incomplete=True)
            legacy(partial)
            partial.unlink()
            with self.assertRaises(archive.IncompleteDownloadIdentity):
                archive.capture_retry_baseline(f.downloads, TARGET, baseline)
            legacy(partial, file="43")
            with self.assertRaisesRegex(ValueError, "already present"):
                archive.capture_retry_baseline(f.downloads, TARGET, baseline, expected_name="One.7z")

    def test_confirmed_transfer_start_cannot_survive_a_late_competitor(self):
        with fixture() as f:
            baseline = archive.capture_archive_baseline(f.downloads, TARGET)
            active = f.make_download("Exact.zip", incomplete=True)
            legacy(active, repository="Nexus")
            proof = archive.capture_nexus_transfer_start(f.downloads, TARGET, baseline)
            self.assertIsNotNone(proof)
            legacy(f.make_download("unknown", incomplete=True))
            self.assertIsNone(archive.capture_nexus_transfer_start(f.downloads, TARGET, baseline))
            self.assertFalse(archive.revalidate_nexus_transfer_start(f.downloads, TARGET, baseline, proof))

    def test_rival_cannot_release_an_earlier_transfer_after_restart(self):
        for implicit in (True, False):
            with self.subTest(implicit=implicit), fixture() as f:
                ticket = f.start(mode="premium")["download_id"]
                f.make_download("Exact.zip")
                if implicit:
                    legacy(f.make_download("Unknown.zip"))
                else:
                    f.make_download("unknown", incomplete=True)
                engine = f.open_bridge()
                f.native.category = 3
                for _ in range(3):
                    f.now += 6
                    result = f.start(mode="premium", url=NEXT, bridge=engine)
                    self.assertEqual(result["status"], "waiting_for_previous_download")
                    self.assertEqual(result["previous_download_id"], ticket)
                self.assertEqual([item[2] for item in f.native.queued], [42])

    def test_rival_sidecar_changes_between_scan_and_final_check(self):
        with fixture() as f:
            rival = f.make_download("unknown", file_id=41, incomplete=True)
            legacy(rival, file="41")
            baseline, evidence = archive.inspect_nexus_submission(f.downloads, TARGET)
            self.assertTrue(archive.revalidate_nexus_start_baseline(f.downloads, TARGET, baseline, evidence))
            legacy(rival)
            self.assertFalse(archive.revalidate_nexus_start_baseline(f.downloads, TARGET, baseline, evidence))
            self.assertFalse(archive.revalidate_nexus_submission(f.downloads, TARGET, baseline))

    def test_unrelated_orphan_with_identified_other_id_does_not_obscure_finished_archive(self):
        with fixture() as f:
            orphan = f.make_download("unknown", incomplete=True)
            legacy(orphan, file="41")
            orphan.unlink()
            f.make_download("A.zip")
            self.assertEqual(local(f)["status"], "verified")

    def test_batch_projects_each_sidecar_once_before_rechecking(self):
        with fixture() as f:
            for i in range(17):
                f.make_download(f"unrelated{i}.7z", file_id=i + 1)
            targets = [dict(TARGET, file_id=fid) for fid in range(41, 49)]
            classifier = "_nexus_identity" if hasattr(archive, "_nexus_identity") else "_matches"
            with patch.object(archive, classifier, wraps=getattr(archive, classifier)) as project:
                _, rows = archive.inspect_existing_nexus_archives(f.downloads, targets)
            self.assertEqual([r["status"] for r in rows], ["not_found"] * 8)
            self.assertEqual(project.call_count, 17)
