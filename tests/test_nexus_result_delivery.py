"""Collect bounded Nexus observations through both read-only actions."""
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from mo2_codex_bridge.nexus_downloads import NexusDownloads
import test_nexus_downloads as fixtures


class NexusResultDeliveryTests(TestCase):
    def setUp(self):
        self.fixture = fixtures.DownloadsFixture()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.bridge = self.fixture.bridge

    @staticmethod
    def exact(file_id):
        return {"url": fixtures.MOD_URL, "file_id": file_id}

    def complete_partial(self, part, filename, file_id=42):
        part.unlink()
        Path(str(part) + ".meta").unlink()
        return self.fixture.make_download(filename, file_id=file_id)

    def test_existing_results_are_collected_before_another_exact_key_enters(self):
        # Exercise the shipped worker pool, with all four checks finished
        # before pressure from the fifth distinct request.
        with ThreadPoolExecutor(max_workers=2) as executor:
            bridge = NexusDownloads(self.fixture.organizer, self.fixture.data,
                                    native=self.fixture.native, executor=executor,
                                    clock=lambda: self.fixture.now)
            self.addCleanup(bridge.close)
            for file_id in range(41, 46):
                self.fixture.make_download(f"Fixture {file_id}.7z", file_id=file_id)
            for file_id in range(41, 45):
                self.assertEqual(bridge.find_archive(self.exact(file_id))["status"], "checking_archive")
            for work in bridge.existing_checks.values():
                work.result(timeout=5)
            busy = bridge.find_archive(self.exact(45))
            self.assertEqual((busy["status"], busy["reason"]), ("busy", "archive_check_capacity"))
            self.assertEqual(busy["next_read_only_check"]["params"]["file_id"], 45)
            for file_id in range(41, 45):
                result = bridge.find_archive(self.exact(file_id))
                self.assertEqual((result["status"], result["file_id"]), ("verified", file_id))
            self.assertEqual(bridge.find_archive(self.exact(45))["status"], "checking_archive")
            next(iter(bridge.existing_checks.values())).result(timeout=5)
            self.assertEqual(bridge.find_archive(self.exact(45))["status"], "verified")
            self.assertFalse(self.fixture.bridge.store.exists())

    def test_tracked_results_are_collected_before_ninth_id_enters(self):
        ids = []
        for file_id in range(41, 50):
            result = self.fixture.start(url=fixtures.MOD_URL + f"?file_id={file_id}")
            ids.append({"download_id": result["download_id"]})
        for file_id in range(41, 50):
            self.fixture.make_download(f"Fixture {file_id}.7z", file_id=file_id)
        for key in ids[:8]:
            self.assertEqual(self.bridge.status(key)["status"], "checking_archive")
        self.assertTrue(all(work.done() for work in self.bridge.checks.values()))
        busy = self.bridge.status(ids[-1])
        self.assertEqual((busy["status"], busy["reason"]), ("busy", "archive_check_capacity"))
        self.assertEqual(busy["next_read_only_check"], {"action": "nexus_download_status", "params": ids[-1]})
        self.assertEqual(len(self.bridge.checks), 8)
        for key in ids[:8]:
            result = self.bridge.status(key)
            self.assertEqual(result["status"], "verified")
            self.assertEqual(result["download_id"], key["download_id"])
        self.assertEqual(self.bridge.status(ids[-1])["status"], "checking_archive")
        self.assertEqual(self.bridge.status(ids[-1])["status"], "verified")
        self.assertEqual(self.fixture.native.queued, [])

    def test_completed_observation_survives_a_slow_poll(self):
        params = self.exact(42)
        self.fixture.make_download("Exact.zip")
        first = self.bridge.find_archive(params)
        self.assertGreater(first["result_retention_seconds"], 65)
        self.fixture.now += 65
        delivered = self.bridge.find_archive(params)
        self.assertEqual((delivered["status"], delivered["file_id"]), ("verified", 42))

    def test_running_work_survives_while_expired_completion_releases_capacity(self):
        # Hold one worker operation without completing it. The other three
        # finish and expire even when one observation failed.
        real_submit = self.bridge.executor.submit
        in_flight = Future()
        with patch.object(self.bridge.executor, "submit", return_value=in_flight):
            first = self.bridge.find_archive(self.exact(41))
        held = next(iter(self.bridge.existing_checks))
        with patch.object(self.bridge, "_inspect_existing_archive", side_effect=OSError("fixture")):
            for file_id in range(42, 45):
                self.assertEqual(self.bridge.find_archive(self.exact(file_id))["status"], "checking_archive")
        self.fixture.now += first["result_retention_seconds"]
        with patch.object(self.bridge.executor, "submit", wraps=real_submit) as submit:
            self.assertEqual(self.bridge.find_archive(self.exact(45))["status"], "checking_archive")
            submit.assert_called_once()
        self.assertIs(self.bridge.existing_checks[held], in_flight)
        self.assertEqual(len(self.bridge.existing_checks), 2)

    def test_uncollected_old_progress_triggers_refresh_without_returning_it(self):
        receipt = self.fixture.start(mode="premium")
        args = {"download_id": receipt["download_id"]}
        part = self.fixture.make_download("Transition.zip", incomplete=True)
        started = self.bridge.status(args)
        self.assertEqual(started["status"], "checking_archive")
        self.complete_partial(part, "Transition.zip")
        self.fixture.now += 600
        refreshed = self.bridge.status(args)
        self.assertEqual((refreshed["status"], refreshed["reason"]), ("checking_archive", "result_expired"))
        self.assertEqual(refreshed["next_read_only_check"], started["next_read_only_check"])
        self.assertNotIn("archive", refreshed)
        self.assertEqual(self.bridge.status(args)["status"], "verified")
        self.assertEqual(len(self.fixture.native.queued), 1)

    def test_changed_progress_is_refreshed_inside_the_collection_window(self):
        args = {"download_id": self.fixture.start(mode="premium")["download_id"]}
        part = self.fixture.make_download("Transition.zip", incomplete=True)
        self.assertEqual(self.bridge.status(args)["status"], "checking_archive")
        archive = self.complete_partial(part, "Transition.zip")
        self.fixture.now += 6
        refreshed = self.bridge.status(args)
        self.assertEqual((refreshed["status"], refreshed["reason"]), ("checking_archive", "progress_changed"))
        self.assertNotIn("archive", refreshed)
        self.assertEqual(self.bridge.status(args)["archive"]["path"], str(archive))

    def test_changed_cancellation_blocker_is_not_reported_from_a_retained_result(self):
        args = {"download_id": self.fixture.start(mode="premium")["download_id"]}
        unknown = self.fixture.downloads / "Unidentified import.zip"
        unknown.write_bytes(b"a fixture archive without metadata")
        self.assertEqual(self.bridge.status(args)["status"], "checking_archive")
        unknown.unlink()
        refresh = self.bridge.status(args)
        self.assertEqual((refresh["status"], refresh["reason"]), ("checking_archive", "progress_changed"))
        self.assertNotIn("blockers", refresh)
        self.assertEqual(self.bridge.status(args)["status"], "no_archive")

    def test_expired_verified_result_does_not_confirm_pacing_without_new_evidence(self):
        args = {"download_id": self.fixture.start(mode="premium")["download_id"]}
        self.fixture.make_download("Verified.zip")
        pending = self.bridge.status(args)
        self.fixture.now += pending["result_retention_seconds"]
        self.assertEqual(self.bridge.status(args)["reason"], "result_expired")
        self.assertNotIn("confirmed", self.bridge.pacing)
        self.assertEqual(self.bridge.status(args)["status"], "verified")
        self.assertIn("confirmed", self.bridge.pacing)
