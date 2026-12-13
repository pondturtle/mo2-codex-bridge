"""Exact local identity, bounded Premium progress and no real downloads."""
from concurrent.futures import Future
from contextlib import contextmanager
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from mo2_codex_bridge import nexus_archive as archive, nexus_downloads as downloads
import test_nexus_downloads as fixtures


@contextmanager
def fixture():
    f = fixtures.DownloadsFixture()
    f.setUp()
    try:
        yield f
    finally:
        f.doCleanups()


def sidecar(payload):
    return payload.with_name(payload.name + ".meta")


def pad(path, size):
    with path.open("ab") as stream:
        stream.write(b"#" + b"x" * (size - stream.tell() - 1))
    assert path.stat().st_size == size


def local(f, batch=False):
    params = ({"items": [{"url": fixtures.MOD_URL, "file_id": n} for n in (43, 42)]} if batch
              else {"url": fixtures.FILE_URL, "compact": True})
    first = f.bridge.find_archive(params)
    assert first["status"] == "checking_archive"
    return f.bridge.find_archive(first["next_read_only_check"]["params"])


class IdentityTests(TestCase):
    def blocked(self, row):
        self.assertEqual((row["status"], row.get("reason"), row.get("coverage")),
                         ("unverified", "download_identity_unverified", "incomplete"))
        self.assertTrue(row["blockers"])
        self.assertIn("Downloads", row["message"])
        self.assertNotIn("private-url", json.dumps(row))
        for key in ("archive", "items", "url", "_proof", "_absence", "queue_idle"):
            self.assertNotIn(key, row)

    def test_warm_collision_boundary_order_and_routes(self):
        for size in (1048575, 1048576, 1048577, None):
            for reverse in (False, True):
                with self.subTest(size=size, reverse=reverse), fixture() as f:
                    ticket = f.start()["download_id"]
                    f.make_download("Other.zip", file_id=43)
                    first = f.make_download("Main.zip")
                    self.assertEqual(local(f)["status"], "verified")
                    rival = f.make_download(" Rival.zip" if size is None else "Rival.zip")
                    rival.write_bytes(b"unequal")
                    if size:
                        pad(sidecar(rival), size)
                    opened = archive._read_handle

                    def limited(path, **kwargs):
                        if size is None or size > 1048576:
                            self.assertNotEqual(path, sidecar(rival))
                        return opened(path, **kwargs)

                    inventory = archive._download_files

                    def ordered(*args):
                        return dict(sorted(inventory(*args).items(), reverse=reverse))

                    with (patch.object(archive, "_read_handle", side_effect=limited),
                          patch.object(archive, "_download_files", side_effect=ordered)):
                        one, many, tracked = local(f), local(f, True), f.status(ticket)
                    self.assertEqual(tracked["download_id"], ticket)
                    if size and size <= 1048576:
                        self.assertEqual([row["status"] for row in many["items"]], ["verified", "ambiguous"])
                        self.assertEqual([one["status"], tracked["status"]], ["ambiguous"] * 2)
                    else:
                        for row in (one, many, tracked):
                            self.blocked(row)
                            self.assertNotIn(str(first), json.dumps(row))
                            if size is None:
                                self.assertEqual(row["blockers"], [{"reason": "unsafe_filename"}])
                    self.assertEqual(f.native.queued, [])

    def test_excluded_lone_rival_prevents_both_handoffs_and_does_not_consume_id(self):
        for name, file_id, unfinished in ((" Large.zip", 42, False), ("Oversize.7z", 42, True),
                                          ("Foreign.rar", 41, False), ("Single.001", 42, False)):
            with self.subTest(name=name), fixture() as f:
                hidden = f.make_download(name, file_id=file_id, incomplete=unfinished)
                if name == name.strip():
                    pad(sidecar(hidden), 1048577)
                self.blocked(local(f))
                self.blocked(local(f, True))
                for mode in ("manual", "premium"):
                    with patch.object(f.native, "prepare_queue", side_effect=AssertionError):
                        row = f.start(mode=mode)
                    self.blocked(row)
                    self.assertFalse(row["new_download_submitted"])
                    self.assertNotIn("download_id", row)
                    self.assertIsNone(f.bridge._read(row["provisional_download_id"]))
                self.assertEqual(f.native.queued, [])
                hidden.rename(f.root / hidden.name)
                sidecar(hidden).rename(f.root / sidecar(hidden).name)
                self.assertEqual(local(f)["status"], "not_found")
                recovered = f.start(mode="premium")
                self.assertEqual(recovered["download_id"], row["provisional_download_id"])
                self.assertEqual(recovered["status"], "tracking_native_request")
                self.assertEqual(len(f.native.queued), 1)

    def test_incomplete_coverage_bounds_blockers_and_refuses_retry(self):
        with fixture() as f:
            ticket = f.start(mode="premium")["download_id"]
            for n in range(10):
                rival = f.make_download(f"mod{n}.zip")
                sidecar(rival).unlink()
                sidecar(rival).mkdir()
            for row in (local(f), f.status(ticket), f.retry(ticket)):
                self.blocked(row)
                self.assertTrue(row["blockers_truncated"])
                self.assertEqual(len(row["blockers"]), 8)
            self.assertEqual(row["previous_download_id"], ticket)
            self.assertFalse(row["new_download_submitted"])
            self.assertEqual(len(f.native.queued), 1)

    def test_orphan_or_empty_cannot_gain_competing_payload_during_admission(self):
        for empty in (False, True):
            with self.subTest(empty=empty), fixture() as f:
                target = {"game": "skyrimspecialedition", "game_short": "SkyrimSE", "mod_id": 91, "file_id": 42}
                hidden = f.make_download("Foreign.zip", file_id=41)
                if empty:
                    sidecar(hidden).write_bytes(b"")
                else:
                    pad(sidecar(hidden), 1048577)
                    hidden.unlink()
                with patch.object(archive, "_directory_signature", return_value=["constant"]):
                    baseline, evidence = archive.inspect_nexus_submission(f.downloads, target)
                    self.assertTrue(archive.revalidate_nexus_start_baseline(f.downloads, target, baseline, evidence))
                    if empty:
                        pad(sidecar(hidden), 1048577)
                    else:
                        hidden.write_bytes(b"archive")
                    self.assertFalse(archive.revalidate_nexus_start_baseline(f.downloads, target, baseline, evidence))
                    self.blocked(local(f))

    def test_unrelated_orphan_and_ordinary_classified_nonmatch_do_not_hide_valid_target(self):
        with fixture() as f:
            selected = f.make_download("Exact.7z")
            rival = f.make_download("Ordinary.7z", file_id=41)
            pad(sidecar(rival), 1048576)
            orphan = f.make_download("Orphan.zip", file_id=43)
            pad(sidecar(orphan), 1048577)
            orphan.unlink()
            self.assertEqual(local(f)["archive"]["path"], str(selected))
            self.assertEqual(f.start(mode="premium")["status"], "preexisting")
            self.assertFalse(f.native.queued)


