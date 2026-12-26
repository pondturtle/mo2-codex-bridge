"""List filters do not alter catalog validation, transfer identity or approval."""
import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import test_nexus_downloads as fx
from mo2_codex_bridge import nexus_downloads as nd


class VariantTests(TestCase):
    def setUp(self):
        self.f = fx.DownloadsFixture()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.bridge = self.f.bridge
        self.catalog = self.bridge.catalog = Mock(return_value=fx.CATALOG)

    def page(self, search, **params):
        return self.bridge.files(dict(params, url=fx.MOD_URL, search=search))

    def test_rare_variant_replaces_five_pages_without_second_catalog(self):
        rows = [dict(fx.CATALOG["files"][1], file_id=i+1, name=f"Main file {i}") for i in range(150)]
        rows[-1]["name"] = "Śnieg zimą – Farbvariante Straße"
        self.catalog.return_value = {"files": rows}
        search = "ZIMĄ – FARBVARIANTE STRASSE"
        ops = fx.Operations(self.f.organizer, SimpleNamespace(ModState=fx.ModState, PluginState=fx.PluginState),
                            self.f.data, lambda: None)
        ops.nexus = self.bridge
        client = SimpleNamespace(call=lambda action, params, timeout: ops.dispatch(action, params))
        def execute(**p):
            request = {"method": "tools/call", "params": {"name": "mo2_inspect", "arguments": {
                "action": "nexus_files", "params": dict(p, url=fx.MOD_URL, compact=True)}}}
            reply = fx.mcp_dispatch(request, client)
            self.assertFalse(reply["isError"], reply)
            return reply["content"][0]["text"]
        before = [execute(offset=0)]
        for offset in range(30, 150, 30):
            before.append(execute(offset=offset, catalog_id=json.loads(before[-1])["catalog_id"]))
        after = execute(search=search)
        self.assertLess(len(after.encode()), sum(len(item.encode()) for item in before) // 10)
        filtered = json.loads(after)
        self.assertEqual(filtered["files"], [json.loads(before[-1])["files"][-1]])
        self.assertEqual((filtered["total"], filtered["matched"], filtered["unnamed"]), (1, 1, 0))
        self.assertEqual(filtered["catalog_total"], 150)
        self.assertIsNone(filtered["next_offset"])
        self.assertNotIn("catalog_id", filtered)
        self.assertEqual(self.catalog.call_count, 1)
        self.assertFalse(self.f.native.requests + self.f.native.queued)
        self.assertFalse(self.bridge.store.exists())

    def test_no_match_and_unknown_names_remain_distinguishable(self):
        self.catalog.return_value = {"files": [{"file_id": 88}, {"file_id": 87, "name": " "},
                                               {"file_id": 85, "name": "ABC"}]}
        result = self.page("zzz", compact=True)
        self.assertEqual((result["matched"], result["unnamed"], result["total"]), (0, 2, 2))
        self.assertEqual([r["file_id"] for r in result["files"]], [88, 87])
        self.assertNotIn("name", result["files"][0])
        self.assertEqual(result["catalog_total"], 3)
        self.assertEqual(self.page("abc")["matched"], 1)

    def test_no_match_no_unnamed(self):
        result = self.page("missing")
        self.assertEqual((result["matched"], result["unnamed"], result["files"]), (0, 0, []))

    def test_ambiguous_names_retain_exact_ids_paging_and_freshness(self):
        a = self.page("same", limit=1)
        self.assertEqual((a["matched"], a["total"], a["next_offset"], a["age_seconds"]), (2, 2, 1, 0))
        self.f.now += 11
        self.page("other")
        b = self.page("SAME", limit=1, offset=a["next_offset"], catalog_id=a["catalog_id"], compact=True)
        self.assertEqual((a["files"][0]["file_id"], b["files"][0]["file_id"]), (41, 42))
        self.assertEqual(b["age_seconds"], 11)
        self.assertIsNone(b["next_offset"])
        self.assertEqual(self.catalog.call_count, 1)
        self.assertEqual(self.bridge.files({"url": fx.MOD_URL})["total"], 3)
        self.assertEqual(self.f.start(mode="premium")["status"], "tracking_native_request")
        self.assertEqual(self.f.native.queued, [("skyrimspecialedition", 91, 42)])
        self.assertEqual(self.catalog.call_count, 1)

    def test_unrelated_search_never_filters_exact_premium_selection(self):
        self.assertEqual(self.page("optional")["total"], 1)
        self.assertEqual(self.f.start(mode="premium")["status"], "tracking_native_request")

    def test_expired_replaced_or_changed_search_cannot_continue(self):
        page = self.page("same", limit=1)
        cursor = dict(offset=1, catalog_id=page["catalog_id"])
        with self.assertRaises(ValueError):
            self.page("optional", **cursor)
        self.f.now += nd._LOOKUP_TTL
        with self.assertRaises(ValueError):
            self.page("same", **cursor)
        self.assertEqual(self.catalog.call_count, 1)
        self.catalog.return_value = {"files": list(reversed(fx.CATALOG["files"]))}
        refreshed = self.page("same", limit=1)
        self.assertNotEqual(refreshed["catalog_id"], cursor["catalog_id"])
        self.assertEqual(refreshed["files"][0]["file_id"], 42)
        with self.assertRaises(ValueError):
            self.page("same", **cursor)
        self.assertEqual(self.catalog.call_count, 2)

    def test_reject_invalid_or_exact_search_before_any_request(self):
        for bad in (None, 0, {}, "", " ", "x" * 257, "x\r", "\udfff"):
            with self.assertRaises(ValueError):
                self.page(bad)
        for kwargs in ({"offset": 1}, {"catalog_id": "x"}, {"file_id": 42}, {"retry_lookup": True}):
            with self.assertRaises(ValueError):
                self.page("x", **kwargs)
        with self.assertRaises(ValueError):
            self.bridge.files({"url": fx.FILE_URL, "search": "x"})
        with self.assertRaises(ValueError):
            self.bridge.files({"url": fx.MOD_URL, "catalog_id": "x"})
        with self.assertRaises(ValueError):
            self.bridge.start({"url": fx.FILE_URL, "mode": "premium", "search": "x"}, revalidate=lambda:None)
        self.assertFalse(self.f.native.requests + self.f.native.queued)
        self.catalog.assert_not_called()

    def test_invalid_nonmatch_or_duplicate_hidden_off_page_still_invalidates_catalog(self):
        for bad in ({"file_id": 41, "name": "different"}, {"file_id": 70, "name": "bad\nname"}):
            self.catalog.return_value = {"files": fx.CATALOG["files"] + [bad]}
            result = self.f.open_bridge(catalog=self.catalog).files(
                {"url": fx.MOD_URL, "search": "optional", "limit": 1})
            self.assertEqual(result["status"], "unavailable")
            self.assertNotIn("files", result)
            self.assertNotIn("matched", result)

    def test_restricted_results_cannot_be_searched(self):
        self.catalog.side_effect = ValueError('restricted catalog and private metadata')
        result = self.page("same")
        self.assertEqual(result["status"], "unavailable")
        self.assertNotIn("private metadata", str(result))
        self.assertNotIn("files", result)

    def test_all_matches_limit_and_stable_pages(self):
        self.catalog.return_value = {"files": [{"file_id": i + 1, "name": "x"} for i in range(5000)]}
        with patch.object(nd, "normalize_nexus_files", wraps=nd.normalize_nexus_files) as normalized:
            first = self.page("x", limit=50)
            self.assertEqual((first["matched"], first["catalog_total"], len(first["files"])), (5000, 5000, 50))
            last = self.page("x", offset=4999, catalog_id=first["catalog_id"])
            self.assertEqual(last["files"][0]["file_id"], 5000)
            self.assertEqual(normalized.call_count, 1)
        self.assertEqual(self.catalog.call_count, 1)
