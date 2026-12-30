import logging
import sys
from contextlib import contextmanager
from time import monotonic

from filelock import FileLock, Timeout

import frappe
from crm_lead_dedupe import reconciliation
from frappe.utils import cint, get_datetime, now_datetime
from frappe.utils.file_lock import LockTimeoutError
from frappe.utils.logger import get_logger
from frappe.utils.synchronization import LOCKS_DIR

from crm_lead_dedupe.integrations.wa_chat_hub import relink_crm_lead_conversations
from crm_lead_dedupe.leads.dup_utils import (
    DT,
    DUPLICATE_OF_FIELD,
    GROUP_STATE_FIELDS,
    LEGACY_DUPLICATE_OF_FIELD,
    _lead_fields,
    duplicate_filters,
    is_merge_status_allowed,
    merge_lead_records,
    is_valid_auto_merge_mobile,
    newest_primary_enabled,
    oldest_primary_enabled,
    pipeline_scope_enabled,
    select_owner_source_row,
    select_primary_row,
    sync_duplicate_group,
)
from crm_lead_dedupe.logging import log_operation
from crm_lead_dedupe.leads.perm import require_dedupe_manager
from crm_lead_dedupe.privacy import browser_response
from crm_lead_dedupe.settings import get_setting, is_enabled


AUTO_MERGE_LOG_DOCTYPE = "CRM Lead Auto Merge Log"
GLOBAL_LOCK = "crm_lead_dedupe_scheduler"
MOBILE_LOCK_PREFIX = "crm_lead_dedupe_mobile_"
HISTORICAL_PROGRESS_KEY = "crm_lead_dedupe_historical_last_mobile_norm"
SCHEDULER_LAST_RUN_KEY = "crm_lead_dedupe_scheduler_last_run"


@contextmanager
def filelock(lock_name, *, timeout):
    """Share Frappe's site lock without reporting normal contention as an error."""
    lock = FileLock(frappe.get_site_path(LOCKS_DIR, lock_name + ".lock"))
    try:
        lock.acquire(timeout=timeout)
    except Timeout as exc:
        raise LockTimeoutError("Dedupe worker already running") from exc
    try:
        yield
    finally:
        lock.release()


def _setting_int(key: str, default: int, minimum: int = 1) -> int:
    try:
        value = cint(get_setting(key))
    except Exception:
        value = default
    return max(minimum, value or default)


def _blocked_mobiles() -> set[str]:
    value = get_setting("crm_lead_dedupe_blocked_mobiles") or ""
    if isinstance(value, str):
        return {line.strip() for line in value.splitlines() if line.strip()}
    if isinstance(value, (list, tuple, set)):
        return {str(item).strip() for item in value if str(item).strip()}
    return set()


def _has_required_columns() -> bool:
    required = (
        "sr_mobile_norm",
        "sr_dedupe_pending",
        "sr_dedupe_status",
        "sr_dedupe_stage",
        "sr_dedupe_result",
        "sr_dedupe_not_before",
    )
    return all(frappe.db.has_column(DT, fieldname) for fieldname in required)


def _pending_mobile_groups(limit: int) -> list[frappe._dict]:
    if pipeline_scope_enabled():
        rows = frappe.db.sql(
            f"""
            select sr_mobile_norm, sr_lead_pipeline, min(modified) as oldest_modified
            from `tab{DT}`
            where sr_dedupe_pending = 1
                and (sr_dedupe_stage = 'Pending' or (ifnull(sr_dedupe_stage, '') = '' and sr_dedupe_status = 'Pending'))
                and (sr_dedupe_not_before is null or sr_dedupe_not_before <= %(now)s)
                and ifnull(sr_mobile_norm, '') != ''
            group by sr_mobile_norm, sr_lead_pipeline
            order by oldest_modified asc
            limit %(limit)s
            """,
            {"limit": limit, "now": now_datetime()},
            as_dict=True,
        )
        return rows

    rows = frappe.db.sql(
        f"""
        select distinct sr_mobile_norm, null as sr_lead_pipeline
        from `tab{DT}`
        where sr_dedupe_pending = 1
            and (sr_dedupe_stage = 'Pending' or (ifnull(sr_dedupe_stage, '') = '' and sr_dedupe_status = 'Pending'))
            and (sr_dedupe_not_before is null or sr_dedupe_not_before <= %(now)s)
            and ifnull(sr_mobile_norm, '') != ''
        order by modified asc
        limit %(limit)s
        """,
        {"limit": limit, "now": now_datetime()},
        as_dict=True,
    )
    return rows


