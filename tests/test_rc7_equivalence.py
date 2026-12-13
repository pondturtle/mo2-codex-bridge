"""State equivalence and exact-file correlation over deterministic mixed batches."""
from copy import deepcopy
import hashlib
import json
import random
import unittest
from unittest.mock import patch

from mo2_codex_bridge import common
import test_nexus_downloads as fx
from test_04rc6_nexus import batch


class Rc7Equivalence(unittest.TestCase):
    def test_revision_and_inputs_match_original_algorithm_with_and_without_notices(self):
        for size in (0, 1, 50):
            for notice in ("none", "first", "last", "all"):
                rows = [{"name": "Mod " + str(i), "priority": i, "enabled": i % 2 == 0}
                        for i in range(size)]
                snap = {"profile": "Fixture", "mods": rows, "revision": "old", "plugins": []}
                expected = deepcopy(snap)
                del expected["revision"]
                for i, row in enumerate(rows):
                    if (notice == "first" and i == 0 or notice == "last" and i == size - 1
                            or notice == "all"):
                        row["latest_known_version"] = "9.2"
                before = deepcopy(snap)
                encoded = json.dumps(["profile-revision-v2", expected], sort_keys=True).encode()
                with patch.object(common, "mod_rows_without_version_notices",
                                  wraps=common.mod_rows_without_version_notices) as clean:
                    self.assertEqual(common.snapshot_revision(snap), hashlib.sha256(encoded).hexdigest())
                    self.assertEqual(clean.call_count, int(size > 0 and notice != "none"))
                self.assertEqual(snap, before)
                self.assertIs(snap["mods"], rows)
                if rows:
                    rows[-1]["priority"] += 1
                    self.assertNotEqual(common.snapshot_revision(snap), hashlib.sha256(encoded).hexdigest())

    def test_permutations_preserve_order_identity_and_negative_results(self):
        f = fx.DownloadsFixture()
        f.setUp()
        self.addCleanup(f.doCleanups)
        randomizer = random.Random(407)
        expected = {}
        payloads = {}
        for file_id in range(41, 51):
            name = "Fixture-" + str(file_id) + ".zip"
            state = ("verified", "incomplete", "metadata_only", "not_found", "ambiguous")[file_id % 5]
            expected[file_id] = state
            if state == "not_found":
                continue
            path = f.make_download(name, file_id=file_id, incomplete=state == "incomplete")
            if state == "metadata_only":
                path.unlink()
            if state == "ambiguous":
                f.make_download("Copy-" + name, file_id=file_id)
            if state == "verified":
                payloads[file_id] = (path, name.encode())
                path.write_bytes(name.encode())
        for size in range(1, 9):
            numbers = randomizer.sample(list(expected), size)
            for ids in (numbers, numbers[::-1]):
                with self.subTest(ids=ids):
                    response = f.bridge.find_archive(batch(*ids))
                    self.assertEqual(response["status"], "checking_archive")
                    result = f.bridge.find_archive(response["next_read_only_check"]["params"])
                    self.assertEqual(result["status"], "complete")
                    rows = result["items"]
                    self.assertEqual([r["file_id"] for r in rows], ids)
                    for row in rows:
                        number = row["file_id"]
                        self.assertEqual(row["mod_id"], 91)
                        self.assertEqual(row["status"], expected[number])
                        if number in payloads:
                            path, body = payloads[number]
                            self.assertEqual(row["archive"]["sha256"], hashlib.sha256(body).hexdigest())
                            self.assertEqual(row["archive"]["path"], str(path))
                        else:
                            self.assertNotIn("archive", row)
        self.assertFalse(f.native.queued)
        self.assertFalse(f.native.requests)
        self.assertFalse(f.bridge.store.exists())
