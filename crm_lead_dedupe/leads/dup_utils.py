import re
from frappe.model.rename_doc import rename_doc
import frappe
from crm_lead_dedupe import reconciliation
from frappe.utils import cint, now_datetime
from crm_lead_dedupe.logging import log_operation
from crm_lead_dedupe.settings import get_setting, is_enabled


DT = "CRM Lead"
DUPLICATE_OF_FIELD = "sr_duplicate_of_name"
LEGACY_DUPLICATE_OF_FIELD = "sr_duplicate_of"
DUPLICATE_THRESHOLD = 80.0
OPTIONAL_CANDIDATE_FIELDS = ("sr_lead_pipeline", "sr_lead_platform", "source")
GROUP_STATE_FIELDS = (
    "converted",
    "sr_is_archived",
    "lead_owner",
    "_assign",
    "sr_dup_unseen_hit",
    "sr_dup_unseen_hit_on",
)
DEFAULT_BLOCKED_MOBILES = {
    "0000000000",
    "1111111111",
    "2222222222",
    "3333333333",
    "4444444444",
    "5555555555",
    "6666666666",
    "7777777777",
    "8888888888",
    "9999999999",
    "1234567890",
}


def norm_mobile(raw: str | None) -> str:
    """Normalize to last 10 digits (India-style)."""
    if not raw:
        return ""
    digits = re.sub(r"\D", "", raw)
    return digits[-10:] if len(digits) >= 10 else digits


def is_valid_auto_merge_mobile(mobile_norm: str | None, blocked_mobiles=None) -> bool:
    """Only exact 10-digit, non-dummy mobile keys are safe for automatic merge."""
    mobile_norm = (mobile_norm or "").strip()
    blocked = set(blocked_mobiles or DEFAULT_BLOCKED_MOBILES)
    if len(mobile_norm) != 10 or not mobile_norm.isdigit():
        return False
    if mobile_norm in blocked:
        return False
    if len(set(mobile_norm)) == 1:
        return False
    return True


def _has_column(fieldname: str) -> bool:
    try:
        return frappe.db.has_column(DT, fieldname)
    except Exception:
        return False


def pipeline_scope_enabled() -> bool:
    return bool(get_setting("crm_lead_dedupe_match_by_pipeline_enabled")) and _has_column("sr_lead_pipeline")


def newest_primary_enabled() -> bool:
    return bool(get_setting("crm_lead_dedupe_newest_primary_enabled"))


def oldest_primary_enabled() -> bool:
    return bool(get_setting("crm_lead_dedupe_oldest_primary_enabled"))


def merge_statuses() -> set[str]:
    try:
        if frappe.db.exists("DocType", "CRM Lead Dedupe Merge Status"):
            rows = frappe.get_all(
                "CRM Lead Dedupe Merge Status",
                filters={
                    "parent": "CRM Lead Dedupe Settings",
                    "parenttype": "CRM Lead Dedupe Settings",
                    "parentfield": "crm_lead_dedupe_merge_statuses",
                },
                pluck="crm_lead_status",
                order_by="idx asc",
            )
            return {str(status).strip() for status in rows if str(status).strip()}
    except Exception:
        pass

    value = get_setting("crm_lead_dedupe_merge_statuses") or ""
    if isinstance(value, list) and value and hasattr(value[0], "get"):
        return {
            str(row.get("crm_lead_status") or row.get("status") or "").strip()
            for row in value
            if str(row.get("crm_lead_status") or row.get("status") or "").strip()
        }
    if isinstance(value, str):
        parts = re.split(r"[\n,]+", value)
    elif isinstance(value, (list, tuple, set)):
        parts = value
    else:
        parts = []
    return {str(status).strip() for status in parts if str(status).strip()}


def incoming_call_treat_as_new_statuses() -> set[str]:
    """Return only explicitly configured incoming-call statuses, independent of merge rules."""
    rows = frappe.get_all(
        "CRM Lead Dedupe Merge Status",
        filters={
            "parent": "CRM Lead Dedupe Settings",
            "parenttype": "CRM Lead Dedupe Settings",
            "parentfield": "incoming_call_treat_as_new_statuses",
        },
        pluck="crm_lead_status",
        order_by="idx asc",
    )
    return {str(status).strip() for status in rows if status and str(status).strip()}


def is_merge_status_allowed(row) -> bool:
    statuses = merge_statuses()
    if not statuses:
        return True
    return (_value(row, "status") or "").strip() in statuses


