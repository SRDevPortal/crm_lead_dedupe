"""MariaDB merge indexes. Explicit bench operation, never run from a lead request."""
import frappe


INDEXES = {
    "CRM Lead": {
        "idx_dedupe_duplicate_of": ("sr_duplicate_of",),
    },
    "CRM Notification": {
        "idx_dedupe_notification_ref": ("reference_doctype", "reference_name"),
        "idx_dedupe_notification_type": ("notification_type_doctype", "notification_type_doc"),
    },
    "CRM Lead Auto Merge Log": {
        "idx_dedupe_master_lead": ("master_lead",),
    },
}


def _covered(indexes, fields):
    # Each predicate is equality, so either order works for the first N columns.
    return any(set(cols[:len(fields)]) == set(fields) for cols in indexes.values())


def _inspect(table, specs):
    columns = {row[0] for row in frappe.db.sql(f"SHOW COLUMNS FROM `{table}`")}
    indexes = {}
    names = set()
    for row in frappe.db.sql(f"SHOW INDEX FROM `{table}`", as_dict=True):
        names.add(row.Key_name.lower())
        if row.Index_type == "BTREE" and row.get("Ignored") != "YES":
            indexes.setdefault(row.Key_name, {})[row.Seq_in_index] = (
                row.Column_name if row.Sub_part is None else None
            )
    ordered = {key: [cols[i] for i in sorted(cols)] for key, cols in indexes.items()}
    status = {}
    for name, fields in specs.items():
        if not columns.issuperset(fields):
            status[name] = "missing_columns"
        elif _covered(ordered, fields):
            status[name] = "covered"
        elif name.lower() in names:
            status[name] = "name_conflict"
        else:
            status[name] = "missing"
    return status


def review(apply=False):
    """Inspect by default. Pass Python boolean True to build missing indexes online."""
    if frappe.db.db_type != "mariadb":
        raise ValueError("Merge index review requires MariaDB")
    if type(apply) is not bool:
        raise ValueError("apply must be a boolean")
    result = {}
    for doctype, specs in INDEXES.items():
        table = "tab" + doctype
        if not frappe.db.table_exists(doctype):
            result[doctype] = "missing_table"
            continue
        status = _inspect(table, specs)
        result[doctype] = status
        missing = [name for name in specs if status[name] == "missing"]
        if not apply or not missing:
            continue

        # Only identifiers from INDEXES. Combine both notification indexes in one ALTER.
        additions = ", ".join(
            f"ADD INDEX `{name}` ({', '.join(specs[name])})" for name in missing
        )
        frappe.db.commit()
        frappe.db.sql(
            f"ALTER TABLE `{table}` WAIT 5 {additions}, ALGORITHM=INPLACE, LOCK=NONE"
        )
        verified = _inspect(table, specs)
        for name in missing:
            if verified[name] != "covered":
                raise RuntimeError(f"Index verification failed for {name}")
            status[name] = "added"
    return result
