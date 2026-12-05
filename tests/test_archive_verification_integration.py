"""Exercise exact archive verification across a tracked launch through MCP dispatch."""
from hashlib import sha256
import json
import os
from time import sleep
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from mcp_server import dispatch
from mo2_codex_bridge import nexus_archive
from mo2_codex_bridge.operations import Operations
import test_nexus_downloads as fixtures


class ArchiveVerificationIntegrationTests(TestCase):
    def test_deferred_receipt_rechecks_changed_archive_after_game_exit(self):
        fixture = fixtures.DownloadsFixture()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        ops = Operations(fixture.organizer,
                         SimpleNamespace(ModState=fixtures.ModState, PluginState=fixtures.PluginState),
                         fixture.data, lambda: None)
        engine = fixture.open_bridge(read_blocked=lambda: bool(ops.running))
        ops.nexus = engine
        client = SimpleNamespace(call=lambda action, params, timeout: ops.dispatch(action, params))

        def inspect(action, params):
            reply = dispatch({"method": "tools/call", "params": {"name": "mo2_inspect", "arguments": {
                "action": action, "params": params,
            }}}, client)
            self.assertFalse(reply["isError"], reply)
            return json.loads(reply["content"][0]["text"])

        receipt = fixture.start(bridge=engine)
        key = {"download_id": receipt["download_id"]}
        archive_path = fixture.make_download("Fixture.7z")
        revision = inspect("snapshot", {})["revision"]
        before_files = {file: file.read_bytes() for file in engine.store.rglob("*.json")}
        exact = {"url": fixtures.FILE_URL}

        with patch.object(nexus_archive, "_hash_payload", wraps=nexus_archive._hash_payload) as digest:
            self.assertEqual(inspect("nexus_find_archive", exact)["status"], "checking_archive")
            initial = inspect("nexus_find_archive", exact)
            self.assertEqual((initial["status"], initial["archive"]["sha256"]),
                             ("verified", sha256(b"archive").hexdigest()))
            self.assertEqual(inspect("nexus_download_status", key)["status"], "checking_archive")
            self.assertEqual(digest.call_count, 1)

            engine.cancel_archive_reads()
            ops.running.add("FixtureGame.exe")
            deferred = inspect("nexus_download_status", key)
            self.assertEqual((deferred["status"], deferred["reason"]), ("deferred", "game_or_tool_running"))
            self.assertEqual(deferred["next_read_only_check"], {"action": "nexus_download_status", "params": key})
            self.assertNotIn("archive", deferred)
            self.assertEqual(inspect("status", {})["running_applications"], ["FixtureGame.exe"])
            self.assertEqual(digest.call_count, 1)

            # Preserve the ordinary file stat values a weak cache might mistake for identity.
            previous = archive_path.stat()
            sleep(0.025)
            archive_path.write_bytes(b"changed")
            os.utime(archive_path, ns=(previous.st_atime_ns, previous.st_mtime_ns))
            current = archive_path.stat()
            self.assertEqual((current.st_size, current.st_mtime_ns), (previous.st_size, previous.st_mtime_ns))

            ops.running.clear()
            self.assertEqual(inspect("nexus_download_status", key)["status"], "checking_archive")
            current = inspect("nexus_download_status", key)
            self.assertEqual((current["status"], current["download_id"]), ("verified", key["download_id"]))
            self.assertEqual(current["archive"]["sha256"], sha256(b"changed").hexdigest())
            self.assertEqual(digest.call_count, 2)

        self.assertEqual(inspect("snapshot", {})["revision"], revision)
        self.assertTrue(before_files)
        self.assertEqual({file: file.read_bytes() for file in engine.store.rglob("*.json")}, before_files)
        self.assertEqual(fixture.native.requests + fixture.native.queued, [])
        self.assertFalse((fixture.data / "backups").exists())
