"""Offline Nexus identity regressions. Use real Windows files and fake queue callbacks."""
from hashlib import sha256
import mmap
import os
import struct
from unittest import TestCase, skipUnless
from unittest.mock import patch

from mo2_codex_bridge import archive_worker, nexus_archive, nexus_downloads, nexus_file_identity
import test_nexus_downloads as fixture


class LocalChecks(TestCase):
    def setUp(self):
        self.f = fixture.DownloadsFixture()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.bridge = self.f.bridge

    def lookup(self, batch=False):
        items = [{"url": fixture.MOD_URL, "file_id": n} for n in (42, 43)]
        pending = self.bridge.find_archive({"items": items} if batch else items[0])
        self.assertEqual(pending["status"], "checking_archive")
        final = self.bridge.find_archive(pending["next_read_only_check"]["params"])
        row = final["items"][0] if "items" in final else final
        self.assertEqual("archive" in row, row["status"] == "verified")
        return row

    def premium(self):
        for _ in range(3):
            result = self.f.start(mode="premium")
            if result["status"] != "file_lookup_pending":
                return result
        self.fail("Synthetic native metadata did not complete")


class ArchiveInventoryTests(LocalChecks):
    def check_unsupported(self, filename, *, partial=False):
        request = self.f.start()["download_id"]
        path = self.f.make_download(filename, incomplete=partial)
        for group in (False, True):
            self.assertEqual(self.lookup(group)["status"], "unverified")
        self.assertEqual(self.f.status(request)["status"], "unverified")
        with self.assertRaises(ValueError):
            self.f.retry(request)
        with self.assertRaises(ValueError):
            archive_worker.archive_path(str(path))
        self.f.make_download("Known.7z")
        for group in (False, True):
            self.assertEqual(self.lookup(group)["status"], "ambiguous")
        self.assertFalse(self.f.native.queued)

    def test_split_first_part_is_neither_installable_nor_absent(self):
        self.check_unsupported("Multipart.7z.001")

    def test_unfinished_split_first_part_blocks_retry_even_when_idle(self):
        self.check_unsupported("Multipart.7z.001", partial=True)

    def test_installer_specific_file_is_a_competitor(self):
        self.check_unsupported("Custom.other")

    def test_matching_multipart_file_blocks_premium_even_without_expected_name(self):
        self.f.make_download("Multipart.7z.001")
        self.assertEqual(self.premium()["status"], "preexisting")
        self.assertFalse(self.f.native.queued)

    def replace_meta(self, old, new):
        path = self.f.make_download("Exact.7z").with_suffix(".7z.meta")
        raw = path.read_bytes()
        self.assertIn(old, raw)
        path.write_bytes(raw.replace(old, new))

    def test_description_separator_does_not_create_ini_section(self):
        self.replace_meta(b"[General]", "[General]\r\ndescription=details\u2028[Optional]".encode())
        self.assertEqual(self.lookup()["status"], "verified")
        self.assertEqual(self.premium()["status"], "preexisting")
        self.assertFalse(self.f.native.queued)
        self.f.make_download("Second.zip")
        self.assertEqual(self.lookup(True)["status"], "ambiguous")

    def test_quoted_identity_matches_including_for_tracked_status(self):
        request = self.f.start()["download_id"]
        self.replace_meta(b"repository=Nexus", b'repository="Nexus"')
        self.assertEqual(self.f.status(request)["status"], "verified")
        self.assertEqual(self.lookup(True)["status"], "verified")
        with self.assertRaises(ValueError):
            self.f.retry(request)

    def test_disputed_escape_does_not_exclude_a_competing_archive(self):
        self.replace_meta(b"repository=Nexus", b'repository="Nex\\x75s"')
        self.assertEqual(self.lookup()["status"], "unverified")
        self.f.make_download("Second.zip")
        self.assertEqual(self.lookup(True)["status"], "unverified")
        self.assertFalse(self.f.native.queued)

    def check_blocked_premium(self):
        reply = self.premium()
        self.assertEqual(reply["status"], "unverified")
        self.assertEqual(reply["coverage"], "incomplete")
        self.assertEqual(reply["reason"], "download_identity_unverified")
        self.assertFalse(reply["new_download_submitted"])
        self.assertNotIn("archive", reply)
        self.assertNotIn("download_id", reply)
        self.assertIsNone(self.bridge._read(reply["provisional_download_id"]))
        self.assertFalse(self.f.native.queued)

    def test_noncanonical_root_header_never_proves_absence(self):
        for header in (b"[general]", b"[General] ; description", b"[ General ]"):
            with self.subTest(header=header):
                self.replace_meta(b"[General]", header)
                self.check_blocked_premium()
                self.assertEqual(self.lookup()["status"], "unverified")
                self.assertFalse(self.f.native.queued)

    def test_duplicate_identity_is_not_valid_negative_evidence(self):
        self.replace_meta(b"fileID=42", b"fileID=41\r\nfileID=42")
        self.assertEqual(self.lookup()["status"], "unverified")
        self.check_blocked_premium()
        self.assertFalse(self.f.native.queued)

    def test_unrelated_repository_remains_a_nonmatch(self):
        self.replace_meta(b"repository=Nexus", b'repository="Other"')
        self.assertEqual(self.lookup()["status"], "not_found")
        self.assertEqual(self.premium()["status"], "tracking_native_request")
        self.assertEqual(len(self.f.native.queued), 1)


