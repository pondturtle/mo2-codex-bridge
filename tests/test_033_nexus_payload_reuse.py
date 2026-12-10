"""Use the same realistic workload to measure archive payload reads on Windows."""

import hashlib
import os
from time import sleep
from unittest import TestCase
from unittest.mock import patch

from mo2_codex_bridge import nexus_archive
import test_nexus_downloads as fixtures


class NexusPayloadReadBudgetTests(TestCase):
    def test_note_edit_in_large_downloads_folder_preserves_payload_digest_only(self):
        fixture = fixtures.DownloadsFixture()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        path = fixture.make_download("Target.zip")
        original = b"disposable".ljust(8 * 1024**2, b"x")
        path.write_bytes(original)
        for index in range(499):
            fixture.make_download(f"Other {index}.zip", file_id=index + 100)
        meta = path.with_name(path.name + ".meta")
        original_stamp = path.stat()
        bytes_read = []
        original_hash = nexus_archive._hash_payload

        def count_payload(stream, size, cancelled):
            class CountingStream:
                def read(self, length):
                    raw = stream.read(length)
                    bytes_read.append(len(raw))
                    return raw

            return original_hash(CountingStream(), size, cancelled)

        def lookup():
            params = {"url": fixtures.FILE_URL}
            self.assertEqual(fixture.bridge.find_archive(params)["status"], "checking_archive")
            return fixture.bridge.find_archive(params)

        with patch.object(nexus_archive, "_hash_payload", side_effect=count_payload):
            cold = lookup()
            self.assertEqual(cold["status"], "verified")
            self.assertEqual(sum(bytes_read), len(original))
            bytes_read.clear()
            meta.write_bytes(meta.read_bytes() + b"notes=Edited locally\n")
            warm = lookup()
            self.assertEqual(warm["status"], "verified")
            self.assertEqual(warm["archive"], cold["archive"])
            with self.subTest("metadata-only payload cost"):
                self.assertEqual(sum(bytes_read), 0)
            bytes_read.clear()

            # Keep the byte count and last-write time to exercise change evidence.
            sleep(0.03)
            changed = b"modified!!" + original[10:]
            path.write_bytes(changed)
            os.utime(path, ns=(original_stamp.st_atime_ns, original_stamp.st_mtime_ns))
            self.assertEqual(path.stat().st_mtime_ns, original_stamp.st_mtime_ns)
            replaced = lookup()
            self.assertEqual(replaced["status"], "verified")
            self.assertEqual(replaced["archive"]["sha256"], hashlib.sha256(changed).hexdigest())
            self.assertNotEqual(replaced["archive"]["sha256"], cold["archive"]["sha256"])
            self.assertEqual(sum(bytes_read), len(changed))

            # Another matching sidecar still makes this lookup ambiguous.
            fixture.make_download("Competitor.zip")
            ambiguous = lookup()
            self.assertEqual(ambiguous["status"], "ambiguous")
            self.assertNotIn("archive", ambiguous)
