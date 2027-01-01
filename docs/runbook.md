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

## Restoring a backup

### What that means

A backup is the database as it was. With it comes back what was ended since then:

- consents that somebody has withdrawn, and approvals for the sandbox that were taken away;
- sessions of people who signed out, and people who revoked CodeSage at GitHub;
- the switches as they were. An emergency stop that was pressed later is not in it;
- an old price of the model, and quotas as they were before an administrator lowered them;
- less spending than there really was, so the budgets would allow it a second time;
- code that was deleted after 30 days. The worker deletes it again within an hour.

So nothing is started until `infra/after-restore.sql` has closed all of it. Afterwards
**every repository needs a new consent, everybody signs in again, nobody new gets in, and
nothing can be spent before the next month (UTC) begins.** The last one cannot be shortened: PostgreSQL lets
nobody raise a limit within its month, and this file never tells you to switch that off.

The owner decides this, and does it. If only single rows are wrong, do not restore.

These commands are for the server (`docs/deploy.md`), in `/opt/codesage`. The backup is
restored under another name and gets the real one only when it is closed. The present
database is kept until the end.

### 1. Stop everything that writes

`disable`, so that a restart of the machine in between starts nothing:

```sh
sudo systemctl disable --now codesage-sandbox-worker
sudo systemctl disable --now codesage-backup.timer
sudo docker compose --profile prod stop caddy api worker review-worker
```

Without the sandbox the first service does not exist; then leave it out everywhere below.
Look at the usage page of the OpenAI dashboard now and write down what this month did cost.

Put the two files aside that are needed later. An older version may not have them:

```sh
sudo cp infra/after-restore.sql infra/backup-postgres.sh /root/
```

Only then, if you also go back to an older version of CodeSage, check it out.

### 2. Restore under another name

```sh
sudo docker exec codesage_postgres createdb -U codesage codesage_restored
sudo gpg --batch --pinentry-mode loopback --passphrase-file /etc/codesage/backup.key --decrypt /var/backups/codesage/<file> | sudo docker exec -i codesage_postgres pg_restore -U codesage -d codesage_restored --exit-on-error --single-transaction
```

If this or step 3 fails, nothing has happened to the real database yet: drop
`codesage_restored`, go back to the version that was running, and continue with step 4.

### 3. Bring it up to date, close everything, and only then change the names

```sh
sudo docker compose --profile prod run --rm --build -e POSTGRES_DB=codesage_restored migrate
sudo cat /root/after-restore.sql | sudo docker exec -i codesage_postgres psql -v ON_ERROR_STOP=1 -U codesage -d codesage_restored
```

The last line has to be `COMMIT`. If there is an error, the file has changed nothing, and
**the names stay as they are.** (An error about a column that does not exist: this version
is older than the file. Then do not start it.) It can be run again as often as you like.

Both names in one transaction:

```sh
sudo docker exec codesage_postgres psql -v ON_ERROR_STOP=1 --single-transaction -U codesage -d postgres -c "ALTER DATABASE codesage RENAME TO codesage_before_restore" -c "ALTER DATABASE codesage_restored RENAME TO codesage"
```

### 4. Start

Everything is built again, so that no image is of another version than the files:

```sh
sudo docker compose --profile prod up --detach --build --wait
sudo docker build --tag codesage_sandbox:local sandbox-image
(cd backend && sudo env UV_PYTHON_INSTALL_DIR=/opt/codesage-python uv sync --frozen --no-dev)
sudo systemctl enable --now codesage-sandbox-worker
sudo systemctl enable --now codesage-backup.timer
```

The second and the third line are for the sandbox only.

### 5. Open it again, one by one

1. Look at what administrators have changed since the backup, and do it again where it still
   counts: **quotas that were lowered**, above all.

   ```sh
   sudo docker exec codesage_postgres psql -U codesage -d codesage_before_restore -c "SELECT occurred_at, action, target_type, target_id, old_value, new_value FROM audit_log WHERE new_value IS NOT NULL ORDER BY id DESC LIMIT 50"
   ```

2. Compare the month in the books with what you wrote down in step 1. The difference is
   money that CodeSage does not know of. Write it into `NOTES.md`.
3. Tell the administrators of the repositories that their consent is needed again. In the
   table it ended with the reason `repository_removed`: there is no reason of its own for a
   backup.
4. Approve repositories for the sandbox again, each after a look.
5. Open CodeSage for new people on the admin page, if it was open.
6. **The price, before the emergency stop is lifted.** The one of the backup is in force
   again, and nothing says so. With a price that is too low every budget allows too much.
   Show it, compare it with OpenAI's page, and enter it again if anything differs (`--help`
   explains it):

   ```sh
   sudo docker compose --profile prod exec api python -m app.cli.model_prices
   ```

7. **Not before the next month (UTC):** lift the emergency stop and switch AI on. Earlier
   it does no harm, but every review ends without an answer.

### 6. Keep the old database for 30 days, encrypted

`codesage_before_restore` is the only record of what happened after the backup: who withdrew
a consent, and what was spent. Make an encrypted copy of it. It has a folder of its own, so
the nightly backup does not delete it:

```sh
sudo env BACKUP_KEY_FILE=/etc/codesage/backup.key BACKUP_DIR=/var/backups/codesage-before-restore BACKUP_DATABASE=codesage_before_restore sh /root/backup-postgres.sh
```

Only if it ends with `backup:` and the name of the file, drop the database:

```sh
sudo docker exec codesage_postgres dropdb -U codesage codesage_before_restore
```

**After 30 days delete the folder `/var/backups/codesage-before-restore`.** Write the day
into your calendar: nothing does it by itself, and the data of people is in it.
