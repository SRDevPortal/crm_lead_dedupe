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


class LinkPlanTests(TestCase):
    def test_explicit_selection_required(self):
        with patch.object(merge_indexes, "_review") as review:
            for selection in ([], True, "Customer", ["Customer", "Other"]):
                with self.assertRaises(ValueError):
                    merge_indexes.review_links(apply_to=selection)
            with self.assertRaises(ValueError):
                merge_indexes.review_links(measure=True, apply_to=["Customer"])
            review.assert_not_called()
            review.return_value = {"Customer": "missing_table"}
            merge_indexes.review_links(apply_to=["Customer"])
            review.assert_called_once_with({"Customer": merge_indexes.LINK_INDEXES["Customer"]}, True)

    def test_default_explains_only_and_skips_optional_columns(self):
        db = MagicMock()
        db.sql.return_value = [frappe._dict(type="ALL", rows="100", key=None)]
        status = {name: "missing_table" for name in merge_indexes.LINK_INDEXES}
        status["Customer"] = {"idx_dedupe_capi_lead": "missing_columns"}
        status["GL Entry"] = {"idx_dedupe_against_type": "missing"}
        with patch.object(frappe, "db", db), patch.object(
            merge_indexes, "_review", return_value=status
        ) as review:
            result = merge_indexes.review_links()
            review.assert_called_once_with(merge_indexes.LINK_INDEXES, False)
            self.assertEqual(result["GL Entry"]["access"], "ALL")
            db.sql.assert_called_once_with(
                "EXPLAIN SELECT DISTINCT `against_voucher_type` FROM `tabGL Entry`", as_dict=True
            )


class MergeProfileTests(TestCase):
    def test_profile_reports_known_functions_and_restores_state_on_failure(self):
        import sys
        from frappe.model.rename_doc import update_link_field_values

        if sys.getprofile() is not None:
            self.skipTest("An external profiler is active")
        with patch.object(frappe, "conf", frappe._dict(crm_lead_dedupe_profile_merge=1)), patch.object(
            scheduler, "_log_timing"
        ) as timing:
            with self.assertRaisesRegex(ValueError, "test failure"):
                with scheduler._profile_merge():
                    update_link_field_values([], "private-old", "private-new", "CRM Lead")
                    raise ValueError("test failure")
            self.assertIsNone(sys.getprofile())
            timing.assert_called_once()
            self.assertGreater(timing.call_args.args[1], 0)
            self.assertNotIn("private", str(timing.call_args))

    def test_disabled_profile_does_not_log(self):
        with patch.object(frappe, "conf", frappe._dict()), patch.object(scheduler, "_log_timing") as timing:
            with scheduler._profile_merge():
                pass
            timing.assert_not_called()