@frappe.whitelist(methods=["POST"])
@browser_response
def queue_historical_duplicate_groups(batch_size: int = 500, reset: bool = False):
    """Mark old duplicate mobile groups pending so the 5-minute scheduler can merge them safely."""
    require_dedupe_manager()
    if not is_enabled("scheduler") or not _has_required_columns():
        return {"queued_groups": 0, "done": True, "skipped": "disabled_or_missing_columns"}

    if reset:
        frappe.defaults.set_global_default(HISTORICAL_PROGRESS_KEY, "")

    batch_size = max(1, cint(batch_size) or 500)
    last_mobile_norm = frappe.defaults.get_global_default(HISTORICAL_PROGRESS_KEY) or ""
    blocked = _blocked_mobiles()
    if pipeline_scope_enabled():
        rows = frappe.db.sql(
            f"""
            select sr_mobile_norm, sr_lead_pipeline, count(*) as total
            from `tab{DT}`
            where ifnull(sr_mobile_norm, '') != ''
                and sr_mobile_norm > %(last_mobile_norm)s
            group by sr_mobile_norm, sr_lead_pipeline
            having count(*) > 1
            order by sr_mobile_norm asc
            limit %(batch_size)s
            """,
            {"last_mobile_norm": last_mobile_norm, "batch_size": batch_size},
            as_dict=True,
        )
    else:
        rows = frappe.db.sql(
            f"""
            select sr_mobile_norm, null as sr_lead_pipeline, count(*) as total
            from `tab{DT}`
            where ifnull(sr_mobile_norm, '') != ''
                and sr_mobile_norm > %(last_mobile_norm)s
            group by sr_mobile_norm
            having count(*) > 1
            order by sr_mobile_norm asc
            limit %(batch_size)s
            """,
            {"last_mobile_norm": last_mobile_norm, "batch_size": batch_size},
            as_dict=True,
        )

    if not rows:
        return {"queued_groups": 0, "last_mobile_norm": last_mobile_norm, "done": True}

    queued_groups = 0
    for row in rows:
        mobile_norm = row.sr_mobile_norm
        status = "Pending" if is_valid_auto_merge_mobile(mobile_norm, blocked) else "Skipped"
        pending = 1 if status == "Pending" else 0
        _set_group_status(
            mobile_norm,
            row.get("sr_lead_pipeline"),
            status,
            None if pending else "Unsafe or invalid mobile number",
            pending=pending,
        )
        queued_groups += pending

    last_mobile_norm = rows[-1].sr_mobile_norm
    frappe.defaults.set_global_default(HISTORICAL_PROGRESS_KEY, last_mobile_norm)
    frappe.db.commit()
    return {
        "queued_groups": queued_groups,
        "processed_groups": len(rows),
        "last_mobile_norm": last_mobile_norm,
        "done": len(rows) < batch_size,
    }


def _group_rows(mobile_norm: str, pipeline: str | None = None):
    return frappe.get_all(
        DT,
        filters=duplicate_filters(mobile_norm, pipeline),
        fields=_lead_fields(["sr_mobile_norm", *GROUP_STATE_FIELDS]),
        order_by="creation desc",
        limit_page_length=0,
    )