class DelayedCatalog(fixtures.InlineExecutor):
    def __init__(self):
        self.pending = []

    def submit(self, op, *args, **kwargs):
        if op != downloads.NexusDownloads._fetch_catalog:
            return super().submit(op, *args, **kwargs)
        work = Future()
        self.pending.append(lambda: work.set_result(op(*args, **kwargs)) if not work.cancelled() else None)
        return work


class ProgressTests(TestCase):
    def setup_batch(self, f, count, shared=False):
        self.f = f
        self.ids = [(300 if shared else 300+i, 600+i) for i in range(count)]
        self.engine = f.bridge
        self.engine.executor = DelayedCatalog()
        self.engine.catalog = self.catalog
        self.catalogs = []
        f.native.delayed = []

    def catalog(self, game, mod):
        self.catalogs.append(mod)
        return {"files": [{"file_id": fid, "name": "Same", "version": "1", "category_id": 1}
                          for mid, fid in self.ids if mod == mid]}

    def start(self, pair):
        mod, file = pair
        row = self.f.start(mode="premium", url=fixtures.MOD_URL.rsplit("/", 1)[0] + "/" + str(mod), file_id=file)
        self.assertLessEqual(len(self.engine.lookups), 16)
        self.assertLessEqual(len(self.engine._pending_selections), 15)
        if row["status"] == "busy":
            self.assertEqual((row["reason"], row["lookup_limit"]), ("lookup_capacity", 16))
            self.assertIn("pending", row["message"])
            self.assertNotIn("download_id", row)
            self.assertFalse(row["new_download_submitted"])
            self.assertIsNone(self.engine._read(row["provisional_download_id"]))
        return row

    def flush(self):
        for queue in (self.engine.executor.pending, self.f.native.delayed):
            while queue:
                queue.pop()()  # Replies are deliberately in reverse order.

    def resolve(self, pairs, count):
        rows = [self.start(p) for p in pairs]
        self.assertEqual([r["status"] for r in rows], ["file_lookup_pending"] * count + ["busy"] * (len(rows)-count))
        self.flush()
        for (mid, fid), row in zip(pairs[:count], rows):
            info = self.engine.files(row["next_read_only_check"]["params"])
            self.assertEqual(info["status"], "available")
            self.assertEqual((info["mod_id"], info["file_id"]), (mid, fid if self.f.native.requests else None))
        self.assertFalse(self.f.native.queued)
        self.f.now += 1

    def test_fixed_order_delayed_replies_start_on_third_round_and_keep_pacing(self):
        for count, shared in ((8, False), (9, False), (12, False), (12, True), (17, True)):
            with self.subTest(count=count, shared=shared), fixture() as f:
                self.setup_batch(f, count, shared)
                admitted = min(count, 15 if shared else 8)
                for _ in range(2):
                    self.resolve(self.ids, admitted)
                self.assertEqual(len(self.catalogs), 1 if shared else admitted)
                self.assertEqual([r[1:] for r in f.native.requests], self.ids[:admitted])
                first = self.start(self.ids[0])
                self.assertEqual(first["status"], "tracking_native_request")
                self.assertEqual(self.start(self.ids[0])["download_id"], first["download_id"])
                f.make_download("Finished.zip", mod_id=self.ids[0][0], file_id=self.ids[0][1])
                self.assertEqual(f.status(first["download_id"])["status"], "verified")
                self.assertEqual(self.start(self.ids[1])["status"], "download_paced")
                self.assertEqual([r[1:] for r in f.native.queued], self.ids[:1])
                f.now += 5
                self.assertEqual(self.start(self.ids[1])["status"], "tracking_native_request")
                self.assertEqual([r[1:] for r in f.native.queued], self.ids[:2])

    def test_ordinary_lookup_pressure_cannot_displace_pending_pairs_or_renew_them_forever(self):
        with fixture() as f:
            self.setup_batch(f, 9)
            self.resolve(self.ids, 8)
            for params in ({"url": fixtures.MOD_URL}, {"url": fixtures.FILE_URL}):
                busy = self.engine.files(params)
                self.assertEqual((busy["status"], busy["reason"]), ("busy", "lookup_capacity"))
            self.assertEqual(len(self.catalogs), 8)
            self.assertFalse(f.native.requests)
            f.now += 41
            self.assertEqual(self.start(self.ids[8])["status"], "file_lookup_pending")
            self.flush()
            self.assertEqual(self.start(self.ids[8])["status"], "file_lookup_pending")
            self.flush()
            self.assertEqual(self.start(self.ids[8])["status"], "tracking_native_request")
            self.assertEqual([r[1:] for r in f.native.queued], self.ids[8:])

    def test_twelve_distinct_fixed_order_selections_drain_once_each(self):
        with fixture() as f:
            self.setup_batch(f, 12)
            remaining = list(self.ids)
            starts = []
            for _ in range(24):
                for pair in remaining.copy():
                    row = self.start(pair)
                    if row["status"] != "tracking_native_request":
                        self.assertIn(row["status"], ("busy", "file_lookup_pending", "download_paced"))
                        self.assertFalse(row["new_download_submitted"])
                        continue
                    remaining.remove(pair)
                    starts.append(f.now)
                    self.assertEqual(f.native.queued[-1][1:], pair)
                    f.make_download(f"Done-{pair[1]}.7z", mod_id=pair[0], file_id=pair[1])
                    self.assertEqual(f.status(row["download_id"])["status"], "verified")
                if not remaining:
                    break
                self.flush()
                f.now += 5
            self.assertFalse(remaining)
            self.assertCountEqual([r[1:] for r in f.native.queued], self.ids)
            self.assertTrue(all(b - a >= 5 for a, b in zip(starts, starts[1:])))

    def test_cancellation_releases_catalog_reservations_without_starting_anything(self):
        with fixture() as f:
            self.setup_batch(f, 9)
            for pair in self.ids[:8]:
                self.assertEqual(self.start(pair)["status"], "file_lookup_pending")
            self.assertEqual(self.start(self.ids[-1])["status"], "busy")
            self.engine.cancel_catalog_reads()
            self.flush()
            self.assertFalse(self.engine.lookups)
            self.assertFalse(self.engine._pending_selections)
            self.assertEqual(self.start(self.ids[-1])["status"], "file_lookup_pending")
            self.assertFalse(f.native.requests + f.native.queued)
