"""Download identity must survive metadata limits and changes during admission."""
from unittest import TestCase
from unittest.mock import patch

from mo2_codex_bridge import nexus_archive as archive
from test_rc9_nexus import fixture, local, pad, sidecar


class CounterpartTests(TestCase):
    def test_inventory_handles_both_orders_without_promoting_standalone_files(self):
        for suffix in ("", ".unfinished"):
            for meta in (".meta", ".unfinished.meta"):
                names = ["Rival.pack" + suffix, "RIVAL.PACK" + meta]
                for order in (names, names[::-1]):
                    with self.subTest(order=order), fixture() as f:
                        paths = [f.downloads / n for n in order + ["unrelated.pack", "image.png"]]
                        with patch.object(archive.os, "scandir") as scan:
                            scan.return_value.__enter__.return_value = paths
                            self.assertEqual(archive._download_files(f.downloads),
                                             {n.casefold(): n for n in names})
                            scan.assert_called_once_with(f.downloads)

    def test_competing_custom_payload_after_warm_lookup(self):
        for name in ("Rival.pack", " Rival.pack", "Rival.pack.unfinished"):
            for size in (1048576, 1048577):
                with self.subTest(name=name, size=size), fixture() as f:
                    ticket = f.start()["download_id"]
                    f.make_download("Main.zip")
                    self.assertEqual(local(f)["status"], "verified")
                    rival = f.make_download(name)
                    pad(sidecar(rival), size)
                    expected = "ambiguous" if name == name.strip() and size == 1048576 else "unverified"
                    batch = local(f, True)
                    for row in (local(f), batch.get("items", [batch])[-1], f.status(ticket)):
                        self.assertEqual(row["status"], expected)
                        self.assertNotIn("archive", row)
                    self.assertFalse(f.native.queued)

    def test_unclassifiable_payload_prevents_admission(self):
        for name in ("Rival.pack", " Rival.pack", "Rival.pack.unfinished"):
            with self.subTest(name=name), fixture() as f:
                rival = f.make_download(name)
                if name == name.strip():
                    pad(sidecar(rival), 1048577)
                for mode in ("manual", "premium"):
                    row = f.start(mode=mode)
                    self.assertEqual(row["reason"], "download_identity_unverified")
                    self.assertFalse(row["new_download_submitted"])
                    self.assertNotIn("download_id", row)
                    self.assertFalse(f.native.queued)

    def test_late_payload_prevents_reservation_with_unchanged_folder_stamp(self):
        for name in ("Rival.pack", "Rival.pack.unfinished"):
            with self.subTest(name=name), fixture() as f:
                rival = f.make_download(name)
                pad(sidecar(rival), 1048577)
                rival.unlink()
                self.assertEqual(local(f)["status"], "not_found")
                with (patch.object(archive, "_directory_signature", return_value=["constant"]),
                      self.assertRaisesRegex(ValueError, "changed before reservation")):
                    f.start(mode="premium", revalidate=lambda: rival.write_bytes(b"arrived"))
                self.assertTrue(rival.exists())
                self.assertFalse(f.native.queued)
