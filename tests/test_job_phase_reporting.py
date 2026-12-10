"""Job progress is bounded, read-only and belongs to the exact running job."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from mcp_server import dispatch
from mo2_codex_bridge.job_store import JobStore, public_job


class JobPhaseReportingTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = JobStore(self.root)

    def job(self, action, job_id, *, mutation=False, status="running"):
        job = {"job_id": job_id, "action": action, "status": status, "params": {}}
        self.store.reserve(job, mutation=mutation)
        return job

    def test_existing_job_action_reports_the_current_phase_and_exact_poll(self):
        job = self.job("remove_mod", "fixture-removal", mutation=True)
        self.store.report_phase(job, "validating-removal-target")
        self.assertEqual(public_job(job)["operation_phase"]["name"], "validating-removal-target")
        self.store.report_phase(job, "refreshing-after-removal")

        store = self.store

        class FixtureClient:
            def job(self, job_id):
                return public_job(store[job_id])

        response = dispatch({"method": "tools/call", "params": {
            "name": "mo2_job", "arguments": {"job_id": job["job_id"]},
        }}, FixtureClient())
        self.assertFalse(response["isError"])
        payload = json.loads(response["content"][0]["text"])
        self.assertEqual(payload["status"], "running")
        self.assertEqual(payload["operation_phase"]["name"], "refreshing-after-removal")
        self.assertEqual(payload["operation_phase"]["next_read_only_check"],
                         {"tool": "mo2_job", "params": {"job_id": job["job_id"]}})
        self.assertNotIn("params", payload)
        self.assertNotIn("changes_may_have_occurred", payload)

    def test_wrong_job_wrong_phase_and_queued_job_do_not_get_progress(self):
        job = self.job("inspect_staged_update", "fixture-inspection")
        queued = self.job("inspect_staged_update", "not-started", status="queued")
        self.store.report_phase(dict(job), "verifying-staged-payload")
        self.store.report_phase(job, "removing-mod")
        self.store.report_phase(queued, "checking-staged-receipt")
        self.store.report_phase(None, "verifying-staged-payload")
        self.assertNotIn("operation_phase", public_job(job))
        self.assertNotIn("operation_phase", public_job(queued))
        self.store.report_phase(job, "verifying-staged-payload")
        self.assertIn("operation_phase", public_job(job))

    def test_terminal_and_recovered_jobs_do_not_show_old_active_progress(self):
        job = self.job("remove_mod", "fixture-interrupted", mutation=True)
        self.store.report_phase(job, "removing-mod")
        recovered = public_job(JobStore(self.root)[job["job_id"]])
        self.assertTrue(recovered["recovery_required"])
        self.assertNotIn("operation_phase", recovered)
        job.update(status="failed", failure={"changes_may_have_occurred": False})
        self.store.complete(job)
        self.store.report_phase(job, "removing-mod")
        for store in (self.store, JobStore(self.root)):
            result = public_job(store[job["job_id"]])
            self.assertEqual(result["status"], "failed")
            self.assertNotIn("operation_phase", result)
            self.assertFalse(result["failure"]["changes_may_have_occurred"])

    def test_running_timing_repeats_accumulate_and_terminal_timing_excludes_receipt_io(self):
        now = [10.0]
        self.store = JobStore(self.root, clock=lambda: now[0])
        job = self.job("remove_mod", "fixture-timed-removal", mutation=True)
        self.store.report_phase(job, "removing-mod")
        now[0] = 10.25
        self.store.report_phase(job, "removing-mod")
        self.assertEqual(public_job(job, clock=self.store.clock)["operation_phase"]["elapsed_ms"], 250)
        self.assertNotIn("phase_timings_ms", public_job(job))
        now[0] = 10.5
        self.store.report_phase(job, "refreshing-after-removal")
        now[0] = 10.625
        self.store.report_phase(job, "removing-mod")
        now[0] = 10.75
        self.store.finish_phase(job)
        job.update(status="done", result={"removed": True})
        now[0] = 14.0
        self.store.complete(job)
        recovered = public_job(JobStore(self.root)[job["job_id"]])
        self.assertNotIn("operation_phase", recovered)
        self.assertEqual(recovered["phase_timings_ms"], {
            "removing-mod": 625, "refreshing-after-removal": 125,
        })

    def test_nexus_timings_do_not_follow_other_operations_or_child_polls(self):
        now = [1.0]
        self.store = JobStore(self.root, clock=lambda: now[0])
        old = self.job("nexus_find_archive", "fixture-nexus-worker-submission")
        self.store.report_phase(old, "collecting-nexus-evidence")
        now[0] = 1.125
        old.update(status="done", result={"status": "checking_archive"})
        self.store.complete(old)
        new = self.job("nexus_find_archive", "fixture-nexus-collection")
        other = self.job("snapshot", "unrelated-snapshot")
        self.store.report_phase(other, "rechecking-nexus-result")
        self.store.report_phase(old, "rechecking-nexus-result")
        self.store.report_phase(new, "rechecking-nexus-result")
        now[0] = 1.5
        self.store.finish_phase(new)
        self.assertNotIn("phase_timings_ms", public_job(other))
        self.assertEqual(public_job(old)["phase_timings_ms"], {"collecting-nexus-evidence": 125})
        self.assertEqual(public_job(new)["phase_timings_ms"], {"rechecking-nexus-result": 375})


if __name__ == "__main__":
    unittest.main()
