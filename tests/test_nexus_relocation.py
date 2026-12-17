"""Offline exact-request recovery across restarts and Downloads moves."""
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from mo2_codex_bridge.nexus_downloads import NexusDownloads
from test_nexus_downloads import CATALOG, FILE_URL, FakeNative, InlineExecutor


class RelocationTests(TestCase):
    def setUp(self):
        area = TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.root = Path(area.name)
        self.downloads = self.root / "downloads"
        self.downloads.mkdir()
        self.now = 100.0
        self.native = FakeNative()
        self.organizer = SimpleNamespace(
            appVersion=lambda: SimpleNamespace(displayString=lambda *_: "2.5.2"),
            managedGame=lambda: SimpleNamespace(
                gameShortName=lambda: "SkyrimSE", gameNexusName=lambda: "skyrimspecialedition"),
            downloadsPath=lambda: str(self.downloads),
        )
        self.engine = self.open()
        first = self.start(42)
        self.assertEqual(first["status"], "tracking_native_request")
        self.original = first["download_id"]
        self.original_receipt = self.engine._receipt_path(self.original).read_bytes()
        self.assert_preserved()

    def open(self):
        engine = NexusDownloads(self.organizer, self.root / "data", native=self.native, clock=lambda: self.now,
                                catalog=lambda *_: CATALOG, executor=InlineExecutor())
        self.addCleanup(engine.close)
        return engine

    def start(self, file_id):
        self.native.category = 1 if file_id == 42 else 3
        url = FILE_URL.replace("file_id=42", f"file_id={file_id}")
        return self.engine.start({"url": url, "mode": "premium"}, revalidate=lambda: None)

    def write_archive(self, root, *, payload=b"archive", incomplete=False):
        path = root / ("known.zip.unfinished" if incomplete else "known.zip")
        path.write_bytes(payload)
        Path(str(path) + ".meta").write_text(
            "[General]\nrepository=Nexus\ngameName=SkyrimSE\nmodID=91\nfileID=42\n"
            f"paused={'true' if incomplete else 'false'}\nremoved=false\n", encoding="utf-8")
        return path

    def assert_preserved(self):
        self.assertEqual(self.engine._pacing_marker(), self.original)
        self.assertEqual(self.engine._receipt_path(self.original).read_bytes(), self.original_receipt)
        self.assertEqual([row[2] for row in self.native.queued], [42])

    def change_folder(self, *, rename=False):
        old = self.downloads
        self.downloads = self.root / "moved downloads"
        if rename:
            old.rename(self.downloads)
        else:
            self.downloads.mkdir()
        self.engine.close()
        self.engine = self.open()
        return old

    def check_move(self):
        wait = self.start(43)
        self.assertEqual(wait["reason"], "downloads_relocation_checking")
        self.assertEqual(wait["previous_download_id"], self.original)
        self.assertEqual(wait["next_read_only_check"], {"action": "snapshot", "params": {"compact": True}})
        self.assertFalse(wait["new_download_submitted"])
        self.assertNotIn("download_id", wait)
        self.assert_preserved()
        self.now += 6
        return self.start(43)

    def assert_accepted_move(self, result):
        self.assertEqual(result["status"], "tracking_native_request")
        self.assertEqual([row[2] for row in self.native.queued], [42, 43])
        self.assertEqual(self.engine._pacing_marker(), result["download_id"])
        self.assertEqual(self.engine._receipt_path(self.original).read_bytes(), self.original_receipt)
        item = self.engine._read(result["download_id"])
        self.assertEqual(Path(item["downloads_root"]), self.downloads)

    def test_first_verified_absence_after_restart_unlocks_a_new_request(self):
        self.engine.close()
        self.engine = self.open()
        self.assertIsNone(self.engine.pacing)
        self.assertEqual(self.engine.status({"download_id": self.original})["status"], "checking_archive")
        self.assertEqual(self.engine.status({"download_id": self.original})["status"], "no_archive")
        self.assertEqual(self.start(43)["status"], "download_paced")
        self.assert_preserved()
        self.now += 6
        self.assert_accepted_move(self.start(43))

    def test_absence_from_a_different_marker_is_not_used(self):
        self.engine.close()
        self.engine = self.open()
        self.assertEqual(self.engine.status({"download_id": self.original})["status"], "checking_archive")
        with patch.object(self.engine, "_pacing_marker", return_value="f" * 64):
            self.assertEqual(self.engine.status({"download_id": self.original})["status"], "no_archive")
        self.assertIsNone(self.engine.pacing)
        self.assert_preserved()

    def test_verified_old_completion_allows_a_distinct_empty_new_root(self):
        self.write_archive(self.downloads)
        self.change_folder()
        result = self.check_move()
        self.assert_accepted_move(result)
        with self.assertRaisesRegex(ValueError, "Restore that location"):
            self.engine.status({"download_id": self.original})
        with self.assertRaisesRegex(ValueError, "Restore that location"):
            self.engine.retry({"download_id": self.original, "expected_profile": "Test",
                               "expected_revision": "current"}, revalidate=lambda: None)

    def test_same_directory_object_rename_can_verify_old_completion(self):
        self.write_archive(self.downloads)
        old = self.change_folder(rename=True)
        self.assertFalse(old.exists())
        self.assert_accepted_move(self.check_move())

    def test_verified_copied_archive_allows_new_distinct_file(self):
        archive = self.write_archive(self.downloads)
        self.change_folder()
        for path in (archive, Path(str(archive) + ".meta")):
            shutil.copyfile(path, self.downloads / path.name)
        self.assert_accepted_move(self.check_move())

    def test_nonidentical_copy_keeps_disagreement_on_hold(self):
        self.write_archive(self.downloads)
        self.change_folder()
        self.write_archive(self.downloads, payload=b"differ!")
        self.assertEqual(self.check_move()["reason"], "downloads_relocation_unverified")
        self.assert_preserved()

    def test_paused_work_in_original_location_blocks_relocation(self):
        self.write_archive(self.downloads, incomplete=True)
        self.change_folder()
        self.assertEqual(self.check_move()["reason"], "downloads_relocation_unverified")
        self.assert_preserved()

    def test_inaccessible_original_location_keeps_marker(self):
        self.write_archive(self.downloads)
        old = self.change_folder()
        old.rename(self.root / "old folder no longer configured")
        self.assertEqual(self.check_move()["reason"], "downloads_relocation_unverified")
        self.assert_preserved()

    def test_partial_in_target_location_is_a_collision(self):
        self.write_archive(self.downloads)
        self.change_folder()
        self.write_archive(self.downloads, incomplete=True)
        self.assertEqual(self.check_move()["reason"], "downloads_relocation_unverified")
        self.assert_preserved()

    def test_copied_raw_partial_blocks_move_with_idle_native_queue(self):
        archive = self.write_archive(self.downloads, incomplete=True)
        self.change_folder()
        copied = self.downloads / "unknown-copy.zip.unfinished"
        shutil.copyfile(archive, copied)
        archive.unlink()
        Path(str(archive) + ".meta").unlink()
        self.assertTrue(self.native.idle)
        self.assertEqual(self.check_move()["reason"], "downloads_relocation_unverified")
        self.assert_preserved()

    def test_move_after_completed_archive_checks_all_unfinished_suffixes(self):
        self.write_archive(self.downloads)
        self.change_folder()
        for stem in ("unknown", "custom.pack", ".zip"):
            with self.subTest(stem=stem):
                copy = self.downloads / (stem + ".unfinished")
                copy.write_bytes(b"partial")
                self.assertEqual(self.check_move()["reason"], "downloads_relocation_unverified")
                self.assert_preserved()
                copy.unlink()
                self.engine.close()
                self.engine = self.open()

    def test_legacy_competitor_in_relocated_folder_withholds_successor(self):
        self.write_archive(self.downloads)
        self.change_folder()
        payload = self.write_archive(self.downloads)
        meta = Path(str(payload) + ".meta")
        meta.write_bytes(meta.read_bytes().replace(b"repository=Nexus", b""))
        self.assertEqual(self.check_move()["reason"], "downloads_relocation_unverified")
        self.assert_preserved()

    def test_leftover_temporary_sidecar_does_not_block_verified_copy(self):
        archive = self.write_archive(self.downloads)
        self.change_folder()
        sidecar = Path(str(archive) + ".meta")
        shutil.copyfile(archive, self.downloads / archive.name)
        shutil.copyfile(sidecar, self.downloads / sidecar.name)
        shutil.copyfile(sidecar, self.downloads / (archive.name + ".unfinished.meta"))
        self.assert_accepted_move(self.check_move())

    def test_raw_partial_appearing_after_reservation_prevents_handoff(self):
        self.write_archive(self.downloads)
        self.change_folder()
        self.assertEqual(self.start(43)["reason"], "downloads_relocation_checking")
        self.now += 6
        reserve = self.engine._reserve

        def after_reservation(record):
            accepted = reserve(record)
            (self.downloads / "unknown-copy.zip.unfinished").write_bytes(b"partial")
            return accepted

        with patch.object(self.engine, "_reserve", side_effect=after_reservation):
            self.assertEqual(self.start(43)["status"], "submission_blocked")
        self.assert_preserved()

    def test_no_worker_is_started_until_native_queue_is_confirmed_idle(self):
        self.change_folder()
        self.native.idle = False
        with patch.object(self.engine, "_observe_relocation") as inspect:
            self.assertEqual(self.start(43)["reason"], "downloads_relocation_queue_busy")
            inspect.assert_not_called()
        self.assert_preserved()

    def test_previous_archive_changes_after_new_reservation_prevent_handoff(self):
        archive = self.write_archive(self.downloads)
        self.change_folder()
        self.assertEqual(self.start(43)["reason"], "downloads_relocation_checking")
        self.now += 6
        reserve = self.engine._reserve

        def after_reservation(record):
            accepted = reserve(record)
            archive.write_bytes(b"differ!")
            return accepted

        with patch.object(self.engine, "_reserve", side_effect=after_reservation):
            self.assertEqual(self.start(43)["status"], "submission_blocked")
        self.assert_preserved()
