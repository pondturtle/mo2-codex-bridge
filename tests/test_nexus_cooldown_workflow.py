"""Offline regressions for shared catalog cooldowns and exact metadata timeouts."""
from concurrent.futures import Future, ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from mo2_codex_bridge import nexus_catalog
from mo2_codex_bridge.nexus_catalog import PublicCatalogBackoff, PublicCatalogCooldown, PublicCatalogError
from mo2_codex_bridge.nexus_downloads import NexusDownloads


GAME = "skyrimspecialedition"
MOD_URL = "https://www.nexusmods.com/skyrimspecialedition/mods/91"
FILE_URL = MOD_URL + "?tab=files&file_id=42"


class InlineExecutor:
    def submit(self, operation, *args):
        work = Future()
        try:
            work.set_result(operation(*args))
        except Exception as error:
            work.set_exception(error)
        return work

    def shutdown(self, **kwargs):
        pass


class CooldownTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.mono = 1000.0
        self.wall = 123456.0
        self.gate = self.reopen()
        timer = patch.object(nexus_catalog.CatalogCancellation, "watch")
        timer.start()
        self.addCleanup(timer.stop)

    def reopen(self, name="data"):
        return PublicCatalogCooldown(self.root / name, clock=lambda: self.mono, wall_clock=lambda: self.wall)

    @staticmethod
    def refuse(seconds):
        raise PublicCatalogBackoff(seconds)

    def hold(self, seconds=20, gate=None):
        with self.assertRaises(PublicCatalogBackoff):
            (self.gate if gate is None else gate).request(lambda: self.refuse(seconds))

    @staticmethod
    def response(status, headers=(), body=b""):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status = status
        response.getheaders.return_value = headers
        response.getheader.side_effect = lambda key, default=None: dict(headers).get(key, default)
        response.read.return_value = body
        return response

    def test_already_queued_workers_do_not_dispatch_after_retry_after(self):
        response = self.response(429, [("Retry-After", "20")])
        receiving = Event()
        release = Event()
        queued = Event()

        def get_response():
            receiving.set()
            if not release.wait(5):
                raise TimeoutError("Fixture timed out")
            return response

        transport = MagicMock()
        transport.return_value.getresponse.side_effect = get_response

        def fetch_queued():
            queued.set()
            return nexus_catalog.fetch_public_files(GAME, 92, cooldown=self.gate)

        with ThreadPoolExecutor(max_workers=2) as pool, patch.object(nexus_catalog.http.client, "HTTPSConnection", transport):
            first = pool.submit(nexus_catalog.fetch_public_files, GAME, 91, cooldown=self.gate)
            try:
                self.assertTrue(receiving.wait(5))
                second = pool.submit(fetch_queued)
                self.assertTrue(queued.wait(5))
            finally:
                release.set()
            for worker in (first, second):
                with self.assertRaises(PublicCatalogBackoff) as waited:
                    worker.result(timeout=5)
                self.assertEqual(waited.exception.retry_after_seconds, 20)
        self.assertEqual(self.reopen().remaining(), 20)
        transport.return_value.request.assert_called_once()

    def test_second_post_rechecks_hold_noticed_between_queries(self):
        game_response = self.response(200, [("Content-Type", "application/json")], b'{"data":{"game":{"id":"5","domainName":"skyrimspecialedition"}}}')
        other_response = self.response(503, [("Retry-After", "40")])
        transport = MagicMock()
        transport.return_value.getresponse.side_effect = [game_response, other_response]
        bound_game = nexus_catalog._bound_game

        def other_item_gets_a_hold(row, domain):
            with self.assertRaises(PublicCatalogBackoff):
                nexus_catalog.fetch_public_files(GAME, 92, cooldown=self.gate)
            return bound_game(row, domain)

        with (patch.object(nexus_catalog.http.client, "HTTPSConnection", transport),
              patch.object(nexus_catalog, "_bound_game", side_effect=other_item_gets_a_hold),
              self.assertRaises(PublicCatalogBackoff) as waited):
            nexus_catalog.fetch_public_files(GAME, 91, cooldown=self.gate)
        self.assertEqual(waited.exception.retry_after_seconds, 40)
        self.assertEqual(transport.return_value.request.call_count, 2)

    def test_restart_keeps_the_hold_scoped_to_original_data_directory(self):
        self.hold(40)
        self.mono += 17
        self.wall += 17
        reopened = self.reopen()
        would_dispatch = Mock()
        with self.assertRaises(PublicCatalogBackoff) as waited:
            reopened.request(would_dispatch)
        self.assertEqual(waited.exception.retry_after_seconds, 23)
        would_dispatch.assert_not_called()
        self.reopen("different-data").request(would_dispatch)
        would_dispatch.assert_called_once()

    def test_already_running_peer_reads_the_active_hold_and_stays_scoped(self):
        peer = self.reopen()
        isolated = self.reopen("isolated-data")
        self.assertEqual(peer.remaining(), 0)
        self.hold(40)
        self.mono += 17
        self.wall += 17
        self.assertEqual(peer.remaining(), 23)
        dispatch = Mock()
        with self.assertRaises(PublicCatalogBackoff) as waited:
            peer.request(dispatch)
        self.assertEqual(waited.exception.retry_after_seconds, 23)
        dispatch.assert_not_called()
        isolated.request(dispatch)
        dispatch.assert_called_once()
        self.mono += 23
        self.wall += 23
        self.assertEqual(peer.remaining(), 0)
        peer.request(dispatch)
        self.assertEqual(dispatch.call_count, 2)

    def test_a_replacement_can_extend_but_cannot_shorten_a_known_hold(self):
        peer = self.reopen()
        self.hold(20)
        self.assertEqual(peer.remaining(), 20)
        path = self.gate._path()
        earlier = path.read_bytes()
        nexus_catalog.atomic_write(path, earlier.replace(b'"seconds":20', b'"seconds":50'))
        self.assertEqual(peer.remaining(), 50)
        nexus_catalog.atomic_write(path, earlier)
        self.assertEqual(peer.remaining(), 50)

    @unittest.skipUnless(os.name == "nt", "The bridge's shared dispatch uses the Windows mutex")
    def test_another_process_blocks_dispatch_and_publishes_to_an_existing_peer(self):
        data = self.root / "process-data"
        peer = PublicCatalogCooldown(data)
        signal = self.root / "child-holds-dispatch"
        release = self.root / "release-child"
        worker = r"""
import sys
from pathlib import Path
from time import monotonic, sleep
sys.path.insert(0, sys.argv[1])
from mo2_codex_bridge.nexus_catalog import PublicCatalogBackoff, PublicCatalogCooldown
data, signal, release = map(Path, sys.argv[2:])
def response():
    signal.write_bytes(b'')
    deadline = monotonic() + 10
    while not release.exists() and monotonic() < deadline:
        sleep(0.01)
    if not release.exists():
        raise TimeoutError('No release signal')
    raise PublicCatalogBackoff(120)
try:
    PublicCatalogCooldown(data).request(response)
except PublicCatalogBackoff:
    sys.exit(0)
raise AssertionError('The fixture did not publish its cooldown')
"""
        root = str(Path(__file__).resolve().parents[1])
        with subprocess.Popen([sys.executable, "-B", "-c", worker, root, str(data), str(signal), str(release)],
                              cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              executable=sys.executable, creationflags=subprocess.CREATE_NO_WINDOW) as child:
            try:
                deadline = monotonic() + 8
                while not signal.exists() and child.poll() is None and monotonic() < deadline:
                    sleep(0.01)
                self.assertTrue(signal.exists(), "Child process did not acquire the dispatch mutex")
                self.assertEqual(peer.remaining(), 0)
                self.assertFalse(release.exists())
                dispatch = Mock()
                with self.assertRaisesRegex(PublicCatalogError, "timed out waiting"):
                    peer.request(dispatch, timeout=0)
                with self.assertRaisesRegex(PublicCatalogError, "was canceled"):
                    peer.request(dispatch, cancelled=lambda: True)
                dispatch.assert_not_called()
                release.write_bytes(b'')
                _out, error = child.communicate(timeout=10)
                self.assertEqual(child.returncode, 0, error)
            finally:
                if child.poll() is None:
                    child.kill()
        with self.assertRaises(PublicCatalogBackoff) as waited:
            peer.request(dispatch)
        self.assertGreaterEqual(waited.exception.retry_after_seconds, 110)
        dispatch.assert_not_called()

    def test_same_directory_peer_rejects_malformed_record_then_recovers(self):
        peer = self.reopen()
        path = self.gate._path()
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b'{"scope":"invalid"}')
        dispatch = Mock()
        with self.assertRaisesRegex(PublicCatalogError, "could not be verified"):
            peer.request(dispatch)
        dispatch.assert_not_called()
        path.unlink()
        peer.request(dispatch)
        dispatch.assert_called_once()

    def test_wall_clock_jump_cannot_shorten_the_hold(self):
        self.hold(40)
        self.mono += 1
        self.wall += 6000
        self.assertEqual(self.reopen().remaining(), 39)

    def test_clock_resets_reanchor_remaining_hold_across_successive_restarts(self):
        for name, new_mono, new_wall in (("new-boot", 2, 125000), ("wall-backward", 1001, 123000)):
            with self.subTest(name=name):
                self.mono, self.wall = 1000, 123456
                self.hold(20, gate=self.reopen(name))
                self.mono, self.wall = new_mono, new_wall
                self.assertEqual(self.reopen(name).remaining(), 20)
                self.mono += 7
                self.wall += 7
                self.assertEqual(self.reopen(name).remaining(), 13)

    def test_reanchor_never_overwrites_a_concurrently_changed_record(self):
        self.hold()
        path = self.gate._path()
        external = path.read_bytes().replace(b'"seconds":20', b'"seconds":99')
        self.mono = 2
        write = nexus_catalog.atomic_write

        def replace_before_check(path, raw, *, before_replace):
            path.write_bytes(external)
            return write(path, raw, before_replace=before_replace)

        with patch.object(nexus_catalog, "atomic_write", side_effect=replace_before_check):
            reopened = self.reopen()
        self.assertEqual(path.read_bytes(), external)
        self.assertEqual(reopened.remaining(), 99)
        self.mono += 20
        self.wall += 20
        dispatch = Mock()
        with self.assertRaises(PublicCatalogBackoff) as waited:
            reopened.request(dispatch)
        self.assertEqual(waited.exception.retry_after_seconds, 79)
        dispatch.assert_not_called()
        self.mono += 79
        self.wall += 79
        reopened.request(dispatch)
        dispatch.assert_called_once()

    def test_unreadable_or_failed_persistence_will_not_dispatch(self):
        dispatch = Mock()
        with patch.object(nexus_catalog, "atomic_write", side_effect=OSError("fixture")):
            self.hold()
        self.mono += 20
        with self.assertRaisesRegex(PublicCatalogError, "could not be verified"):
            self.gate.request(dispatch)
        path = self.gate._path()
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b'{"scope":"broken fixture"}')
        with self.assertRaisesRegex(PublicCatalogError, "could not be verified"):
            self.reopen().request(dispatch)
        dispatch.assert_not_called()


class LookupTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.now = 20.0
        self.callbacks = []
        self.cancellations = []
        game = SimpleNamespace(gameShortName=lambda: "SkyrimSE", gameNexusName=lambda: GAME)
        organizer = SimpleNamespace(managedGame=lambda: game)
        native = SimpleNamespace(request_file=self.request_file)
        self.catalog = Mock(return_value={"files": []})
        self.engine = NexusDownloads(organizer, self.root, native=native, catalog=self.catalog,
                                     clock=lambda: self.now, executor=InlineExecutor())
        self.addCleanup(self.engine.close)

    def request_file(self, game, mod_id, file_id, success, failure):
        self.assertEqual((game, mod_id, file_id), (GAME, 91, 42))
        self.callbacks.append(success)
        attempt = len(self.callbacks)
        return lambda: self.cancellations.append(attempt)

    def exact(self, **params):
        return self.engine.files({"url": FILE_URL, **params})

    def test_zero_retry_after_does_not_cache_an_unavailable_result(self):
        self.catalog.side_effect = [PublicCatalogBackoff(0), {"files": []}]
        wait = self.engine.files({"url": MOD_URL})
        self.assertEqual((wait["status"], wait["retry_after_seconds"]), ("rate_limited", 0))
        self.assertEqual(self.engine.files({"url": MOD_URL})["status"], "available")
        self.assertEqual(self.catalog.call_count, 2)
        self.assertFalse(self.engine.catalog_cooldown._path().exists())

    def test_timed_out_exact_lookup_requires_explicit_read_only_retry(self):
        self.assertEqual(self.exact()["status"], "pending")
        for now in (60, 100, 150):
            self.now = now
            result = self.exact()
            self.assertEqual(result["status"], "unavailable")
            self.assertTrue(result["lookup_timed_out"])
        self.assertEqual(len(self.callbacks), 1)
        self.assertEqual(self.cancellations, [1])
        for _ in range(2):
            self.assertEqual(self.exact(retry_lookup=True)["status"], "pending")
        self.assertEqual(len(self.callbacks), 2)
        raw = {"file_id": 42, "name": "Fixture", "category_id": 1}
        self.callbacks[0](raw)
        self.assertEqual(self.exact()["status"], "pending")
        self.callbacks[1](raw)
        self.assertEqual(self.exact()["status"], "available")

    def test_reply_arriving_after_deadline_cannot_become_verified(self):
        self.exact()
        self.now += 40
        self.callbacks[0]({"file_id": 42, "name": "Fixture", "category_id": 1})
        self.assertTrue(self.exact()["lookup_timed_out"])
        self.assertEqual(len(self.callbacks), 1)
        self.assertEqual(self.cancellations, [1])

    def test_retry_lookup_requires_exact_file_and_a_boolean(self):
        for params in ({"url": MOD_URL, "retry_lookup": True}, {"url": FILE_URL, "retry_lookup": "true"}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.engine.files(params)
        self.assertFalse(self.callbacks)
        self.catalog.assert_not_called()
