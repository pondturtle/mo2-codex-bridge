"""Public catalog processing, pressure, and compact selection using only synthetic rows."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event, get_ident
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import test_nexus_downloads as fx
from mo2_codex_bridge import nexus_downloads as nd


class CatalogTests(TestCase):
    def setUp(self):
        self.f = fx.DownloadsFixture()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.bridge = self.f.bridge

    def test_completed_catalogs_normalized_once_on_workers_before_one_row_poll(self):
        owner = get_ident()
        normalized = []
        raw = nd.normalize_nexus_files
        calls = []

        def normalize(payload):
            normalized.append((get_ident(), len(payload["files"])))
            return raw(payload)

        def fetch(game, mod):
            calls.append(mod)
            return {"files": [{"file_id": i + 1} for i in range(5000 if mod == 91 else 2)]}

        keys = [{"url": fx.MOD_URL.rsplit("/", 1)[0] + "/" + str(i), "limit": 1}
                for i in range(91, 91 + nd._MAX_LOOKUPS)]
        self.bridge.catalog = fetch
        gate = Event()
        with patch.object(nd, "normalize_nexus_files", normalize), ThreadPoolExecutor(max_workers=2) as pool:
            self.bridge.executor = pool
            # Hold both workers until every request has been admitted.
            waiting = [pool.submit(gate.wait) for _ in range(2)]
            try:
                for query in keys:
                    self.assertEqual(self.bridge.files(query)["status"], "pending")
                pending = [state["future"] for state in self.bridge.lookups.values()]
                self.assertEqual(len(pending), len(keys))
            finally:
                gate.set()
            for future in waiting + pending:
                future.result(10)
            before = list(normalized)
            first = self.bridge.files(keys[0])
            self.assertEqual((first["total"], len(first["files"])), (5000, 1))
            self.assertEqual(first, self.bridge.files(keys[0]))
            self.assertEqual(normalized, before)
            self.assertCountEqual([n for _, n in normalized], [5000] + [2] * (len(keys) - 1))
            self.assertTrue(all(thread != owner for thread, _ in normalized))
            self.assertCountEqual(calls, range(91, 91 + len(keys)))
            self.assertEqual(self.f.native.requests + self.f.native.queued, [])

    def test_cancel_during_normalization_cannot_replace_newer_catalog(self):
        entered, release = Event(), Event()
        normalize = nd.normalize_nexus_files
        query = {"url": fx.MOD_URL, "compact": True}

        def delayed(payload):
            if payload["files"][0]["file_id"] == 41:
                entered.set()
                if not release.wait(5):
                    raise AssertionError("A canceled worker did not yield")
            return normalize(payload)

        with patch.object(nd, "normalize_nexus_files", delayed), ThreadPoolExecutor(max_workers=2) as pool:
            self.bridge.executor = pool
            try:
                self.assertEqual(self.bridge.files(query)["status"], "pending")
                stale = next(iter(self.bridge.lookups.values()))["future"]
                self.assertTrue(entered.wait(5))
                self.bridge.cancel_catalog_reads()
                self.assertFalse(self.bridge.lookups)
                self.bridge.catalog = lambda *_: {"files": [{"file_id": 42}]}
                self.bridge.files(query)
                fresh = next(iter(self.bridge.lookups.values())).get("future")
                if fresh is not None:
                    fresh.result(5)
                self.assertEqual(self.bridge.files(query)["files"], [{"file_id": 42}])
            finally:
                release.set()
            stale.result(5)
            self.assertEqual(self.bridge.files(query)["files"], [{"file_id": 42}])
            self.assertEqual(self.f.native.requests + self.f.native.queued, [])

    def test_invalid_off_page_metadata_never_reaches_a_caller_or_reservation(self):
        for invalid in ({"file_id": 42}, {"file_id": 44, "file_name": "../fixture.zip"},
                        {"file_id": 44, "is_primary": "false"}):
            with self.subTest(invalid=invalid):
                engine = self.f.open_bridge(catalog=lambda *_: {"files": [fx.CATALOG["files"][1], invalid]})
                query = {"url": fx.MOD_URL, "limit": 1}
                result = engine.files(dict(query, compact=True))
                self.assertEqual(result["status"], "unavailable")
                self.assertEqual(result, engine.files(query))
                self.assertNotIn("files", result)
                self.assertNotIn("fixture.zip", repr(result))
                with self.assertRaisesRegex(ValueError, "catalog"):
                    self.f.start(bridge=engine, mode="premium")
                self.assertFalse(engine.store.exists())
        self.assertEqual(self.f.native.requests + self.f.native.queued, [])

    def test_compact_pages_round_trip_without_url_per_row_or_cached_row_mutation(self):
        rows = [dict(row) for row in fx.CATALOG["files"]]
        rows[0].update(category_name="OLD_VERSION", is_primary=False, uploaded_timestamp=0)
        rows[1].update(category_name="MAIN", file_name="Archive.7z", is_primary=True, size_in_bytes=7)
        rows[2].update(category_name="OPTIONAL", size_in_bytes=0, description="private fixture")
        self.bridge.catalog = lambda *_: {"files": rows}
        query = {"url": fx.MOD_URL, "limit": 2}
        all_ids = []
        for offset in (0, 2, 3):
            params = dict(query, offset=offset)
            small = self.bridge.files(dict(params, compact=True))
            self.assertIs(small.pop("compact"), True)
            full = self.bridge.files(params)
            self.assertEqual(full, self.bridge.files(dict(params, compact=False)))
            if offset == 0:
                query["catalog_id"] = full["catalog_id"]
            compact_rows = small.pop("files")
            full_rows = full.pop("files")
            self.assertEqual(full, small)
            self.assertEqual(full["total"], 3)
            self.assertEqual(full["next_offset"], 2 if offset == 0 else None)
            for compact, complete in zip(compact_rows, full_rows, strict=True):
                all_ids.append(compact["file_id"])
                self.assertNotIn("description", compact)
                self.assertEqual(complete.pop("url"), full["files_url"] + "&file_id=" + str(compact["file_id"]))
                self.assertEqual(compact, {k: v for k, v in complete.items() if v is not None})
                compact.clear()
        self.assertEqual(all_ids, [41, 42, 43])
        self.assertFalse(self.f.native.requests)
        exact = self.bridge.files({"url": small["files_url"], "file_id": 42, "compact": True})
        self.assertEqual(exact, self.bridge.files({"url": fx.FILE_URL}))
        self.assertEqual(exact["file"]["url"], fx.FILE_URL)
        self.assertEqual(len(self.f.native.requests), 1)
        self.assertEqual(self.f.start(mode="premium")["status"], "tracking_native_request")
        self.assertEqual(self.f.native.queued, [("skyrimspecialedition", 91, 42)])

    def test_compact_selection_still_requires_agreement_with_exact_size(self):
        self.bridge.catalog = lambda *_: {"files": [dict(fx.CATALOG["files"][1], size_in_bytes=31)]}
        page = self.bridge.files({"url": fx.MOD_URL, "compact": True})
        with self.assertRaisesRegex(ValueError, "exact file size"):
            self.f.start(url=page["files_url"], file_id=page["files"][0]["file_id"], mode="premium")
        self.assertFalse(self.f.native.queued)
        self.assertFalse(self.bridge.store.exists())

    def test_mcp_compact_catalogue_keeps_paging_and_preserves_full_reply(self):
        ops = fx.Operations(self.f.organizer, SimpleNamespace(ModState=fx.ModState, PluginState=fx.PluginState),
                            self.f.data, lambda: None)
        ops.nexus = self.bridge
        client = SimpleNamespace(call=lambda action, params, timeout: ops.dispatch(action, params))

        def call(**params):
            reply = fx.mcp_dispatch({"method": "tools/call", "params": {
                "name": "mo2_inspect", "arguments": {"action": "nexus_files", "params": params}
            }}, client)
            self.assertFalse(reply["isError"], reply)
            return reply["content"][0]["text"]

        standard = call(url=fx.MOD_URL)
        compact = call(url=fx.MOD_URL, compact=True)
        self.assertLess(len(compact.encode()), len(standard.encode()))
        self.assertEqual(standard, call(url=fx.MOD_URL))
        self.assertNotIn("compact", json.loads(standard))
        page = json.loads(compact)
        self.assertIs(page["compact"], True)
        self.assertEqual(page["files_url"], fx.MOD_URL + "?tab=files")
        self.assertEqual([row["file_id"] for row in page["files"]], [41, 42, 43])
        self.assertEqual(self.f.native.requests + self.f.native.queued, [])

    def test_compact_never_weakens_validation_or_changes_timeout_and_backoff(self):
        for invalid in (0, 1, None, "true", {}, []):
            with self.assertRaisesRegex(ValueError, "boolean"):
                self.bridge.files({"url": fx.MOD_URL, "compact": invalid})
        with self.assertRaises(ValueError):
            self.bridge.files({"url": fx.FILE_URL, "offset": 1, "compact": True})
        self.assertFalse(self.bridge.lookups)
        self.f.native.delayed = []
        self.assertEqual(self.bridge.files({"url": fx.FILE_URL, "compact": True})["status"], "pending")
        self.f.now += nd._LOOKUP_TIMEOUT
        expired = self.bridge.files({"url": fx.FILE_URL, "compact": True})
        self.assertTrue(expired["lookup_timed_out"])
        self.assertEqual(expired, self.bridge.files({"url": fx.FILE_URL}))

        def pause(*_):
            raise nd.PublicCatalogBackoff(90)

        self.bridge.catalog = pause
        limited = self.bridge.files({"url": fx.MOD_URL, "compact": True})
        self.assertEqual((limited["status"], limited["retry_after_seconds"]), ("rate_limited", 90))
        self.assertEqual(limited, self.bridge.files({"url": fx.MOD_URL}))
        self.assertFalse(self.f.native.queued)