def _lead_fields(extra: list[str] | None = None) -> list[str]:
    fields = ["name", "lead_name", "mobile_no", "status", "creation"]
    for fieldname in OPTIONAL_CANDIDATE_FIELDS:
        if _has_column(fieldname):
            fields.append(fieldname)
    for fieldname in extra or []:
        if fieldname not in fields and _has_column(fieldname):
            fields.append(fieldname)
    return fields


def duplicate_filters(mobile_norm: str, pipeline: str | None = None) -> dict:
    filters = {"sr_mobile_norm": mobile_norm}
    if pipeline_scope_enabled():
        filters["sr_lead_pipeline"] = pipeline or ["in", ["", None]]
    return filters


def find_dup_candidates(
    mobile_norm: str,
    exclude_name: str | None = None,
    limit: int = 50,
    pipeline: str | None = None,
):
    """Return possible duplicate rows, newest first."""
    if not mobile_norm:
        return []
    rows = frappe.get_all(
        DT,
        filters=duplicate_filters(mobile_norm, pipeline),
        fields=_lead_fields(),
        order_by="creation desc",
        limit=limit,
    )
    if exclude_name:
        rows = [r for r in rows if r["name"] != exclude_name]
    return rows


def _value(row, fieldname: str):
    if hasattr(row, "get"):
        return row.get(fieldname)
    return getattr(row, fieldname, None)


def score_duplicate(doc, cand) -> float:
    """Score duplicate confidence by normalized mobile only."""
    doc_mobile = _value(doc, "sr_mobile_norm") or norm_mobile(_value(doc, "mobile_no"))
    cand_mobile = _value(cand, "sr_mobile_norm") or norm_mobile(_value(cand, "mobile_no"))
    if not doc_mobile or doc_mobile != cand_mobile:
        return 0.0
    return 100.0


def is_duplicate_match(doc, cand, threshold: float = DUPLICATE_THRESHOLD) -> bool:
    return score_duplicate(doc, cand) >= threshold


def is_active_lead_row(row) -> bool:
    return not cint(_value(row, "converted")) and not cint(_value(row, "sr_is_archived"))


def has_working_assignment(row) -> bool:
    if _value(row, "lead_owner"):
        return True

    assigned = _value(row, "_assign")
    if not assigned:
        return False
    if isinstance(assigned, list):
        return bool(assigned)

    try:
        assigned = frappe.parse_json(assigned)
    except Exception:
        assigned = str(assigned).strip()

    if isinstance(assigned, list):
        return bool(assigned)
    return bool(assigned and assigned != "[]")


def select_primary_row(rows):
    """
    Primary selection rules:
    1. When newest-primary is enabled, newest active lead wins.
    2. Otherwise, active assigned working lead wins. If many exist, keep the oldest one.
    3. If no active assigned lead exists, newest active lead wins.
    4. Converted/archived rows do not win while any active row exists.
    5. If every row is inactive, fall back to newest row for linkage only.
    """
    if not rows:
        return None

    eligible_rows = [row for row in rows if is_merge_status_allowed(row)]
    active_rows = [row for row in eligible_rows if is_active_lead_row(row)]
    if oldest_primary_enabled() and active_rows:
        return sorted(active_rows, key=lambda row: _value(row, "creation") or "")[0]
    if newest_primary_enabled() and active_rows:
        return active_rows[0]

    assigned_rows = [row for row in active_rows if has_working_assignment(row)]
    if assigned_rows:
        return sorted(assigned_rows, key=lambda row: _value(row, "creation") or "")[0]
    if active_rows:
        return active_rows[0]
    return eligible_rows[0] if eligible_rows else None


def select_owner_source_row(rows):
    """Return the working lead whose owner/assignment should survive a merge."""
    if not rows:
        return None

    eligible_rows = [row for row in rows if is_merge_status_allowed(row)]
    active_rows = [row for row in eligible_rows if is_active_lead_row(row)]
    if oldest_primary_enabled() and active_rows:
        return sorted(active_rows, key=lambda row: _value(row, "creation") or "")[0]

    assigned_rows = [row for row in active_rows if has_working_assignment(row)]
    if assigned_rows:
        return sorted(assigned_rows, key=lambda row: _value(row, "creation") or "")[0]
    if active_rows:
        return active_rows[0]
    return eligible_rows[0] if eligible_rows else None


def get_primary_lead_name_for_mobile(mobile_norm: str, pipeline: str | None = None) -> str | None:
    """Return the active primary CRM Lead name for a normalized mobile group."""
    if not mobile_norm:
        return None

    rows = frappe.get_all(
        DT,
        filters=duplicate_filters(mobile_norm, pipeline),
        fields=_lead_fields(["sr_mobile_norm", *GROUP_STATE_FIELDS]),
        order_by="creation desc",
    )
    primary = select_primary_row(rows)
    return primary.get("name") if primary else None


