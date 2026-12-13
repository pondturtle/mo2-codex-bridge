"""Use real workers, a fake HTTPS peer and no MO2 or network access."""
from concurrent.futures import Future
import gc
import json
import socket
from tempfile import TemporaryDirectory
from threading import Event, get_ident
from time import monotonic
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from weakref import ref

from mo2_codex_bridge import nexus_catalog
from mo2_codex_bridge.nexus_catalog import (
    CatalogCancellation, PublicCatalogBackoff, PublicCatalogCooldown, PublicCatalogError,
)
from mo2_codex_bridge.nexus_downloads import NexusDownloads


GAME = {"id": 1704, "domainName": "skyrimspecialedition"}
MOD = {"modId": 91, "adultContent": False, "game": GAME, "directDownloadEnabled": True}
URL = "https://www.nexusmods.com/skyrimspecialedition/mods/91"


def reply(data):
    response = MagicMock()
    response.__enter__.return_value = response
    response.status = 200
    response.getheader.side_effect = lambda name, default=None: {"Content-Type": "application/json"}.get(name, default)
    response.read.return_value = json.dumps({"data": data}).encode()
    return response


class CatalogShutdownTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = temp.name
        transport = patch.object(nexus_catalog.http.client, "HTTPSConnection")
        self.conn = transport.start().return_value
        self.addCleanup(transport.stop)
        self.entered, self.release = Event(), Event()
        self.woken = Event()
        self.addCleanup(self.release.set)
        self.addCleanup(self.woken.set)
        self.thread = None

        def wake(_):
            self.thread = get_ident()
            self.woken.set()

        self.conn.sock.shutdown.side_effect = wake
        game = SimpleNamespace(gameShortName=lambda: "SkyrimSE", gameNexusName=lambda: GAME["domainName"])
        self.engine = NexusDownloads(SimpleNamespace(managedGame=lambda: game), self.root)
        self.addCleanup(lambda: self.engine and self.engine.close())

    def start(self):
        self.assertEqual(self.engine.files({"url": URL})["status"], "pending")
        future = self.engine.lookups[(GAME["domainName"], 91, None)]["future"]
        self.assertTrue(self.entered.wait(5))
        return future

    def hold(self):
        self.entered.set()
        if not self.woken.wait(5):
            raise AssertionError("Catalog socket was not interrupted")

    def test_close_interrupts_response_off_gui_and_cannot_follow_up(self):
        def stalled():
            self.hold()
            raise OSError("fixture secret")

        self.conn.getresponse.side_effect = stalled
        future = self.start()
        self.engine.close()
        self.engine.close()
        self.assertTrue(self.woken.wait(5))
        self.assertNotEqual(get_ident(), self.thread)
        self.conn.sock.shutdown.assert_called_once_with(socket.SHUT_RDWR)
        with self.assertRaises(PublicCatalogError) as failure:
            future.result(5)
        self.assertNotIn("fixture secret", str(failure.exception))
        self.conn.request.assert_called_once()
        self.conn.close.assert_called_once()
        self.assertEqual(self.engine.lookups, {})

    def test_late_dns_or_tls_connection_never_posts_or_retains_organizer(self):
        def connecting():
            self.entered.set()
            if not self.release.wait(5):
                raise AssertionError("Close waited for the resolver")

        self.conn.connect.side_effect = connecting
        future = self.start()
        self.engine.close()
        self.assertFalse(future.done())
        self.assertFalse(self.woken.is_set())
        owner = ref(self.engine)
        self.engine = None
        gc.collect()
        self.assertIsNone(owner())
        self.release.set()
        with self.assertRaisesRegex(PublicCatalogError, "canceled"):
            future.result(5)
        self.conn.request.assert_not_called()
        self.conn.close.assert_called_once()

    def test_late_valid_body_discarded_and_new_generation_works(self):
        stale = reply({"game": GAME})
        valid = stale.read.return_value
        stale.read.side_effect = lambda _: self.hold() or valid
        self.conn.getresponse.side_effect = [stale, reply({"game": GAME}), reply({"mod": MOD, "modFiles": []})]
        future = self.start()
        self.engine.cancel_catalog_reads()
        with self.assertRaisesRegex(PublicCatalogError, "canceled"):
            future.result(5)
        self.assertEqual(self.engine.lookups, {})
        self.conn.request.assert_called_once()
        self.engine.files({"url": URL})
        item = self.engine.lookups[(GAME["domainName"], 91, None)]
        if "future" in item:
            item["future"].result(5)
        self.assertEqual(self.engine.files({"url": URL})["status"], "available")
        self.assertEqual(self.conn.request.call_count, 3)
        self.engine.close()
        self.conn.sock.shutdown.assert_called_once()

    def test_received_retry_after_survives_shutdown(self):
        def delayed_limit():
            self.hold()
            response = reply(None)
            response.status = 503
            response.getheaders.return_value = [("Retry-After", "90")]
            return response

        self.conn.getresponse.side_effect = delayed_limit
        future = self.start()
        self.engine.close()
        with self.assertRaises(PublicCatalogBackoff):
            future.result(5)
        self.assertGreater(PublicCatalogCooldown(self.root).remaining(), 0)
        self.conn.request.assert_called_once()

    def test_only_pending_catalog_cancelled_on_disable(self):
        queued = Future()
        with patch.object(self.engine.executor, "submit", return_value=queued) as submitted:
            self.assertEqual(self.engine.files({"url": URL})["status"], "pending")
            run, *args = submitted.call_args.args
        native = MagicMock()
        self.engine.lookups[("test", 91, 4)] = {"status": "pending", "cancel": native}
        self.engine.lookups[("test", 92, None)] = {"status": "available"}
        self.engine.cancel_catalog_reads()
        self.engine.cancel_catalog_reads()
        self.assertTrue(queued.cancelled())
        with self.assertRaisesRegex(PublicCatalogError, "canceled"):
            run(*args)
        self.conn.connect.assert_not_called()
        native.assert_not_called()
        self.assertEqual(len(self.engine.lookups), 2)
        self.engine.close()
        native.assert_called_once()

    def test_standalone_deadline_without_external_cancel(self):
        self.conn.getresponse.side_effect = lambda: self.hold() or reply({"game": GAME})
        with self.assertRaisesRegex(PublicCatalogError, "timed out"):
            nexus_catalog._graph("query Fixture{game}", {}, monotonic() + 0.3)
        self.assertTrue(self.woken.is_set())
        self.assertNotEqual(get_ident(), self.thread)
        self.conn.close.assert_called_once()

    def test_finished_socket_untouched_and_shutdown_error_harmless(self):
        guard = CatalogCancellation()
        first = MagicMock()
        done = guard.watch(first, monotonic() + 12)
        done()
        first.shutdown.assert_not_called()

        def interrupted(_):
            self.woken.set()
            raise OSError("already closed")

        self.conn.sock.shutdown.side_effect = interrupted
        finish = guard.watch(self.conn.sock, monotonic() + 12)
        guard.cancel()
        self.assertTrue(self.woken.wait(5))
        finish()
        first.shutdown.assert_not_called()


if __name__ == "__main__":
    unittest.main()
