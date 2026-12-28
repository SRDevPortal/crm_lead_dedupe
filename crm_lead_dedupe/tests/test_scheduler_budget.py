from contextlib import ExitStack, nullcontext
from unittest import TestCase
from unittest.mock import MagicMock, patch

import frappe
from crm_lead_dedupe import scheduler as worker


class SchedulerBudgetTests(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.clock = stack.enter_context(patch.object(worker, "monotonic", return_value=0))
        self.db = stack.enter_context(patch.object(frappe, "db", MagicMock()))
        stack.enter_context(patch.object(frappe, "conf", frappe._dict()))
        for name, value in (("filelock", nullcontext()), ("_has_required_columns", True),
                            ("is_enabled", True), ("log_operation", None), ("_setting_int", 100),
                            ("_pending_mobile_groups", [frappe._dict(sr_mobile_norm=n) for n in ("A", "B")]),
                            ("process_mobile_group", 1)):
            setattr(self, name, stack.enter_context(patch.object(worker, name, return_value=value)))

    def test_held_lock_skips_metadata_and_groups(self):
        self.filelock.side_effect = worker.LockTimeoutError("busy")
        with patch.object(worker, "_refresh_waiting_metadata") as refresh:
            self.assertEqual(worker.run_auto_merge_scheduler()["skipped"], "already_running")
            refresh.assert_not_called()
        self._pending_mobile_groups.assert_not_called()

    def test_yield_before_next_group(self):
        def process(*args, **kw):
            self.clock.return_value = 31
            return 1
        self.process_mobile_group.side_effect = process
        with patch.object(worker, "_refresh_waiting_metadata", return_value=2) as refresh:
            result = worker.run_auto_merge_scheduler()
            refresh.assert_called_once_with(100, deadline=10)
        self.assertTrue(result["budget_reached"])
        self.assertEqual(result["processed_groups"], 1)
        self.assertEqual(result["merged"], 1)
        self.db.commit.assert_called_once()
        self.process_mobile_group.assert_called_once_with("A", 100, 100, None, allow_merge=True)

    def test_slow_scan_skips_group_fetch(self):
        self.clock.side_effect = [0, 32, 32]
        with patch.object(worker, "_refresh_waiting_metadata", return_value=0):
            self.assertTrue(worker.run_auto_merge_scheduler()["budget_reached"])
        self._pending_mobile_groups.assert_not_called()

    def test_setting_reads_constant_per_scan_and_metadata_deadline(self):
        rows = [frappe._dict(name=str(i), source="Web") for i in range(101)]
        self.clock.side_effect = [0] * 100 + [10]
        with patch.object(frappe, "get_all", return_value=rows), patch.object(worker, "now_datetime"), \
             patch.object(worker, "get_setting", side_effect=lambda k: int(k.endswith("source"))) as read:
            self.assertEqual(worker._refresh_waiting_metadata(101, deadline=10), 100)
        self.assertEqual(read.call_count, 3)
        self.assertEqual(self.db.set_value.call_count, 100)
        self.assertEqual(self.db.set_value.call_args.args[2]["sr_dedupe_stage"], "Pending")

    def test_normal_run_preserves_merge_cap(self):
        with patch.object(worker, "_refresh_waiting_metadata", return_value=0):
            result = worker.run_auto_merge_scheduler()
        self.assertEqual(result["merged"], 2)
        self.assertFalse(result["budget_reached"])
        self.assertEqual(self.process_mobile_group.call_args.args[1], 99)