def get_primary_lead_name_for_lead(lead_name: str) -> str | None:
    """Resolve any CRM Lead name to its current duplicate-group primary."""
    if not lead_name or not frappe.db.exists(DT, lead_name):
        return None

    row = frappe.db.get_value(
        DT,
        lead_name,
        _lead_fields(["sr_mobile_norm", *GROUP_STATE_FIELDS]),
        as_dict=True,
    )
    if not row:
        return None

    mobile_norm = row.get("sr_mobile_norm") or norm_mobile(row.get("mobile_no"))
    if not mobile_norm:
        return lead_name

    return get_primary_lead_name_for_mobile(mobile_norm, row.get("sr_lead_pipeline")) or lead_name


def _candidate_json(candidates) -> str | None:
    if not candidates:
        return None
    try:
        return frappe.as_json(candidates[:5])
    except Exception:
        return None


def _bulk_update(doc_updates: dict[str, dict]):
    if not doc_updates:
        return
    # A deadlock or failed outbox signal must abort the original transaction.
    # Retrying individual rows here could hide a rollback of earlier group work.
    reconciliation.bulk_update(DT, doc_updates, update_modified=False)


def _duplicate_link_values(value: str | None = None) -> dict:
    values = {DUPLICATE_OF_FIELD: value}
    if _has_column(LEGACY_DUPLICATE_OF_FIELD):
        values[LEGACY_DUPLICATE_OF_FIELD] = None
    return values


def sync_duplicate_group(
    mobile_norm: str,
    pipeline: str | None = None,
    mark_unseen_for_primary: bool = False,
):
    """Recompute archive, duplicate flags, and hit counts for a duplicate group."""
    if not mobile_norm:
        log_operation("sync_duplicate_group.skipped", reason="missing_mobile_norm", pipeline=pipeline)
        return

    log_operation(
        "sync_duplicate_group.start",
        mobile_norm=mobile_norm,
        pipeline=pipeline,
        mark_unseen_for_primary=mark_unseen_for_primary,
    )
    archive_enabled = is_enabled("archive")
    hit_count_enabled = is_enabled("hit_count")
    rows = frappe.get_all(
        DT,
        filters=duplicate_filters(mobile_norm, pipeline),
        fields=_lead_fields(["sr_mobile_norm", *GROUP_STATE_FIELDS]),
        order_by="creation desc",
    )
    if not rows:
        log_operation("sync_duplicate_group.done", mobile_norm=mobile_norm, pipeline=pipeline, row_count=0)
        return

    updates = {}
    relink_to_primary = []

    has_unseen_flag = _has_column("sr_dup_unseen_hit")
    has_unseen_on = _has_column("sr_dup_unseen_hit_on")
    primary = select_primary_row(rows)
    if not primary:
        updates = {}
        for row in rows:
            values = {
                "sr_is_duplicate": 0,
                **_duplicate_link_values(),
                "sr_duplicate_score": 0,
            }
            if archive_enabled:
                values["sr_is_archived"] = 0
            if hit_count_enabled:
                values.update({
                    "sr_dup_hit_count": 0,
                    "sr_dup_candidates_json": None,
                })
            if hit_count_enabled and has_unseen_flag:
                values["sr_dup_unseen_hit"] = 0
                if has_unseen_on:
                    values["sr_dup_unseen_hit_on"] = None
            updates[row["name"]] = values

        _bulk_update(updates)
        log_operation(
            "sync_duplicate_group.no_eligible_rows",
            mobile_norm=mobile_norm,
            pipeline=pipeline,
            row_count=len(rows),
        )
        return

    primary_name = primary["name"]
    primary_is_active = is_active_lead_row(primary)

    for row in rows:
        if not is_merge_status_allowed(row):
            values = {
                "sr_is_duplicate": 0,
                **_duplicate_link_values(),
                "sr_duplicate_score": 0,
            }
            if archive_enabled:
                values["sr_is_archived"] = 0
            if hit_count_enabled:
                values.update({
                    "sr_dup_hit_count": 0,
                    "sr_dup_candidates_json": None,
                })
            if hit_count_enabled and has_unseen_flag:
                values["sr_dup_unseen_hit"] = 0
                if has_unseen_on:
                    values["sr_dup_unseen_hit_on"] = None
            updates[row["name"]] = values
            continue

        candidates = [
            r for r in rows
            if r["name"] != row["name"] and is_merge_status_allowed(r) and is_duplicate_match(row, r)
        ]
        values = {}
        if hit_count_enabled:
            values.update({
                "sr_dup_hit_count": len(candidates),
                "sr_dup_candidates_json": _candidate_json(candidates),
            })

        if row["name"] == primary_name:
            values.update({
                "sr_is_duplicate": 0,
                **_duplicate_link_values(),
                "sr_duplicate_score": 0,
            })
            if archive_enabled:
                values["sr_is_archived"] = 0 if primary_is_active else cint(row.get("sr_is_archived"))
            if hit_count_enabled and has_unseen_flag:
                if not candidates:
                    values["sr_dup_unseen_hit"] = 0
                    if has_unseen_on:
                        values["sr_dup_unseen_hit_on"] = None
                elif mark_unseen_for_primary:
                    values["sr_dup_unseen_hit"] = 1
                    if has_unseen_on:
                        values["sr_dup_unseen_hit_on"] = now_datetime()
        else:
            score = score_duplicate(row, primary)
            matched = score >= DUPLICATE_THRESHOLD
            if matched:
                relink_to_primary.append(row["name"])
            values.update({
                "sr_is_duplicate": 1 if matched else 0,
                **_duplicate_link_values(primary_name if matched else None),
                "sr_duplicate_score": score,
            })
            if archive_enabled:
                values["sr_is_archived"] = 1 if matched else 0
            if hit_count_enabled and has_unseen_flag:
                values["sr_dup_unseen_hit"] = 0
                if has_unseen_on:
                    values["sr_dup_unseen_hit_on"] = None

        updates[row["name"]] = values

    _bulk_update(updates)
    log_operation(
        "sync_duplicate_group.updated",
        mobile_norm=mobile_norm,
        pipeline=pipeline,
        row_count=len(rows),
        primary=primary_name,
        relink_count=len(relink_to_primary),
        archive_enabled=archive_enabled,
        hit_count_enabled=hit_count_enabled,
    )
    if relink_to_primary:
        try:
            from crm_lead_dedupe.integrations.wa_chat_hub import relink_crm_lead_conversations

            relink_crm_lead_conversations(primary_name, relink_to_primary)
            log_operation(
                "sync_duplicate_group.relinked_chat",
                mobile_norm=mobile_norm,
                primary=primary_name,
                relink_count=len(relink_to_primary),
            )
        except Exception:
            frappe.log_error(frappe.get_traceback(), "WA Chat Hub Lead Relink Failed")
            log_operation(
                "sync_duplicate_group.relink_chat_failed",
                mobile_norm=mobile_norm,
                primary=primary_name,
                relink_count=len(relink_to_primary),
            )