def _set_group_status(
    mobile_norm: str, pipeline: str | None, status: str, error: str | None = None,
    pending: int = 0, *, names: list[str] | None = None,
):
    values = {
        "sr_dedupe_pending": pending,
        "sr_dedupe_status": status,
        "sr_dedupe_checked_on": now_datetime(),
    }
    if frappe.db.has_column(DT, "sr_dedupe_error"):
        values["sr_dedupe_error"] = error
    if frappe.db.has_column(DT, "sr_dedupe_stage"):
        stage_result = {
            "Pending": ("Pending", None),
            "Processing": ("Processing", None),
            "Master": ("Completed", "Primary"),
            "Duplicate": ("Completed", "Duplicate"),
            "Skipped": ("Completed", "Skipped"),
            "Failed": ("Failed", None),
        }.get(status)
        if stage_result:
            values["sr_dedupe_stage"], values["sr_dedupe_result"] = stage_result
        if status == "Processing":
            values["sr_dedupe_started_at"] = now_datetime()
            values["sr_dedupe_completed_at"] = None
        elif status in {"Master", "Duplicate", "Skipped", "Failed"}:
            values["sr_dedupe_completed_at"] = now_datetime()
    if names is None:
        names = frappe.get_all(DT, filters=duplicate_filters(mobile_norm, pipeline), pluck="name", limit_page_length=0)
    if names:
        reconciliation.bulk_update(DT, {name: values for name in names}, update_modified=False)


def _refresh_waiting_metadata(limit: int, *, deadline: float) -> int:
    fields = ["name", "sr_dedupe_queued_at"]
    for fieldname in ("sr_lead_pipeline", "source"):
        if frappe.db.has_column(DT, fieldname):
            fields.append(fieldname)
    rows = frappe.get_all(
        DT,
        filters={"sr_dedupe_pending": 1, "sr_dedupe_stage": "Waiting for Metadata"},
        fields=fields,
        order_by="sr_dedupe_queued_at asc",
        limit_page_length=limit,
    )
    if not rows:
        return 0
    now = now_datetime()
    timeout = max(0, cint(get_setting("crm_lead_dedupe_metadata_wait_seconds")))
    # Read the site settings once for this scan, not twice per waiting lead.
    required = [
        (field, label)
        for field, label in (("sr_lead_pipeline", "pipeline"), ("source", "source"))
        if cint(get_setting("crm_lead_dedupe_require_" + label))
    ]
    changed = 0
    for row in rows:
        if monotonic() >= deadline:
            break
        missing = [label for field, label in required if not row.get(field)]
        if not missing:
            reconciliation.set_value(
                DT,
                row.name,
                {"sr_dedupe_stage": "Pending", "sr_dedupe_error": None},
                update_modified=False,
            )
            changed += 1
            continue
        queued_at = get_datetime(row.get("sr_dedupe_queued_at")) if row.get("sr_dedupe_queued_at") else now
        if timeout and (now - queued_at).total_seconds() < timeout:
            continue
        reconciliation.set_value(
            DT,
            row.name,
            {
                "sr_dedupe_pending": 0,
                "sr_dedupe_status": "Failed",
                "sr_dedupe_stage": "Failed",
                "sr_dedupe_result": None,
                "sr_dedupe_completed_at": now,
                "sr_dedupe_checked_on": now,
                "sr_dedupe_error": "Required metadata was not received: " + ", ".join(missing),
            },
            update_modified=False,
        )
        changed += 1
    return changed


def _finalize_group_state(mobile_norm: str, pipeline: str | None) -> None:
    fields = ["name", "sr_is_duplicate", "sr_is_archived", DUPLICATE_OF_FIELD, "sr_dedupe_stage"]
    consumers = frappe.get_hooks("crm_lead_dedupe_primary_ready")
    if consumers and frappe.db.has_column(DT, "sr_assignment_stage"):
        fields.extend(["sr_assignment_stage", "lead_owner"])
    rows = frappe.get_all(
        DT,
        filters=duplicate_filters(mobile_norm, pipeline),
        fields=fields,
        limit_page_length=0,
    )
    now = now_datetime()
    updates = {}
    for row in rows:
        if row.get("sr_dedupe_stage") == "Failed":
            continue
        duplicate = bool(cint(row.get("sr_is_duplicate")) or row.get(DUPLICATE_OF_FIELD))
        updates[row.name] = {
            "sr_dedupe_pending": 0,
            "sr_dedupe_status": "Duplicate" if duplicate else "Master",
            "sr_dedupe_stage": "Completed",
            "sr_dedupe_result": "Duplicate" if duplicate else "Primary",
            "sr_dedupe_checked_on": now,
            "sr_dedupe_completed_at": now,
            "sr_dedupe_error": None,
        }
    if updates:
        reconciliation.bulk_update(DT, updates, update_modified=False)
        # Only wake new leads that were actually waiting. A merge can also
        # finalize an existing owner, a cancelled lead or an archived record.
        waiting = [
            row.name for row in rows
            if row.get("sr_assignment_stage") == "Waiting for Dedupe"
            and not row.get("lead_owner") and not cint(row.get("sr_is_archived"))
            and updates.get(row.name, {}).get("sr_dedupe_result") == "Primary"
        ]
        if waiting and consumers:
            frappe.db.after_commit.add(lambda: _notify_primary_ready(consumers, waiting))


