"""Coalesce short dedupe delays into one site-wide long-queue wakeup."""

from time import sleep, time
from uuid import uuid4

import frappe
from frappe.utils import cint

MAX_WAIT = 5
KEY = "crm_lead_dedupe:wakeup:v1"

# Keep the first timer, but remember the latest deadline for arrivals during
# its wait or scan. A crashed/delayed job cannot hold this gate indefinitely.
_CLAIM = """
local first = redis.call('HSETNX', KEYS[1], 'token', ARGV[1])
if first == 1 then redis.call('EXPIRE', KEYS[1], 90) end
local latest = redis.call('HGET', KEYS[1], 'latest')
if not latest or tonumber(latest) < tonumber(ARGV[2]) then
    redis.call('HSET', KEYS[1], 'latest', ARGV[2])
end
return first
"""
_RELEASE = """
if redis.call('HGET', KEYS[1], 'token') ~= ARGV[1] then return nil end
local latest = redis.call('HGET', KEYS[1], 'latest')
redis.call('DEL', KEYS[1])
return latest
"""


def schedule_after_commit(delay):
    if (
        not 0 <= delay <= MAX_WAIT
        or frappe.flags.in_migrate
        or cint(frappe.conf.get("crm_lead_dedupe_cron_only"))
    ):
        return
    deadline = time() + delay
    frappe.db.after_commit.add(lambda: _schedule(deadline))


def _schedule(deadline):
    # Never propagate a broker failure to a lead save that already committed.
    try:
        cache = frappe.cache()
        key = cache.make_key(KEY)
        token = uuid4().hex
        if not cache.eval(_CLAIM, 1, key, token, deadline):
            return
        try:
            frappe.enqueue(
                "crm_lead_dedupe.wakeup.run", queue="long",
                token=token, deadline=deadline,
            )
        except Exception:
            cache.eval(_RELEASE, 1, key, token)
            raise
    except Exception:
        frappe.logger("crm_lead_dedupe").exception("Wakeup unavailable; pending leads remain due for cron")


def run(token, deadline):
    """Background job only. No row locks, transaction reads or merge locks during the wait."""
    from crm_lead_dedupe.scheduler import run_auto_merge_scheduler

    cache = frappe.cache()
    key = cache.make_key(KEY)
    try:
        if cint(frappe.conf.get("crm_lead_dedupe_cron_only")):
            return
        sleep(min(MAX_WAIT, max(0, deadline - time())))
        if cache.execute_command("HGET", key, "token") != token.encode():
            return
        # Drop any pre-job snapshot before reading freshly committed leads.
        frappe.db.rollback()
        started = time()
        result = run_auto_merge_scheduler()
    finally:
        latest = cache.eval(_RELEASE, 1, key, token)
    if latest and float(latest) > started:
        _schedule(float(latest))
    return result
