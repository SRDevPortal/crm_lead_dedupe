from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from tempfile import TemporaryDirectory
import shutil
import subprocess
import time
from unittest import TestCase, skipUnless
from unittest.mock import MagicMock, patch

import frappe
from frappe.utils import CallbackManager
from frappe.utils.redis_wrapper import RedisWrapper

from crm_lead_dedupe import scheduler, wakeup
from crm_lead_dedupe.leads import dup_hooks


class TimingTests(TestCase):
    def test_pending_only_and_unchanged_input(self):
        lead = frappe._dict(sr_mobile_norm="9876543210", sr_dedupe_pending=0,
                            sr_dedupe_stage="", is_new=lambda: False)
        with (
            patch.object(dup_hooks, "get_setting", side_effect=lambda key: 5 if key.endswith("delay_seconds") else 0),
            patch.object(dup_hooks, "is_enabled", return_value=True),
            patch.object(wakeup, "schedule_after_commit") as schedule,
        ):
            dup_hooks._mark_doc_pending(lead)
            self.assertEqual(lead.sr_dedupe_not_before - lead.sr_dedupe_queued_at, timedelta(seconds=5))
            dup_hooks._mark_doc_pending(lead)
            with patch.object(dup_hooks, "_metadata_missing", return_value=["source"]):
                dup_hooks._mark_doc_pending(lead, force=True)
            self.assertEqual(lead.sr_dedupe_stage, "Waiting for Metadata")
            lead.sr_mobile_norm = "0000000000"
            dup_hooks._mark_doc_pending(lead, force=True)
            schedule.assert_called_once_with(5)

    def test_only_committed_short_delays_schedule(self):
        callbacks = CallbackManager()
        with patch.object(wakeup, "frappe") as api, patch.object(wakeup, "_schedule") as submit:
            api.db.after_commit = callbacks
            api.conf = {}
            api.flags.in_migrate = False
            wakeup.schedule_after_commit(5)
            submit.assert_not_called()
            callbacks.reset()
            wakeup.schedule_after_commit(30)
            api.conf["crm_lead_dedupe_cron_only"] = 1
            wakeup.schedule_after_commit(5)
            callbacks.run()
            submit.assert_not_called()
            api.conf.clear()
            wakeup.schedule_after_commit(5)
            callbacks.run()
            submit.assert_called_once()

    def test_recheck_whole_group_under_lock(self):
        now = datetime(2026, 12, 30, 12)
        ready = frappe._dict(name="A", sr_dedupe_pending=1, sr_dedupe_stage="Pending", sr_dedupe_not_before=now)
        with (
            patch.object(scheduler, "frappe", wraps=frappe) as api,
            patch.object(scheduler, "now_datetime", return_value=now),
            patch.object(scheduler, "pipeline_scope_enabled", return_value=True),
        ):
            api.db = MagicMock()
            api.QueryTimeoutError = frappe.QueryTimeoutError
            check = scheduler._claim_due_group
            api.db.sql.return_value = [ready]
            self.assertEqual(check("number", "A"), ["A"])
            self.assertIn("FOR UPDATE NOWAIT", api.db.sql.call_args.args[0])
            self.assertEqual(api.db.sql.call_args.args[1], ("number", "A"))
            for stage, delta in [("Pending", 1), ("Waiting for Metadata", 0), ("Processing", 0)]:
                api.db.sql.return_value = [ready, frappe._dict(
                    sr_dedupe_pending=1, sr_dedupe_stage=stage,
                    sr_dedupe_not_before=now + timedelta(seconds=delta))]
                self.assertFalse(check("number", "A"))
            api.db.sql.return_value = [frappe._dict(sr_dedupe_pending=0)]
            self.assertFalse(check("number", "A"))
            api.db.sql.side_effect = frappe.QueryTimeoutError()
            self.assertFalse(check("number", "A"))


@skipUnless(shutil.which("redis-server"), "requires disposable Redis")
class WakeupRedisTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        socket = temp.name + "/redis.sock"
        proc = subprocess.Popen(["redis-server", "--port", "0", "--unixsocket", socket,
                                 "--save", "", "--dir", temp.name], stdout=subprocess.DEVNULL)
        self.addCleanup(proc.wait, timeout=5)
        self.addCleanup(proc.terminate)
        cache = RedisWrapper(unix_socket_path=socket)
        self.addCleanup(cache.close)
        for _ in range(100):
            if cache.connected():
                break
            time.sleep(0.02)
        self.assertTrue(cache.connected())
        cache.make_key = lambda key: ("test|" + key).encode()
        mock = patch.object(wakeup, "frappe")
        self.api = mock.start()
        self.addCleanup(mock.stop)
        self.api.cache.return_value = cache
        self.api.conf = {}

    def test_concurrent_saves_share_one_job_and_later_deadline_rearms(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(wakeup._schedule, [105] * 20))
        self.api.enqueue.assert_called_once()
        job = self.api.enqueue.call_args.kwargs
        self.assertEqual(job.pop("queue"), "long")
        wakeup._schedule(108)
        with (patch.object(wakeup, "time", side_effect=[100, 105, 106, 108]),
              patch.object(wakeup, "sleep") as wait,
              patch.object(scheduler, "run_auto_merge_scheduler") as sweep):
            wakeup.run(**job)
            wait.assert_called_once_with(5)
            self.assertEqual(self.api.enqueue.call_count, 2)
            followup = self.api.enqueue.call_args.kwargs
            followup.pop("queue")
            wakeup.run(**followup)
            wait.assert_called_with(2)
            self.assertEqual(sweep.call_count, 2)
            self.assertEqual(self.api.enqueue.call_count, 2)

    def test_enqueue_failure_releases_gate_and_stale_job_cannot_clear_new_timer(self):
        self.api.enqueue.side_effect = ConnectionError("broker unavailable")
        wakeup._schedule(10)
        first = self.api.enqueue.call_args.kwargs
        first.pop("queue")
        self.api.enqueue.side_effect = None
        wakeup._schedule(11)
        self.assertEqual(self.api.enqueue.call_count, 2)
        with patch.object(scheduler, "run_auto_merge_scheduler") as sweep:
            wakeup.run(**first)
            sweep.assert_not_called()
            wakeup._schedule(11)
            self.assertEqual(self.api.enqueue.call_count, 2)
