"""Regression models for a 0-byte predecessor. Fake native callbacks, isolated disk."""
import hashlib
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

import test_nexus_downloads as fixes

FIRST = (919, 9851)
LATER = (91, 42)
URL = fixes.FILE_URL.replace('/91?', '/919?').replace('file_id=42', 'file_id=9851')


def catalog(game, mod):
    if mod == FIRST[0]:
        return {'files': [dict(fixes.CATALOG['files'][1], file_id=FIRST[1])]}
    return fixes.CATALOG


class ZeroTransfer(TestCase):
    start = fixes.DownloadsFixture.start
    status = fixes.DownloadsFixture.status
    make_download = fixes.DownloadsFixture.make_download
    retry = fixes.DownloadsFixture.retry

    def open_bridge(self):
        return fixes.DownloadsFixture.open_bridge(self, catalog=catalog)

    def setUp(self):
        fixes.DownloadsFixture.setUp(self)
        self.native.idle = False
        first = self.start(mode='premium', url=URL)
        self.assertEqual(first['status'], 'tracking_native_request')
        self.original = first['download_id']
        self.part = self.make_download("Fixture-First.zip", mod_id=FIRST[0], file_id=FIRST[1], incomplete=True)
        self.part.write_bytes(b'')
        self.meta = Path(str(self.part) + '.meta')
        self.active = self.meta.read_bytes().replace(b'paused=true', b'paused=false')
        self.meta.write_bytes(self.active)
        self.before = self.inventory()
        self.assertEqual(self.bridge._pacing_marker(), self.original)

    def inventory(self):
        return {p.name: (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
                for p in self.downloads.iterdir()}

    def starts(self):
        return [r[1:] for r in self.native.queued]

    def next_file(self):
        result = self.start(mode='premium', url=fixes.FILE_URL)
        self.assertIn(LATER, [r[1:] for r in self.native.requests])
        return result

    def blocked(self):
        answer = self.next_file()
        self.assertEqual(answer['status'], 'waiting_for_previous_download')
        self.assertEqual(answer['previous_download_id'], self.original)
        self.assertEqual(answer['next_read_only_check'], {
            'action': 'nexus_download_status', 'params': {'download_id': self.original}})
        self.assertFalse(answer['new_download_submitted'])
        self.assertNotIn('download_id', answer)
        self.assertIsNone(self.bridge._read(answer['provisional_download_id']))
        self.assertEqual(self.bridge._pacing_marker(), self.original)
        self.assertEqual(self.starts(), [FIRST])
        return answer

    def observe_partial(self):
        result = self.status(self.original)
        self.assertEqual(result['status'], 'incomplete')
        self.assertNotIn('archive', result)
        self.assertNotIn('queue_idle', result)
        self.assertNotIn("private-url", str(result))
        return result

    def release(self):
        r = self.next_file()
        self.assertEqual(r['status'], 'tracking_native_request')
        self.assertEqual(self.bridge._pacing_marker(), r['download_id'])
        self.assertEqual(self.next_file()['download_id'], r['download_id'])
        self.assertEqual(self.starts(), [FIRST, LATER])

    def remove_fixture_pair(self):
        # Simulate the change a native cancellation completes in a fresh temporary fixture.
        self.assertEqual(self.part.parent, self.root/'downloads')
        self.part.unlink()
        self.meta.unlink()

    def test_idle_claim_alone_cannot_dispose_of_zero_partial(self):
        self.native.idle = True
        self.now += 60
        self.observe_partial()
        self.blocked()
        self.blocked()
        self.assertEqual(self.inventory(), self.before)

    def test_long_delay_metadata_and_restart_do_not_make_zero_a_start(self):
        for elapsed in (0, 5, 65, 3600, 86400):
            self.now = 100.0 + elapsed
            self.observe_partial()
            self.blocked()
        self.bridge.close()
        self.bridge = self.open_bridge()
        self.now += 65
        self.observe_partial()
        self.blocked()
        self.blocked()
        self.assertEqual(self.inventory(), self.before)

    def test_fallback_files_outside_downloads_do_not_release_or_duplicate(self):
        self.now += 60
        self.blocked()
        external = self.root/'outside'
        external.mkdir()
        for filename in ['First.zip','Other.zip']:
            f = external / filename
            f.write_bytes(b'archive')
            self.assertEqual(hashlib.sha256(f.read_bytes()).digest(),hashlib.sha256(b'archive').digest())
        self.observe_partial()
        self.blocked()
        self.assertEqual(self.start(mode='premium',url=URL)['download_id'], self.original)
        with self.assertRaises(ValueError):
            self.retry(self.original)
        self.native.idle = True
        with self.assertRaises(ValueError):
            self.retry(self.original)
        self.assertEqual(self.inventory(), self.before)
        self.assertEqual(self.starts(), [FIRST])

    def test_ambiguous_second_archive_never_releases_pacing(self):
        self.now += 60
        self.make_download('Different.zip',mod_id=FIRST[0],file_id=FIRST[1])
        self.assertEqual(self.status(self.original)['status'], 'ambiguous')
        self.blocked()
        self.blocked()

    def test_growth_requires_fresh_observation_then_full_spacing(self):
        self.now += 60
        self.blocked()
        self.part.write_bytes(b'a')
        self.observe_partial()
        self.blocked()
        self.assertEqual(self.next_file()['retry_after_seconds'], 5)
        self.now += 4.999
        self.assertEqual(self.next_file()['status'], 'download_paced')
        self.now = 165.0
        self.release()
        self.observe_partial()

    def test_paused_growth_stays_blocked(self):
        self.meta.write_bytes(self.active.replace(b'paused=false',b'paused=true'))
        self.part.write_bytes(b'a')
        self.now += 60
        self.blocked()
        self.now += 10
        self.observe_partial()
        self.blocked()

    def test_partial_becomes_verified_then_next_is_paced_once(self):
        self.now += 60
        self.blocked()
        self.remove_fixture_pair()
        self.make_download('Fixture-First.zip',mod_id=FIRST[0],file_id=FIRST[1])
        self.assertEqual(self.status(self.original)['status'], 'verified')
        self.assertEqual(self.next_file()['retry_after_seconds'], 5)
        self.now += 5
        self.release()

    def test_cancel_requested_is_not_cancel_complete(self):
        self.now += 60
        self.observe_partial()
        self.blocked()
        self.remove_fixture_pair()
        self.assertEqual(self.status(self.original)['status'], 'waiting')
        self.blocked()
        self.native.idle = True
        self.native.single_instance = False
        self.assertEqual(self.status(self.original)['status'], 'waiting')
        self.blocked()
        self.native.single_instance = True
        self.assertEqual(self.status(self.original)['status'], 'no_archive')
        self.release()

    def test_orphan_sidecar_only_can_release_once_idle(self):
        self.now += 60
        self.assertEqual(self.part.parent, self.root/'downloads')
        self.part.unlink()
        self.assertEqual(self.status(self.original)['status'], 'metadata_only')
        self.blocked()
        self.native.idle = True
        self.assertEqual(self.status(self.original)['status'], 'no_archive')
        self.release()
        self.assertEqual(self.meta.read_bytes(), self.active)

    def test_recent_absence_still_obeys_minimum_gap(self):
        self.remove_fixture_pair()
        self.native.idle = True
        self.assertEqual(self.status(self.original)['status'], 'no_archive')
        self.assertEqual(self.next_file()['retry_after_seconds'], 5)
        self.now += 5
        self.release()

    def test_returning_partial_revokes_absence(self):
        self.remove_fixture_pair()
        self.native.idle = True
        self.now += 60
        self.assertEqual(self.status(self.original)['status'], 'no_archive')
        self.part.write_bytes(b'')
        self.meta.write_bytes(self.active)
        self.blocked()
        self.observe_partial()

    def test_idle_changes_before_handoff_leave_prior_marker(self):
        self.remove_fixture_pair()
        self.native.idle = True
        self.now += 60
        self.assertEqual(self.status(self.original)['status'], 'no_archive')
        real = self.bridge._reserve
        def rival(record):
            saved = real(record)
            self.native.idle = False
            return saved
        with patch.object(self.bridge,'_reserve',side_effect=rival):
            self.assertEqual(self.next_file()['status'], 'submission_blocked')
        self.assertEqual(self.bridge._pacing_marker(), self.original)
        self.assertEqual(self.starts(), [FIRST])

    def test_existing_unrelated_archive_is_observed_without_another_start(self):
        self.now += 60
        self.blocked()
        ready = self.make_download("Later.zip", mod_id=LATER[0],file_id=LATER[1])
        new = self.next_file()
        self.assertEqual(new['status'], 'preexisting')
        self.assertEqual(self.bridge._pacing_marker(), self.original)
        self.assertEqual(self.starts(), [FIRST])
        self.assertEqual(ready.read_bytes(), b'archive')
        self.observe_partial()

    def test_local_lookup_does_not_change_previous_native_marker(self):
        self.now += 60
        self.blocked()
        self.make_download("Later.zip", mod_id=LATER[0],file_id=LATER[1])
        args={'url':fixes.FILE_URL}
        self.assertEqual(self.bridge.find_archive(args)['status'], 'checking_archive')
        self.assertEqual(self.bridge.find_archive(args)['status'], 'verified')
        self.assertEqual(self.starts(), [FIRST])
        self.assertEqual(self.bridge._pacing_marker(), self.original)
        self.observe_partial()

    def test_repeated_wait_cost_without_new_information(self):
        with patch.object(self.bridge, '_observe_preceding_start',
                          wraps=self.bridge._observe_preceding_start) as probe:
            for _ in range(6):
                self.now += 6
                self.observe_partial()
                self.blocked()
            self.assertEqual(probe.call_count, 6)
        self.assertEqual(self.inventory(), self.before)
        self.assertEqual(self.starts(), [FIRST])

    def test_absence_after_restart_requires_new_check_and_spacing(self):
        self.now += 60
        self.blocked()
        self.remove_fixture_pair()
        self.native.idle = True
        self.assertEqual(self.status(self.original)['status'], 'no_archive')
        self.bridge.close()
        self.bridge = self.open_bridge()
        self.blocked()
        self.assertEqual(self.status(self.original)['status'], 'no_archive')
        self.assertEqual(self.next_file()['retry_after_seconds'], 5)
        self.now += 5
        self.release()

    def test_partial_observations_do_not_claim_start_or_expiry(self):
        from mo2_codex_bridge import nexus_archive as na
        with patch.object(na, "_scan", wraps=na._scan) as scans, patch.object(
                na, "_hash_payload", side_effect=AssertionError("partial hashed")):
            first = self.observe_partial()
            self.assertEqual(scans.call_count, 1)
            self.assertEqual(first["partial"], dict(bytes=0, metadata_paused=False,
                                                     metadata_removed=False, observation="sampled",
                                                     observed_seconds=0, reason="empty_partial"))
            self.assertIn("Do not resubmit", first["message"])
            self.now += 600
            second = self.observe_partial()
            self.assertEqual(scans.call_count, 2)
            self.assertEqual(second["partial"]["observation"], "no_growth_observed")
            self.assertEqual(second["partial"]["interval_seconds"], 600)
            self.assertNotIn("stamp", str(second))
            self.assertNotIn("Fixture-First", str(second))
            self.assertNotIn("sha256", str(second))
        waiting = self.blocked()
        self.assertIn("empty, paused", waiting["message"])
        self.assertNotIn("finds a matching partial", waiting["message"])
        self.assertNotIn("confirmed", self.bridge.pacing)

    def test_stable_progress_resets_after_growth_or_restart(self):
        self.observe_partial()
        self.now += 5
        self.part.write_bytes(b'a')
        growing = self.observe_partial()["partial"]
        self.assertEqual((growing["bytes"], growing["observation"]), (1, "growth_observed"))
        self.now += 2
        again = self.observe_partial()["partial"]
        self.assertEqual(again["interval_seconds"], 2)
        self.bridge.close()
        self.bridge = self.open_bridge()
        self.now += 80
        self.assertEqual(self.observe_partial()["partial"]["observation"], "sampled")

    def test_partial_identity_changes_reset_no_growth(self):
        self.observe_partial()
        replacement = self.downloads / "replacement.tmp"
        replacement.write_bytes(b"")
        replacement.replace(self.part)
        self.now += 10
        self.assertEqual(self.observe_partial()["partial"]["observation"], "sampled")
        for before, after, key in ((b'paused=false', b'paused=true', 'metadata_paused'),
                                   (b'removed=false', b'removed=true', 'metadata_removed'),
                                   (b'paused=false', b'paused=unknown', 'metadata_paused')):
            self.meta.write_bytes(self.active.replace(before, after))
            self.now += 10
            row = self.observe_partial()
            self.assertEqual(row["partial"]["observation"], "sampled")
            self.assertIs(row["partial"][key], None if b'unknown' in after else True)
            self.assertNotIn("unknown", str(row))
            self.blocked()

    def test_do_not_carry_observations_through_ambiguity_or_another_session(self):
        self.observe_partial()
        rival = self.make_download("Other.zip", mod_id=FIRST[0], file_id=FIRST[1])
        self.now += 5
        mixed = self.status(self.original)
        self.assertEqual(mixed["status"], "ambiguous")
        self.assertNotIn("partial", mixed)
        rival.unlink()
        Path(str(rival) + ".meta").unlink()
        self.now += 15
        self.assertEqual(self.observe_partial()["partial"]["observation"], "sampled")
        self.bridge.cancel_archive_reads()
        self.now += 2
        self.assertEqual(self.observe_partial()["partial"]["observation"], "sampled")

    def test_mixed_partial_aliases_have_no_progress_claim(self):
        (self.downloads / "Fixture-First.zip").write_bytes(b"")
        self.assertNotIn("partial", self.observe_partial())
        self.blocked()

    def test_compact_exact_status_retains_partial_evidence(self):
        pending = self.bridge.status({"download_id": self.original, "compact": True})
        result = self.bridge.status(pending["next_read_only_check"]["params"])
        self.assertEqual(result["partial"]["bytes"], 0)
        self.assertEqual(result["status"], "incomplete")
        self.assertIn("Inspect", result["message"])
        self.assertNotIn("private-url", str(result))
        self.assertNotIn("archive_timings_ms", result)
        self.assertEqual(self.inventory(), self.before)

    def test_instant_repeat_does_not_claim_missing_progress(self):
        self.observe_partial()
        self.now += .1
        self.assertEqual(self.observe_partial()["partial"]["observation"], "sampled")
        self.now += 1
        self.assertEqual(self.observe_partial()["partial"]["observation"], "no_growth_observed")
        self.part.write_bytes(b"over-limit")
        self.now += 1
        result = self.observe_partial()
        self.assertIn("exceeds", result["message"])
        self.assertEqual(result["partial"]["bytes"], 10)
        self.blocked()
        self.now += 10
        self.blocked()

    def test_late_file_evidence_is_sampled_at_delivery(self):
        params = dict(download_id=self.original)
        self.assertEqual(self.bridge.status(params)["status"], "checking_archive")
        self.part.write_bytes(b"new")
        row = self.bridge.status(params)
        if row["status"] == "checking_archive":
            row = self.bridge.status(params)
        self.assertEqual(row["partial"]["bytes"], 3)
        self.assertNotIn("confirmed", self.bridge.pacing)
        self.assertEqual(self.starts(), [FIRST])
