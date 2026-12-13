"""Heavy-read admission and cancellation at the native MO2 launch boundary."""
import ast
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from mo2_codex_bridge import nexus_archive
from mo2_codex_bridge.nexus_downloads import NexusDownloads
import test_nexus_downloads as fixtures


class HeavyArchiveReadTests(TestCase):
    @classmethod
    def setUpClass(cls):
        source = Path(__file__).resolve().parents[1] / "mo2_codex_bridge" / "plugin.py"
        tree = ast.parse(source.read_text(encoding="utf-8"))
        plugin = next(node for node in tree.body if isinstance(node, ast.ClassDef))
        before_run = next(node for node in plugin.body if isinstance(node, ast.FunctionDef)
                          and node.name == "before_run")
        namespace = {}
        exec(compile(ast.Module(body=[before_run], type_ignores=[]), str(source), "exec"), namespace)
        cls.before_run = staticmethod(namespace["before_run"])

    def setUp(self):
        self.fixture = fixtures.DownloadsFixture()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.running = set()
        self.engine = self.fixture.open_bridge(read_blocked=lambda: bool(self.running))
        self.launch = r"C:\Fixture\SkyrimSE.exe"
        self.owner = SimpleNamespace(busy=False, ops=SimpleNamespace(
            nexus=self.engine, running=SimpleNamespace(starting=self.running.add)))
        self.lookup = {"url": fixtures.FILE_URL}

    def threaded_engine(self):
        pool = ThreadPoolExecutor(max_workers=1)
        engine = NexusDownloads(self.fixture.organizer, self.fixture.data, native=self.fixture.native,
                                catalog=lambda *_: fixtures.CATALOG, clock=lambda: self.fixture.now,
                                read_blocked=lambda: bool(self.running), executor=pool)
        self.addCleanup(pool.shutdown, wait=True)
        self.addCleanup(engine.close)
        self.owner.ops.nexus = engine
        return engine, pool

    def test_receipt_can_be_read_during_play_and_checked_again_after_exit(self):
        submitted = self.fixture.start(mode="premium", bridge=self.engine)
        tracked = {"download_id": submitted["download_id"]}
        original = self.engine._receipt_path(tracked["download_id"]).read_bytes()
        archive = self.fixture.make_download("Fixture.7z")
        self.assertEqual(self.engine.status(tracked)["status"], "checking_archive")
        self.assertEqual(self.engine.find_archive(self.lookup)["status"], "checking_archive")
        self.assertTrue(all(future.done() for future in (*self.engine.checks.values(),
                                                        *self.engine.existing_checks.values())))
        self.assertTrue(self.before_run(self.owner, self.launch))
        self.assertFalse(self.engine.checks)
        self.assertFalse(self.engine.existing_checks)
        with patch.object(self.engine.executor, "submit", side_effect=AssertionError("Heavy worker scheduled")):
            status = self.engine.status(tracked)
            lookup = self.engine.find_archive(self.lookup)
        for response, action in ((status, "nexus_download_status"), (lookup, "nexus_find_archive")):
            self.assertEqual((response["status"], response["reason"]), ("deferred", "game_or_tool_running"))
            self.assertNotIn("archive", response)
            self.assertEqual(response["next_read_only_check"]["action"], action)
        self.assertEqual(status["download_id"], tracked["download_id"])
        self.assertEqual(status["next_read_only_check"]["params"], tracked)
        self.running.clear()
        self.assertEqual(self.engine.status(tracked)["status"], "checking_archive")
        result = self.engine.status(tracked)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["archive"]["path"], str(archive))
        self.assertEqual(self.engine._receipt_path(tracked["download_id"]).read_bytes(), original)
        self.assertEqual([row[2] for row in self.fixture.native.queued], [42])

    def test_launch_cancels_a_worker_waiting_to_start(self):
        engine, pool = self.threaded_engine()
        release = Event()
        blocker = pool.submit(release.wait, 6)
        try:
            self.assertEqual(engine.find_archive(self.lookup)["status"], "checking_archive")
            future = next(iter(engine.existing_checks.values()))
            self.assertFalse(future.running())
            self.assertTrue(self.before_run(self.owner, self.launch))
            self.assertTrue(future.cancelled())
            self.assertEqual(engine.find_archive(self.lookup)["status"], "deferred")
        finally:
            release.set()
        self.assertTrue(blocker.result(timeout=6))

    def test_launch_cancels_an_active_hash_and_releases_both_file_handles(self):
        archive = self.fixture.make_download("Fixture.7z")
        sidecar = archive.with_suffix(".7z.meta")
        original_meta = sidecar.read_bytes()
        engine, _ = self.threaded_engine()
        opened = Event()
        release = Event()
        actual_open = nexus_archive._stable_read
        payload_reads = []

        class PausedPayload:
            def __init__(self, stream):
                self.stream = stream

            def fileno(self):
                return self.stream.fileno()

            def read(self, size):
                chunk = self.stream.read(size)
                payload_reads.append(chunk)
                if len(payload_reads) == 1:
                    opened.set()
                    if not release.wait(6):
                        raise RuntimeError("Archive fixture did not receive its launch signal")
                return chunk

        @contextmanager
        def observed_open(path, limit):
            with actual_open(path, limit) as (stream, size):
                yield (PausedPayload(stream) if path == archive else stream), size

        with (patch.object(nexus_archive, "_stable_read", observed_open),
              patch.object(nexus_archive, "_ARCHIVE_CHUNK", 2)):
            try:
                self.assertEqual(engine.find_archive(self.lookup)["status"], "checking_archive")
                future = next(iter(engine.existing_checks.values()))
                self.assertTrue(opened.wait(6))
                if os.name == "nt":
                    with self.assertRaises(PermissionError):
                        archive.open("r+b").close()
                    # The exact metadata is now sampled briefly and checked
                    # again at delivery, even while a long hash is running.
                    sidecar.write_bytes(original_meta.replace(b"fileID=42", b"fileID=41"))
                    self.assertNotEqual(sidecar.read_bytes(), original_meta)
                self.assertTrue(self.before_run(self.owner, self.launch))
                self.assertEqual(engine.find_archive(self.lookup)["status"], "deferred")
                self.running.clear()
            finally:
                release.set()
            observed = future.result(timeout=6)[0]
        self.assertEqual(observed[1]["status"], "cancelled")
        self.assertEqual(payload_reads, [b"ar"])
        archive.write_bytes(b"archive")
        sidecar.write_bytes(original_meta)
        self.assertFalse(engine.existing_checks)
        self.assertFalse(self.fixture.native.queued)

    def test_cancelled_relocation_drops_work_without_releasing_previous_request(self):
        self.fixture.start(mode="premium", bridge=self.engine)
        marker = self.engine._pacing_marker()
        self.fixture.make_download("Completed.zip")
        self.fixture.organizer.downloadsPath = lambda: str(self.fixture.downloads / "moved")
        Path(self.fixture.organizer.downloadsPath()).mkdir()
        self.fixture.native.category = 4
        claimed = self.fixture.start(mode="premium", bridge=self.engine,
                                     url=fixtures.MOD_URL + "?file_id=41")
        self.assertEqual(claimed["reason"], "downloads_relocation_checking")
        relocation = self.engine.pacing["relocation"]
        self.assertTrue(relocation["future"].done())
        self.assertTrue(self.before_run(self.owner, self.launch))
        self.assertNotIn("future", relocation)
        self.assertNotIn("proof", relocation)
        self.assertEqual(self.engine._pacing_marker(), marker)
        self.running.clear()
        resumed = self.fixture.start(mode="premium", bridge=self.engine,
                                     url=fixtures.MOD_URL + "?file_id=41")
        self.assertEqual(resumed["reason"], "downloads_relocation_checking")
        self.assertEqual([row[2] for row in self.fixture.native.queued], [42])
