import sqlite3
from unittest import TestCase
from unittest.mock import MagicMock, patch

import frappe
from frappe.model.rename_doc import update_assignments

from crm_lead_dedupe.leads import dup_utils


class MergeAssignmentTests(TestCase):
    def setUp(self):
        guard = patch.object(dup_utils, "_needs_search_rebuild", return_value=False)
        self.addCleanup(guard.stop)
        guard.start()
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.execute("CREATE TABLE `tabCRM Lead` (name TEXT PRIMARY KEY, _assign TEXT)")
        self.conn.executemany("INSERT INTO `tabCRM Lead` VALUES (?, ?)", [
            ("master", '["existing"]'), ("duplicate", ""), ("other", ""),
        ])
        self.conn.commit()

    def sql(self, query, values):
        return self.conn.execute(query.replace("%s", "?"), values)

    def set_value(self, doctype, name, field, value):
        self.assertEqual((doctype, field), ("CRM Lead", "_assign"))
        self.sql("UPDATE `tabCRM Lead` SET _assign=%s WHERE name=%s", (value, name))

    def get_value(self, doctype, name, field):
        self.assertEqual((doctype, field), ("CRM Lead", "_assign"))
        return self.sql("SELECT _assign FROM `tabCRM Lead` WHERE name=%s", (name,)).fetchone()[0]

    def test_blank_duplicate_parses_and_existing_assignments_survive(self):
        with patch.object(frappe, "db", self), patch.object(dup_utils, "rename_doc") as rename:
            rename.side_effect = lambda dt, old, new, **kwargs: update_assignments(old, new, dt)
            dup_utils.merge_lead_records("master", "duplicate")
            rename.assert_called_once_with("CRM Lead", "duplicate", "master",
                                           force=True, merge=True, ignore_permissions=True, rebuild_search=False)
        self.assertEqual(frappe.parse_json(self.get_value("CRM Lead", "master", "_assign")), ["existing"])
        self.assertEqual(self.get_value("CRM Lead", "duplicate", "_assign"), "[]")
        self.assertEqual(self.get_value("CRM Lead", "other", "_assign"), "")

    def test_blank_master_is_repaired_in_same_transaction(self):
        self.conn.execute("UPDATE `tabCRM Lead` SET _assign = '  ' WHERE name='master'")
        self.conn.commit()
        with patch.object(frappe, "db", self), patch.object(dup_utils, "rename_doc", side_effect=ValueError):
            with self.assertRaises(ValueError):
                dup_utils.merge_lead_records("master", "duplicate")
            self.assertEqual(self.get_value("CRM Lead", "master", "_assign"), "[]")
            self.conn.rollback()
            self.assertEqual(self.get_value("CRM Lead", "master", "_assign"), "  ")
            self.assertEqual(self.get_value("CRM Lead", "duplicate", "_assign"), "")


class SearchRebuildTests(TestCase):
    def test_searchable_parent_or_child_keeps_rebuild(self):
        parent, child = MagicMock(), MagicMock()
        parent.get_table_fields.return_value = [frappe._dict(options="Child")]
        parent.get_global_search_fields.return_value = []
        child.get_global_search_fields.return_value = []
        with patch.object(frappe, "conf", frappe._dict()), patch.object(
            frappe, "get_meta", side_effect={"CRM Lead": parent, "Child": child}.__getitem__
        ):
            self.assertFalse(dup_utils._needs_search_rebuild())
            child.get_global_search_fields.return_value = ["field"]
            self.assertTrue(dup_utils._needs_search_rebuild())
            child.get_global_search_fields.return_value = []
            parent.get_global_search_fields.return_value = ["field"]
            self.assertTrue(dup_utils._needs_search_rebuild())
            frappe.conf.disable_global_search = 1
            self.assertFalse(dup_utils._needs_search_rebuild())
