from unittest import TestCase
from unittest.mock import patch

import frappe
from frappe.utils import CallbackManager

from crm_lead_dedupe import scheduler


class TestPrimaryReady(TestCase):
    def finalize(self, api):
        api.db.after_commit = CallbackManager()
        api.get_hooks.return_value = ["consumer"]
        api.get_all.return_value = [
            frappe._dict({"name": name, "sr_assignment_stage": "Waiting for Dedupe", **values})
            for name, values in [
                ("ready", {}),
                ("owned", {"lead_owner": "agent"}),
                ("duplicate", {"sr_is_duplicate": 1}),
                ("linked", {"sr_duplicate_of_name": "ready"}),
                ("archived", {"sr_is_archived": 1}),
                ("failed", {"sr_dedupe_stage": "Failed"}),
                ("cancelled", {"sr_assignment_stage": "Cancelled"}),
            ]
        ]
        with (
            patch.object(scheduler, "duplicate_filters", return_value={}),
            patch.object(scheduler.reconciliation, "bulk_update"),
        ):
            scheduler._finalize_group_state("test", None)
        api.get_attr.assert_not_called()

    @patch.object(scheduler, "frappe")
    def test_only_unowned_primary_notified_after_commit(self, api):
        self.finalize(api)
        api.db.after_commit.run()
        api.get_attr.assert_called_once_with("consumer")
        api.get_attr.return_value.assert_called_once_with(["ready"])

    @patch.object(scheduler, "frappe")
    def test_rollback_discards_notification(self, api):
        self.finalize(api)
        api.db.after_commit.reset()
        api.db.after_commit.run()
        api.get_attr.assert_not_called()

    @patch.object(scheduler, "frappe")
    def test_failed_notification_does_not_abort_committed_merge(self, api):
        self.finalize(api)
        api.get_attr.return_value.side_effect = ConnectionError("queue unavailable")
        api.db.after_commit.run()
        api.logger.return_value.exception.assert_called_once()