def _notify_primary_ready(consumers, names):
    for method in consumers:
        try:
            frappe.get_attr(method)(names)
        except Exception:
            # The merge is already committed. The normal due scan can recover.
            frappe.logger("crm_lead_dedupe").exception("Primary notification failed for %s", method)


def _write_merge_log(mobile_norm: str, master: str | None, duplicate: str | None, status: str, error: str | None = None):
    log_operation(
        "auto_merge.log",
        mobile_norm=mobile_norm,
        master=master,
        duplicate=duplicate,
        status=status,
        error=error,
    )
    if not frappe.db.exists("DocType", AUTO_MERGE_LOG_DOCTYPE):
        return
    try:
        frappe.get_doc(
            {
                "doctype": AUTO_MERGE_LOG_DOCTYPE,
                "mobile_norm": mobile_norm,
                "master_lead": master,
                "duplicate_lead": duplicate,
                "status": status,
                "error": error,
            }
        ).insert(ignore_permissions=True)
    except Exception:
        frappe.log_error(frappe.get_traceback(), "CRM Lead Auto Merge Log Failed")


def _owner_values_from_row(row) -> dict:
    values = {}
    if not row:
        return values

    if frappe.db.has_column(DT, "lead_owner"):
        values["lead_owner"] = row.get("lead_owner")

    assigned = row.get("_assign")
    if assigned:
        if isinstance(assigned, list):
            values["_assign"] = frappe.as_json(assigned)
        else:
            values["_assign"] = assigned
    elif row.get("lead_owner"):
        values["_assign"] = frappe.as_json([row.get("lead_owner")])
    else:
        values["_assign"] = "[]"

    return values


def _restore_owner_values(master: str, values: dict):
    if not values or not frappe.db.exists(DT, master):
        return

    reconciliation.set_value(DT, master, values, update_modified=False)


def _clear_master_assignment(master: str):
    """Clear the owner and assignment helpers after a newest-primary merge."""
    if "new_assignement_system" in frappe.get_installed_apps():
        from new_assignement_system.engine.service import clear_lead_assignment

        clear_lead_assignment(
            master,
            reason="CRM Lead retained as primary after duplicate merge",
            triggered_by="CRM Lead Dedupe",
        )
        return

    from frappe.desk.form.assign_to import clear

    clear(DT, master, ignore_permissions=True)
    values = {"lead_owner": None, "_assign": "[]"}
    if frappe.db.has_column(DT, "team"):
        values["team"] = None
    reconciliation.set_value(DT, master, values, update_modified=False)


def _refresh_master_creation_from_newest(master: str, rows):
    if not oldest_primary_enabled() or not rows or not frappe.db.exists(DT, master):
        return

    newest_creation = rows[0].get("creation")
    if not newest_creation:
        return

    frappe.db.sql(
        f"update `tab{DT}` set creation=%s where name=%s",
        (newest_creation, master),
    )


def _log_timing(message, *durations):
    """Keep timing warnings independent of Frappe's default ERROR threshold."""
    try:
        logger = get_logger("crm_lead_dedupe_timing", stream_only=False)
        logger.setLevel(logging.WARNING)
        logger.warning(message, *(round(seconds * 1000) for seconds in durations))
    except Exception:
        # Diagnostics must never roll back a successful merge.
        pass


