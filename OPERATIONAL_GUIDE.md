# CRM Lead Dedupe Operational Guide

This app is designed for high-volume CRM Lead dedupe where the business rule is:

```text
If the last 10 digits of the mobile number match, auto-merge the duplicate CRM Lead.
```

The system must never compare every lead with every other lead. With lakhs of leads, that pattern can overload MariaDB, Frappe workers, and the ERPNext server.

## Non-Negotiable Rules

1. Do not scan all CRM Leads every 5 minutes.
2. Do not merge inside the user-facing Lead save request.
3. Do not use `RIGHT(mobile_no, 10)` or other functions in lookup filters for production dedupe.
4. Always normalize mobile once into `sr_mobile_norm`.
5. Always query by indexed `sr_mobile_norm`.
6. Always process duplicate groups in batches.
7. Always keep scheduler and merge kill switches available.
8. Always keep audit logs for automatic merges.

## Correct Runtime Flow

```text
CRM Lead save
  -> normalize mobile_no into sr_mobile_norm
  -> mark sr_dedupe_pending = 1
  -> finish save quickly

After-commit wakeup or minute scheduler
  -> fetch due mobile groups
  -> lock one mobile group
  -> re-fetch all leads for that mobile
  -> select one master
  -> merge duplicates into master through Frappe merge logic
  -> write CRM Lead Auto Merge Log
  -> clear pending status
```

## Short dedupe delays

A Dedupe Delay Seconds value from 0 to 5 enables a shared wakeup after a
pending lead commits. A site with a longer delay keeps the minute schedule.
The wakeup uses one existing `long` worker for up to five seconds of waiting
plus batch processing. No separate timer service is required. Monitor long
queue age, especially on a bench with one long worker. The minimum delay is
measured from the lead save. Queue contention or a large merge may add time.

The cache holds only a site-specific token and deadline. Saves during one wait
share a job. A later deadline can schedule a follow-up. The database remains
authoritative, including when Redis is unavailable. The minute scan recovers
pending work. Both paths use the existing batch limits and locks. A group
waits if a pending member still needs metadata or has a future deadline.
Configure required pipeline/source fields if an integration supplies them
asynchronously and test that arrival time before shortening production delays.

Deploy the app and restart web, scheduler and workers together. Verify the
`long` worker runs `crm_lead_dedupe.wakeup.run`, then verify a completed
primary, one assignment and one open ToDo. Test a second lead with the
same phone and pipeline against the site's selected ownership policy.
Compare lead creation, dedupe completion and assignment completion timestamps.
To return to minute-only processing, set `crm_lead_dedupe_cron_only` to 1
in site config or restore the previous delay above five seconds. Allow
queued wakeup jobs to finish before removing the code.

## Required Indexes

The following indexes must exist on `tabCRM Lead`:

```text
sr_mobile_norm
(sr_mobile_norm, creation)
(sr_mobile_norm, sr_is_archived, converted, creation)
(sr_dedupe_pending, modified)
(sr_is_archived, converted, modified)
```

If WA Chat Hub relinking is enabled, these indexes must also exist:

```text
tabChat Conversation: linked_crm_lead
tabChat Conversation: linked_reference_doctype, linked_reference_name
tabChat Contact: source_doctype, source_name
```

## Slow duplicate merges on MariaDB

Frappe rewrites lead references while merging. Review the four related indexes
on each site separately. This command only reads schema metadata.

```bash
bench --site dev-sr.butest.tech execute crm_lead_dedupe.setup.merge_indexes.review
```

For missing indexes, check free space and backups before a low-traffic window.
The following opt-in command adds indexes on CRM Lead, CRM Notification and
CRM Lead Auto Merge Log. Normal migrations do not run it.

```bash
bench --site dev-sr.butest.tech execute crm_lead_dedupe.setup.merge_indexes.review --kwargs "{'apply': True}"
```

The operation requests online DDL with a five-second lock wait. Index builds
can take longer and consume I/O. Each table commits separately. If a build
fails, rerun the read-only review to see which indexes remain. Investigate
missing tables, missing columns or name conflicts before proceeding.
An equivalent leading index counts as covered. Reverting the code leaves
added indexes in place.

Repeat a duplicate test with the same pipeline and an eligible primary.
Compare dedupe start to completion separately from queue wait. Check that
only the primary remains and that its owner and open assignment are preserved
under Oldest Primary. Check `sites/<site>/logs/crm_lead_dedupe_timing.log` for slow worker activity.
A `slow_merge` line reports relinking, record merging and metadata writes for
each successful merge taking at least two seconds. A `slow_merge_group` line
reports preparation, the entire merge loop including commits, and finalization
for groups with a merge taking at least two seconds overall. The group time
includes individual merge times. Queue waiting time is excluded.

### Investigating time inside merge_records_ms

The merge keeps Frappe validation, link updates and deletion. It skips the
queued full CRM Lead search rebuild only when global search is disabled or
neither the parent nor any child has global search fields. This reduces
background work. Measure synchronous processing separately.

