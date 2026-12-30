import logging
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock, patch

import frappe
from filelock import Timeout
from frappe.utils import synchronization

from crm_lead_dedupe import scheduler
from crm_lead_dedupe.setup import merge_indexes


class MergePerformanceTests(TestCase):
    def test_existing_frappe_lock_is_respected_without_error_log(self):
        with TemporaryDirectory() as folder, patch.object(frappe, "log_error") as errors:
            site_path = Path(folder).joinpath
            with patch.object(frappe, "get_site_path", site_path), patch.object(
                synchronization, "get_site_path", site_path
            ):
                with synchronization.filelock("test", timeout=0):
                    with self.assertRaises(scheduler.LockTimeoutError):
                        with scheduler.filelock("test", timeout=0):
                            self.fail("overlap")
                errors.assert_not_called()
                with self.assertRaises(Timeout):
                    with scheduler.filelock("test", timeout=0):
                        raise Timeout("unrelated")
                with synchronization.filelock("test", timeout=0):
                    pass

    def test_slow_merge_logs_durations_only(self):
        with ExitStack() as stack:
            stack.enter_context(patch.object(frappe, "db", MagicMock()))
            stack.enter_context(patch.object(scheduler.reconciliation, "set_value"))
            for name in ("relink_crm_lead_conversations", "merge_lead_records", "_write_merge_log"):
                stack.enter_context(patch.object(scheduler, name))
            factory = stack.enter_context(patch.object(scheduler, "get_logger"))
            logger = factory.return_value
            stack.enter_context(patch.object(scheduler, "monotonic", side_effect=[0, 1, 4, 5]))
            self.assertTrue(scheduler._merge_duplicate("original", "copy", "mobile"))
            factory.assert_called_once_with("crm_lead_dedupe_timing", stream_only=False)
            logger.setLevel.assert_called_once_with(logging.WARNING)
            logger.warning.assert_called_once_with(
                "slow_merge relink_ms=%d merge_records_ms=%d metadata_log_ms=%d",
                1000, 3000, 1000,
            )

    def test_error_threshold_and_file_failure(self):
        logger = logging.Logger("isolated", logging.ERROR)
        with patch.object(scheduler, "get_logger", return_value=logger):
            with patch.object(logger, "handle") as handle:
                scheduler._log_timing("slow_merge test_ms=%d", 2.125)
                self.assertEqual(handle.call_args.args[0].getMessage(), "slow_merge test_ms=2125")
        with patch.object(scheduler, "get_logger", side_effect=OSError("unwritable")):
            scheduler._log_timing("slow_merge test_ms=%d", 3)

    def test_review_is_read_only_and_checks_leading_columns(self):
        db = MagicMock(db_type="mariadb")
        db.table_exists.side_effect = lambda t: t == "CRM Notification"
        specs = merge_indexes.INDEXES["CRM Notification"]
        ref, other = specs
        columns = [(field,) for fields in specs.values() for field in fields]
        rows = [
            frappe._dict(Key_name=name, Index_type="BTREE", Seq_in_index=i, Column_name=field)
            for name, fields in [
                ("alternative", [*reversed(specs[ref]), "creation"]),
                ("wrong_order", ["creation", *specs[other]]),
            ]
            for i, field in enumerate(fields, 1)
        ]
        db.sql.side_effect = [columns, rows]
        with patch.object(frappe, "db", db):
            self.assertEqual(merge_indexes.review()["CRM Notification"],
                             {ref: "covered", other: "missing"})
            with self.assertRaises(ValueError):
                merge_indexes.review("false")
        db.commit.assert_not_called()
        self.assertEqual(db.sql.call_count, 2)