@contextmanager
def _profile_merge():
    """Opt-in worker diagnostics. Emit only fixed function labels and durations."""
    if not cint(frappe.conf.get("crm_lead_dedupe_profile_merge")) or sys.getprofile() is not None:
        yield
        return

    import cProfile

    profiler = cProfile.Profile(builtins=False)
    profiler.enable()
    try:
        yield
    finally:
        profiler.disable()
        try:
            phases = {
                ("rename_doc.py", "update_link_field_values"): "links",
                ("rename_doc.py", "rename_dynamic_links"): "dynamic_links",
                ("dynamic_links.py", "fetch_distinct_link_doctypes"): "distinct",
                ("rename_doc.py", "update_user_settings"): "user_settings",
                ("delete_doc.py", "delete_doc"): "delete",
                ("__init__.py", "clear_cache"): "clear_cache",
                ("database.py", "sql"): "sql",
            }
            totals = dict.fromkeys(phases.values(), 0.0)
            for entry in profiler.getstats():
                code = entry.code
                if isinstance(code, str):
                    continue
                label = phases.get((code.co_filename.rsplit("/", 1)[-1], code.co_name))
                if label:
                    totals[label] += entry.totaltime
            _log_timing(
                "merge_profile " + " ".join(f"{label}_ms=%d" for label in totals),
                *totals.values(),
            )
        except Exception:
            # Profiling output is optional, including on a failed merge.
            pass


def _merge_duplicate(master: str, duplicate: str, mobile_norm: str):
    if not frappe.db.exists(DT, master) or not frappe.db.exists(DT, duplicate):
        _write_merge_log(mobile_norm, master, duplicate, "Skipped", "Master or duplicate no longer exists")
        return False

    started = monotonic()
    relink_crm_lead_conversations(master, [duplicate])
    relinked = monotonic()
    with _profile_merge():
        merge_lead_records(master, duplicate)
    merged = monotonic()

    values = {
        "sr_is_duplicate": 0,
        DUPLICATE_OF_FIELD: None,
        "sr_duplicate_score": 0,
        "sr_dedupe_pending": 0,
        "sr_dedupe_status": "Master",
        "sr_dedupe_checked_on": now_datetime(),
    }
    if frappe.db.has_column(DT, LEGACY_DUPLICATE_OF_FIELD):
        values[LEGACY_DUPLICATE_OF_FIELD] = None
    if frappe.db.has_column(DT, "sr_dedupe_error"):
        values["sr_dedupe_error"] = None
    reconciliation.set_value(DT, master, values, update_modified=False)
    _write_merge_log(mobile_norm, master, duplicate, "Merged")
    finished = monotonic()
    if finished - started >= 2:
        _log_timing(
            "slow_merge relink_ms=%d merge_records_ms=%d metadata_log_ms=%d",
            relinked - started, merged - relinked, finished - merged,
        )
    return True


def _claim_due_group(mobile_norm: str, pipeline: str | None) -> list[str]:
    # Recheck the whole group under lock. Another sweep may have finished it,
    # or a more recent save may still be waiting for metadata or its deadline.
    condition = ""
    params = [mobile_norm]
    if pipeline_scope_enabled():
        if pipeline:
            condition = " AND sr_lead_pipeline = %s"
            params.append(pipeline)
        else:
            condition = " AND (sr_lead_pipeline = '' OR sr_lead_pipeline IS NULL)"
    try:
        rows = frappe.db.sql(
            f"""SELECT name, sr_dedupe_pending, sr_dedupe_stage, sr_dedupe_status, sr_dedupe_not_before
                FROM `tabCRM Lead` WHERE sr_mobile_norm = %s{condition} FOR UPDATE NOWAIT""",
            tuple(params), as_dict=True,
        )
    except frappe.QueryTimeoutError:
        return []
    now = now_datetime()
    pending = [row for row in rows if row.sr_dedupe_pending]
    if not pending or not all(
        (row.sr_dedupe_stage or row.sr_dedupe_status) == "Pending"
        and (not row.sr_dedupe_not_before or get_datetime(row.sr_dedupe_not_before) <= now)
        for row in pending
    ):
        return []
    return [row.name for row in rows]