def recompute_hit_counts(mobile_norm: str):
    """
    Recalculate sr_dup_hit_count for *every* lead in the mobile group.
    """
    if not is_enabled("hit_count"):
        log_operation("recompute_hit_counts.skipped", mobile_norm=mobile_norm, reason="hit_count_disabled")
        return

    if not mobile_norm:
        return

    names = frappe.get_all(
        DT,
        filters={"sr_mobile_norm": mobile_norm},
        pluck="name",
        order_by="creation desc",
    )

    updates = {}
    for name in names:
        row = frappe.db.get_value(DT, name, _lead_fields(["sr_mobile_norm"]), as_dict=True)
        if not row:
            continue
        cands = [
            cand for cand in find_dup_candidates(mobile_norm, exclude_name=name)
            if score_duplicate(row, cand) >= DUPLICATE_THRESHOLD
        ]
        updates[name] = {"sr_dup_hit_count": len(cands)}

    _bulk_update(updates)


def _needs_search_rebuild():
    """Frappe otherwise queues a full Lead scan even with no searchable content."""
    if frappe.conf.get("disable_global_search"):
        return False
    meta = frappe.get_meta(DT)
    if meta.get_global_search_fields():
        return True
    return any(
        frappe.get_meta(child.options).get_global_search_fields()
        for child in meta.get_table_fields()
    )


def merge_lead_records(primary: str, duplicate: str):
    """Called only after eligibility and permission checks in the merge paths."""
    # Clearing a ToDo can leave an empty string, which update_assignments
    # parses as JSON. Repair only blanks in this transaction, never a list.
    frappe.db.sql(
        """UPDATE `tabCRM Lead` SET _assign = '[]'
           WHERE name IN (%s, %s) AND TRIM(_assign) = ''""",
        (primary, duplicate),
    )
    return rename_doc(
        DT, duplicate, primary, force=True, merge=True, ignore_permissions=True,
        rebuild_search=_needs_search_rebuild(),
    )
