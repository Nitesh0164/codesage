# Runbook

What to do by hand, and only by hand. The rest of this file is written in Phase 14.

## The budget books are out of balance

### What that means

Every budget (a row of `budget_periods`) has two amounts: `spent_usd` and
`reserved_usd`. They have to be the sums of its reservations
(`budget_reservations`). PostgreSQL checks this at every COMMIT and refuses anything
else, so the application cannot bring them out of balance. It takes somebody who
switched the triggers off, or a backup that was restored in part.

You notice it like this:

- The log has `budget_clean_up_failed` every minute, always with the same
  `reservation_id`.
- New reviews end as `ai_failed` or `ai_unavailable`: no reservation can be made in
  that budget any more. Nothing is sent, so nothing costs money. That is the safe side.

One `budget_clean_up_failed` that does not come back is no reason to do any of this.

**There is no command for it, on purpose.** Whoever repairs the books decides how much
money counts as spent. The owner of CodeSage does it, or agrees to it before it is
done.

### 1. Stop everything that spends

Switch the emergency stop on (administration page, or the statement below), then stop
the review worker. Wait until it has ended by itself: it stores the answers it still
has in memory, and those are real costs.

```powershell
docker exec -it codesage_postgres psql -U <POSTGRES_USER> -d <POSTGRES_DB>
```

```text
UPDATE app_settings SET ai_emergency_stop = true,
       ai_emergency_stop_reason = 'budget books are repaired';
```

### 2. Make a backup

```powershell
docker exec codesage_postgres pg_dump -U <POSTGRES_USER> -d <POSTGRES_DB> -Fc -f /tmp/before-repair.dump
docker cp codesage_postgres:/tmp/before-repair.dump .
```

### 3. Look at the difference

<!-- test: difference -->
```sql
SELECT b.id, b.scope, b.period, b.starts_on,
       b.reserved_usd, s.reserved AS should_be_reserved,
       b.spent_usd, s.spent AS should_be_spent
  FROM budget_periods b
 CROSS JOIN LATERAL (
    SELECT coalesce(sum(r.reserved_usd) FILTER (
               WHERE r.status IN ('reserved', 'dispatched')), 0) AS reserved,
           coalesce(sum(r.charged_usd), 0) AS spent
      FROM budget_reservations r
     WHERE b.id IN (r.global_month_id, r.global_day_id, r.account_month_id)
 ) s
 WHERE b.reserved_usd <> s.reserved OR b.spent_usd <> s.spent
 ORDER BY b.id;
```

Write down what it shows. Then compare `should_be_spent` of the month with the usage
page of the OpenAI dashboard. **Stop here and change nothing if** the dashboard shows
more than `should_be_spent`, or if reservations are missing or were changed: then the
sums are not the truth either, and lowering `spent_usd` would allow money to be spent
twice. Leave the emergency stop on until that is understood.

### 4. Repair the sums

Only `budget_periods` is changed, never a reservation: those are the history. Only the
guard of that table is switched off, because it refuses a lower `spent_usd`. The
trigger that compares the books stays on. It is the proof: if they still differ, the
third statement fails, and everything is rolled back.

Type `BEGIN;`, then these, then `COMMIT;`. After any error: `ROLLBACK;`. The table is
locked from the first statement on, so nobody can write while the guard is off.

<!-- test: repair -->
```sql
ALTER TABLE budget_periods DISABLE TRIGGER budget_periods_guard;

UPDATE budget_periods b
   SET reserved_usd = s.reserved, spent_usd = s.spent
  FROM budget_periods p
 CROSS JOIN LATERAL (
    SELECT coalesce(sum(r.reserved_usd) FILTER (
               WHERE r.status IN ('reserved', 'dispatched')), 0) AS reserved,
           coalesce(sum(r.charged_usd), 0) AS spent
      FROM budget_reservations r
     WHERE p.id IN (r.global_month_id, r.global_day_id, r.account_month_id)
 ) s
 WHERE b.id = p.id
   AND (b.reserved_usd <> s.reserved OR b.spent_usd <> s.spent);

SET CONSTRAINTS ALL IMMEDIATE;

ALTER TABLE budget_periods ENABLE TRIGGER budget_periods_guard;
```

### 5. Check, and go on

1. The query of step 3 shows no row.
2. All triggers are on. This shows no row either:

   <!-- test: triggers -->
   ```sql
   SELECT tgrelid::regclass, tgname FROM pg_trigger
    WHERE NOT tgisinternal AND tgenabled <> 'O';
   ```

3. Start the review worker. Within two minutes there is no new
   `budget_clean_up_failed`.
4. Lift the emergency stop on the administration page.
5. Write into `NOTES.md` what the difference was and where it came from.