def process_mobile_group(
    mobile_norm: str,
    max_merges: int,
    max_group_size: int,
    pipeline: str | None = None,
    *,
    allow_merge: bool = True,
) -> int:
    blocked = _blocked_mobiles()
    if not is_valid_auto_merge_mobile(mobile_norm, blocked):
        _set_group_status(mobile_norm, pipeline, "Skipped", "Unsafe or invalid mobile number")
        _write_merge_log(mobile_norm, None, None, "Skipped", "Unsafe or invalid mobile number")
        frappe.db.commit()
        return 0

    lock_name = f"{MOBILE_LOCK_PREFIX}{mobile_norm}_{pipeline or ''}"
    with filelock(lock_name, timeout=0):
        group_started = monotonic()
        names = _claim_due_group(mobile_norm, pipeline)
        if not names:
            frappe.db.rollback()
            return 0
        _set_group_status(mobile_norm, pipeline, "Processing", pending=1, names=names)
        frappe.db.commit()
        rows = _group_rows(mobile_norm, pipeline)
        eligible_rows = [row for row in rows if is_merge_status_allowed(row)]
        if len(eligible_rows) <= 1:
            sync_duplicate_group(mobile_norm, pipeline)
            _finalize_group_state(mobile_norm, pipeline)
            frappe.db.commit()
            return 0

        if len(eligible_rows) > max_group_size:
            message = f"Group size {len(eligible_rows)} exceeds limit {max_group_size}"
            _set_group_status(mobile_norm, pipeline, "Skipped", message)
            _write_merge_log(mobile_norm, None, None, "Skipped", message)
            frappe.db.commit()
            return 0

        primary = select_primary_row(eligible_rows)
        if not primary:
            _set_group_status(mobile_norm, pipeline, "Skipped", "No primary could be selected")
            frappe.db.commit()
            return 0

        master = primary.name
        owner_values = _owner_values_from_row(select_owner_source_row(eligible_rows))
        if not allow_merge:
            sync_duplicate_group(mobile_norm, pipeline)
            _finalize_group_state(mobile_norm, pipeline)
            frappe.db.commit()
            return 0

        merge_started = monotonic()
        merged = 0
        for row in eligible_rows:
            if row.name == master:
                continue
            if merged >= max_merges:
                break

            try:
                frappe.flags.crm_lead_dedupe_scheduler = True
                if _merge_duplicate(master, row.name, mobile_norm):
                    merged += 1
                    frappe.db.commit()
            except Exception as exc:
                frappe.db.rollback()
                error = str(exc)[:1000]
                if frappe.db.exists(DT, row.name):
                    values = {
                        "sr_dedupe_pending": 0,
                        "sr_dedupe_status": "Failed",
                        "sr_dedupe_stage": "Failed",
                        "sr_dedupe_result": None,
                        "sr_dedupe_checked_on": now_datetime(),
                        "sr_dedupe_completed_at": now_datetime(),
                    }
                    if frappe.db.has_column(DT, "sr_dedupe_error"):
                        values["sr_dedupe_error"] = error
                    reconciliation.set_value(
                        DT,
                        row.name,
                        values,
                        update_modified=False,
                    )
                    frappe.db.commit()
                _write_merge_log(mobile_norm, master, row.name, "Failed", error)
                frappe.log_error(frappe.get_traceback(), "CRM Lead Auto Merge Failed")
            finally:
                frappe.flags.crm_lead_dedupe_scheduler = False

        sync_started = monotonic()
        try:
            _restore_owner_values(master, owner_values)
            _refresh_master_creation_from_newest(master, eligible_rows)
            sync_duplicate_group(mobile_norm, pipeline)
            _restore_owner_values(master, owner_values)
            _refresh_master_creation_from_newest(master, eligible_rows)
            _finalize_group_state(mobile_norm, pipeline)
            if merged and newest_primary_enabled() and not oldest_primary_enabled():
                remaining = [
                    row for row in _group_rows(mobile_norm, pipeline)
                    if is_merge_status_allowed(row)
                ]
                if len(remaining) == 1 and remaining[0].name == master:
                    _clear_master_assignment(master)
            frappe.db.commit()
        except Exception:
            frappe.db.rollback()
            frappe.log_error(frappe.get_traceback(), "CRM Lead Group Sync After Auto Merge Failed")

        group_finished = monotonic()
        if merged and group_finished - group_started >= 2:
            _log_timing(
                "slow_merge_group prepare_ms=%d merge_loop_ms=%d finalize_ms=%d",
                merge_started - group_started, sync_started - merge_started, group_finished - sync_started,
            )
        return merged