Check MariaDB plans without altering data or running full scans by default.

```bash
bench --site dev-sr.butest.tech execute crm_lead_dedupe.setup.merge_indexes.review_links
```

The optional `--kwargs "{'measure': True}"` runs four read-only probes. These
can cause significant disk reads, so use a quiet period. Three probes emulate
Frappe's distinct DocType reads when the dynamic link cache is cold. The
Customer probe checks a direct link. These times do not establish how much
of any particular merge was spent in these queries.

For one DEV-SR duplicate test, enable the optional worker profiler before
creating the duplicate. Disable it after the job completes.

```bash
bench --site dev-sr.butest.tech set-config -p crm_lead_dedupe_profile_merge 1
# Create a duplicate, wait for completion, then run the following two commands.
bench --site dev-sr.butest.tech set-config -p crm_lead_dedupe_profile_merge 0
tail -10 sites/dev-sr.butest.tech/logs/crm_lead_dedupe_timing.log
```

The `merge_profile` durations are inclusive. SQL time overlaps other phases
and distinct reads can be part of dynamic link time. Do not add them.
Profiling adds overhead. Repeat with profiling off for the final comparison.

Only if the worker profile and plans confirm a bottleneck, consider a named
index during a maintenance window. The original four-index command never
creates these extra indexes. This example alters the GL Entry table and
requires the same backup, free space and DDL precautions described above.

```bash
bench --site dev-sr.butest.tech execute crm_lead_dedupe.setup.merge_indexes.review_links --kwargs "{'apply_to': ['GL Entry']}"
```

Review the returned plan and rerun the duplicate test before considering
other tables. The other supported names are `Serial and Batch Bundle`,
`Medication Request` and `Customer`. No table changes run on migration.

## Scheduler time budget

The minute worker defaults to a 30-second soft budget. The optional site config
key `crm_lead_dedupe_run_seconds` sets the budget in seconds (minimum 1).
Metadata refresh shares the scheduler lock and uses up to the first third
of the budget. The worker checks elapsed time before each row or group.
An active query or merge group can run longer. Unstarted groups remain pending
for a later run. Monitor pending lead age and the `budget_reached` result
alongside processed groups and merges. If backlog grows, check slow queries
and per-group runtimes before increasing the budget.

## Scheduler Limits

Keep these limits conservative in production:

```text
Max Pending Leads Per Run: 2000
Max Mobile Groups Per Run: 500
Max Merges Per Run: 100
Max Group Size: 100
```

Increase limits only after checking CPU, DB load, slow queries, and merge failure rate.

## Race Conditions

If 50-60 leads are added at once with the same mobile number:

```text
All leads are marked Pending.
Scheduler extracts the mobile number once.
Mobile-level lock is acquired.
All leads in that mobile group are re-fetched.
One master is selected.
Duplicates are merged sequentially.
```

This avoids 50-60 separate merge jobs racing against each other.

The scheduler also uses a global lock so overlapping scheduler runs do not process the same work twice.

## Unsafe Mobile Numbers

Never auto-merge blank, short, dummy, or common mobile numbers.

Examples:

```text
0000000000
1111111111
2222222222
3333333333
4444444444
5555555555
6666666666
7777777777
8888888888
9999999999
1234567890
```

Mobile numbers must be exactly 10 digits after normalization.

## Historical Cleanup

Do not process all historical leads directly through the minute scheduler.

Use the historical queue helper during off-hours:

```bash
bench --site <site-name> execute crm_lead_dedupe.scheduler.queue_historical_duplicate_groups --kwargs "{'batch_size': 500}"
```

This marks old duplicate mobile groups as pending. The normal scheduler then merges them safely within configured limits.

## Emergency Stop

Use these settings as kill switches:

```text
Enable CRM Lead Dedupe
Enable Scheduler
Enable Merge
Enable Save Hooks
```

If server load rises unexpectedly, first disable:

```text
Enable Scheduler
Enable Merge
```

Existing Lead saves will remain safer than running merge workloads.

## Deployment Checklist

Before enabling production auto-merge:

1. Take a full database backup.
2. Run migration.
3. Confirm indexes exist.
4. Run smoke test with two test leads.
5. Enable scheduler with low merge limits.
6. Monitor CPU, MariaDB load, slow queries, and error logs.
7. Run historical cleanup only during off-hours.

## Verification Commands

Run tests:

```bash
bench --site <site-name> run-tests --app crm_lead_dedupe
```

Run scheduler manually:

```bash
bench --site <site-name> execute crm_lead_dedupe.scheduler.run_auto_merge_scheduler
```

Queue historical duplicate groups:

```bash
bench --site <site-name> execute crm_lead_dedupe.scheduler.queue_historical_duplicate_groups --kwargs "{'batch_size': 500}"
```

## What Caused The Original Risk

The dangerous pattern is repeated full-table dedupe work:

```text
for each Lead:
  search or compare against many/all previous Leads
```

At 6 lakh records, this can become extremely expensive. The safe pattern is:

```text
normalize -> indexed mobile lookup -> locked group merge -> audit
```