@skipUnless(os.name == "nt", "Windows file sharing and file sequence numbers")
class WindowsArchiveIdentityTests(LocalChecks):
    def edit(self, path, old=b"archive", new=b"changed"):
        raw = path.read_bytes()
        self.assertEqual(raw.count(old), 1)
        self.assertEqual(len(old), len(new))
        with path.open("r+b") as output, mmap.mmap(output.fileno(), 0, access=mmap.ACCESS_WRITE) as mapping:
            mapping[:] = raw.replace(old, new)
            mapping.flush()
        self.assertEqual(path.read_bytes(), raw.replace(old, new))

    def test_completed_mapping_invalidates_warm_cache_even_when_legacy_signature_matches(self):
        request = self.f.start()["download_id"]
        path = self.f.make_download("Exact.7z")
        before = nexus_file_identity.path_change_signature(path)
        self.assertEqual(len(before), 6)
        with patch.object(nexus_archive, "_hash_payload", wraps=nexus_archive._hash_payload) as hashes:
            first = self.lookup(True)
            self.assertEqual(self.lookup()["archive"], first["archive"])
            self.assertEqual(hashes.call_count, 1)
            self.edit(path)
            after = nexus_file_identity.path_change_signature(path)
            self.assertEqual(before[:3], after[:3])
            result = self.f.status(request)
            self.assertEqual(result["status"], "verified")
            self.assertEqual(result["archive"]["sha256"], sha256(b"changed").hexdigest())
            self.assertEqual(hashes.call_count, 2)
            self.assertEqual(self.lookup(True)["archive"], result["archive"])
            self.assertEqual(hashes.call_count, 2)
        self.assertEqual(len(archive_worker.archive_identity(path)["file_identity"]), 6)

    def test_second_hash_detects_mapped_edit_to_first_payload(self):
        first = self.f.make_download("First.zip")
        self.f.make_download("Second.zip", file_id=43)
        original = nexus_archive._hash_payload

        def intervene(*args):
            if hashes.call_count == 2:
                self.edit(first)
            return original(*args)

        with patch.object(nexus_archive, "_hash_payload", side_effect=intervene) as hashes:
            self.assertEqual(self.lookup(True)["status"], "unverified")
            self.assertEqual(hashes.call_count, 2)
        self.assertEqual(self.lookup(True)["archive"]["sha256"], sha256(b"changed").hexdigest())

    def test_same_file_sidecar_can_change_during_long_hash_and_withholds_path(self):
        meta = self.f.make_download("Exact.zip").with_suffix(".zip.meta")
        original = nexus_archive._hash_payload

        def intervene(*args):
            self.edit(meta, b"fileID=42", b"fileID=43")
            return original(*args)

        with patch.object(nexus_archive, "_hash_payload", side_effect=intervene):
            self.assertEqual(self.lookup()["status"], "unverified")
        self.assertEqual(self.lookup()["status"], "not_found")

    def test_mapped_sidecar_edit_after_worker_withholds_attribution(self):
        meta = self.f.make_download("Exact.zip").with_suffix(".zip.meta")
        original = nexus_downloads.current_nexus_handoff

        def intervene(*args, **kwargs):
            self.edit(meta, b"fileID=42", b"fileID=43")
            return original(*args, **kwargs)

        with patch.object(nexus_downloads, "current_nexus_handoff", side_effect=intervene) as checked:
            self.assertEqual(self.lookup(True)["status"], "unverified")
        checked.assert_called_once()
        self.assertEqual(self.lookup()["status"], "not_found")

    def test_owner_holds_payload_and_competing_sidecars_until_joint_sample_finishes(self):
        first = self.f.make_download("First.zip")
        rival = self.f.make_download("Competitor.zip", file_id=41).with_suffix(".zip.meta")
        self.f.make_download("Second.zip", file_id=43)
        original = nexus_archive.pinned_path_change_signature
        blocked = []

        def observe(path, **kwargs):
            result = original(path, **kwargs)
            if kwargs.get("held") and path.name == "Second.zip":
                for leaf in (first, first.with_suffix(".zip.meta"), rival):
                    with self.assertRaises(PermissionError):
                        leaf.open("r+b").close()
                    blocked.append(leaf)
            return result

        with patch.object(nexus_archive, "pinned_path_change_signature", side_effect=observe):
            self.assertEqual(self.lookup(True)["status"], "verified")
        self.assertEqual(len(blocked), 3)
        for path in blocked:
            path.open("r+b").close()

    def test_sustained_writable_mapping_blocks_verification(self):
        path = self.f.make_download("Exact.zip")
        self.assertEqual(self.lookup()["status"], "verified")
        with path.open("r+b") as stream:
            view = mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_WRITE)
        with view:
            view[:] = b"changed"
            view.flush()
            self.assertEqual(self.lookup()["status"], "unverified")
        after = self.lookup()
        if after["status"] == "unverified":
            # Closing the mapping can advance the change record after hashing.
            # Only this explicit no-result is safe to repeat once.
            self.assertNotIn("archive", after)
            self.assertEqual(after.get("message"), "Archive evidence changed during the check. Repeat the exact lookup.")
            print("Post-mapping first read withheld:", after["message"])
            after = self.lookup()
        self.assertEqual(after["status"], "verified", after)
        self.assertEqual(after["archive"]["sha256"], sha256(b"changed").hexdigest())

    def test_mapped_competitor_after_marker_blocks_native_call_and_replay(self):
        meta = self.f.make_download("Competing.zip", file_id=41).with_suffix(".zip.meta")
        marker = self.bridge._pacing_path()
        save = nexus_downloads.atomic_write
        edits = []

        def intervene(path, *args, **kwargs):
            result = save(path, *args, **kwargs)
            if path == marker and not edits:
                self.edit(meta, b"fileID=41", b"fileID=42")
                edits.append(True)
            return result

        with patch.object(nexus_downloads, "atomic_write", side_effect=intervene):
            answer = self.premium()
        self.assertEqual(edits, [True])
        self.assertEqual(answer["status"], "submission_blocked")
        self.assertEqual(self.premium()["download_id"], answer["download_id"])
        self.assertFalse(self.f.native.queued)
        self.assertEqual(self.lookup()["status"], "verified")

    def test_missing_usn_rehashes_on_worker_and_holds_pins_through_handoff(self):
        path = self.f.make_download("Exact.zip")
        owner = nexus_downloads.current_nexus_handoff
        probes = []

        def owner_check(*args, **kwargs):
            for leaf in (path, path.with_suffix(".zip.meta")):
                with self.assertRaises(PermissionError):
                    leaf.open("r+b").close()
                probes.append(leaf)
            with patch.object(nexus_archive, "_hash_payload", side_effect=AssertionError("owner read")):
                return owner(*args, **kwargs)

        with (patch.object(nexus_file_identity, "_file_usn", return_value=None),
              patch.object(nexus_downloads, "current_nexus_handoff", side_effect=owner_check),
              patch.object(nexus_archive, "_hash_payload", wraps=nexus_archive._hash_payload) as hashed):
            self.assertEqual(self.lookup()["status"], "verified")
            self.edit(path)
            self.assertEqual(self.lookup(True)["archive"]["sha256"], sha256(b"changed").hexdigest())
            self.assertEqual(hashed.call_count, 4)
        self.assertEqual(len(probes), 4)
        for leaf in probes:
            leaf.open("r+b").close()

    def test_missing_usn_rejects_mapped_changes_and_releases_after_failed_delivery(self):
        path = self.f.make_download("Exact.zip")
        params = {"url": fixture.FILE_URL}
        with patch.object(nexus_file_identity, "_file_usn", return_value=None):
            self.assertEqual(self.bridge.find_archive(params)["status"], "checking_archive")
            self.edit(path)
            self.assertEqual(self.bridge.find_archive(params)["status"], "unverified")
            path.open("r+b").close()
            self.assertEqual(self.lookup()["archive"]["sha256"], sha256(b"changed").hexdigest())

    def test_missing_usn_preserves_both_start_checks_and_releases_before_native(self):
        path = self.f.make_download("Competing.zip", file_id=41).with_suffix(".zip.meta")
        original = self.f.native.prepare_queue
        native_calls = []

        def check_release(*args):
            submit = original(*args)

            def native():
                path.open("r+b").close()
                native_calls.append(True)
                submit()
            return native

        with (patch.object(nexus_file_identity, "_file_usn", return_value=None),
              patch.object(self.f.native, "prepare_queue", side_effect=check_release)):
            answer = self.premium()
            self.assertEqual(answer["status"], "tracking_native_request")
            self.assertEqual(self.premium()["download_id"], answer["download_id"])
        self.assertEqual(native_calls, [True])
        self.assertEqual(len(self.f.native.queued), 1)

    def test_missing_usn_marker_failure_releases_pins_without_queueing(self):
        path = self.f.make_download("Competing.zip", file_id=41).with_suffix(".zip.meta")
        marker = self.bridge._pacing_path()
        write = nexus_downloads.atomic_write
        failures = []

        def prevent_marker(file, *args, **kwargs):
            if file == marker:
                kwargs["before_replace"]()
                with self.assertRaises(PermissionError):
                    path.open("r+b").close()
                failures.append(True)
                raise OSError("Synthetic marker failure")
            return write(file, *args, **kwargs)

        with (patch.object(nexus_file_identity, "_file_usn", return_value=None),
              patch.object(nexus_downloads, "atomic_write", side_effect=prevent_marker)):
            self.assertEqual(self.premium()["status"], "submission_blocked")
        self.assertEqual(failures, [True])
        self.assertFalse(self.f.native.queued)
        path.open("r+b").close()

    def test_missing_usn_requires_worker_sidecar_bytes_under_pin(self):
        meta = self.f.make_download("Exact.zip").with_suffix(".zip.meta")
        pin = nexus_archive._pin_unjournaled
        edits = []

        def before_pin(*args):
            self.edit(meta, b"fileID=42", b"fileID=43")
            edits.append(True)
            return pin(*args)

        with (patch.object(nexus_file_identity, "_file_usn", return_value=None),
              patch.object(nexus_archive, "_pin_unjournaled", side_effect=before_pin)):
            self.assertEqual(self.lookup()["status"], "unverified")
        self.assertEqual(edits, [True])
        self.assertEqual(self.lookup()["status"], "not_found")
        meta.open("r+b").close()

    def test_missing_usn_cancelled_during_pin_sweep_releases_all_files(self):
        payload = self.f.make_download("Exact.zip")
        second = self.f.make_download("Other.zip", file_id=41)
        target = dict(game="skyrimspecialedition", game_short="SkyrimSE", mod_id=91, file_id=42)
        original = nexus_archive.pinned_path_change_signature
        held = []

        def sample(path, **kwargs):
            result = original(path, **kwargs)
            if kwargs.get("held"):
                held.append(path)
            return result

        with (patch.object(nexus_file_identity, "_file_usn", return_value=None),
              patch.object(nexus_archive, "pinned_path_change_signature", side_effect=sample)):
            base, evidence = nexus_archive.inspect_existing_nexus_archive(self.f.downloads, target)
            handoff = {}
            self.assertFalse(nexus_archive.revalidate_verified_archive(
                self.f.downloads, target, base, evidence, cancelled=lambda: bool(held), handoff=handoff))
        self.assertEqual(len(held), 1)
        self.assertFalse(handoff)
        for path in (payload, payload.with_suffix(".zip.meta"), second.with_suffix(".zip.meta")):
            path.open("r+b").close()

    def test_file_usn_versions_and_missing_record_choose_conservative_path(self):
        kernel = nexus_file_identity.windows_files()

        def answer(handle, control, unused, length, data, capacity, count, overlapped):
            if not version:
                return False
            struct.pack_into("<IH", data, 0, size, version)
            struct.pack_into("<q", data, 24 if version == 2 else 40, usn)
            count._obj.value = 96
            return True

        with patch.object(kernel, "DeviceIoControl", side_effect=answer):
            for version, size, usn, expected in (
                    (2, 88, 123, "123"), (3, 96, 123, "123"), (0, 0, 0, None),
                    (4, 88, 123, None), (2, 24, 123, None), (2, 128, 123, None),
                    (3, 96, 0, None), (2, 88, -1, None)):
                with self.subTest(version=version, size=size, usn=usn):
                    self.assertEqual(nexus_file_identity._file_usn(0), expected)