def run_auto_merge_scheduler():
    if not is_enabled("scheduler"):
        log_operation("auto_merge_scheduler.skipped", reason="disabled")
        return {"processed_groups": 0, "merged": 0, "skipped": "disabled"}

    if not _has_required_columns():
        log_operation("auto_merge_scheduler.skipped", reason="missing_columns")
        return {"processed_groups": 0, "merged": 0, "skipped": "missing_columns"}

    max_pending = _setting_int("crm_lead_dedupe_max_pending_leads", 2000)
    max_groups = _setting_int("crm_lead_dedupe_max_mobile_groups", 500)
    max_merges = _setting_int("crm_lead_dedupe_max_merges_per_run", 100)
    max_group_size = _setting_int("crm_lead_dedupe_max_group_size", 100)
    limit = min(max_pending, max_groups)
    # Soft budget for the minute worker. Never interrupt a group mid-merge.
    budget = max(1, cint(frappe.conf.get("crm_lead_dedupe_run_seconds", 30)))
    allow_merge = is_enabled("merge")

    try:
        with filelock(GLOBAL_LOCK, timeout=0):
            started = monotonic()
            deadline = started + budget
            # Reserve most of the run for due groups even under metadata backlog.
            metadata_changed = _refresh_waiting_metadata(max_pending, deadline=started + budget / 3)
            if metadata_changed:
                frappe.db.commit()
            mobile_groups = _pending_mobile_groups(limit) if monotonic() < deadline else []
            processed_groups = 0
            merged = 0

            log_operation("auto_merge_scheduler.start", group_count=len(mobile_groups), max_merges=max_merges)
            for group in mobile_groups:
                if merged >= max_merges or monotonic() >= deadline:
                    break
                mobile_norm = group.sr_mobile_norm
                pipeline = group.get("sr_lead_pipeline")
                try:
                    merged += process_mobile_group(
                        mobile_norm,
                        max_merges - merged,
                        max_group_size,
                        pipeline,
                        allow_merge=allow_merge,
                    )
                    processed_groups += 1
                except LockTimeoutError:
                    log_operation("auto_merge_scheduler.group_locked", mobile_norm=mobile_norm)
                except Exception:
                    frappe.db.rollback()
                    _set_group_status(mobile_norm, pipeline, "Failed", frappe.get_traceback()[:1000])
                    frappe.db.commit()
                    frappe.log_error(frappe.get_traceback(), "CRM Lead Auto Merge Group Failed")

            result = {
                "processed_groups": processed_groups,
                "merged": merged,
                "metadata_changed": metadata_changed,
                "budget_reached": monotonic() >= deadline,
            }
            log_operation("auto_merge_scheduler.done", **result)
            return result
    except LockTimeoutError:
        log_operation("auto_merge_scheduler.skipped", reason="already_running")
        return {"processed_groups": 0, "merged": 0, "skipped": "already_running"}


def run_auto_merge_scheduler_if_due():
    interval_minutes = _setting_int("crm_lead_dedupe_scheduler_interval_minutes", 5)
    now = now_datetime()
    last_run = frappe.defaults.get_global_default(SCHEDULER_LAST_RUN_KEY)

    if last_run:
        try:
            elapsed_seconds = (now - get_datetime(last_run)).total_seconds()
            if elapsed_seconds < interval_minutes * 60:
                log_operation(
                    "auto_merge_scheduler.skipped",
                    reason="interval_not_due",
                    interval_minutes=interval_minutes,
                )
                return {"processed_groups": 0, "merged": 0, "skipped": "interval_not_due"}
        except Exception:
            pass

    frappe.defaults.set_global_default(SCHEDULER_LAST_RUN_KEY, now)
    frappe.db.commit()
    return run_auto_merge_scheduler()


def run_delayed_dedupe_worker():
    """Minute-level worker; per-lead not-before timestamps provide the configured delay."""
    return run_auto_merge_scheduler()
