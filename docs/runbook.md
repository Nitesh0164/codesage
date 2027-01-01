# Runbook

What to do by hand when something is wrong. Each part says what you see, why, what to do,
and how you know that it is over.

- [The AI or the money: stop it](#the-ai-or-the-money-stop-it)
- [Reviews wait or end without a review](#reviews-wait-or-end-without-a-review)
- [Nothing arrives from GitHub](#nothing-arrives-from-github)
- [A new price, or the budget is used up](#a-new-price-or-the-budget-is-used-up)
- [A secret leaked](#a-secret-leaked)
- [A new consent text](#a-new-consent-text)
- [The sandbox runs nothing](#the-sandbox-runs-nothing)
- [Somebody wants their data deleted](#somebody-wants-their-data-deleted)
- [The budget books are out of balance](#the-budget-books-are-out-of-balance)
- [Restoring a backup](#restoring-a-backup)

Commands in `sh` are for the server, in `/opt/codesage`. Commands in PowerShell are for the
development machine, in `backend`. There was no server yet when this was written, so the
commands for it are **not tried**.

**The log.** Each line has a word, for example `review_run_ended`. On the server:

```sh
sudo docker compose --profile prod logs --since 1h api worker review-worker
sudo journalctl -u codesage-sandbox-worker --since "1 hour ago"
```

Add `| grep <word>` to look for one. On the development machine the log is in the window in
which the program runs.

**After a change in `.env`** every process has to start again. On the server:

```sh
sudo docker compose --profile prod up --detach
sudo systemctl restart codesage-sandbox-worker
```

The second line only if there is a sandbox. On the development machine: Ctrl+C, and start
`uv run poe dev`, `uv run poe worker` and `uv run poe review-worker` again.

## The AI or the money: stop it

**You see** costs at OpenAI that you cannot explain, or reviews that should not run. Or you
are not sure. Then press first and think later: it breaks nothing.

**Do**

1. Any page of the administration, button **Stop all AI calls**. If the page does not work:

   ```sh
   sudo docker exec codesage_postgres psql -U codesage -d codesage -c "UPDATE app_settings SET ai_emergency_stop = true"
   ```

   ```powershell
   docker exec codesage_postgres psql -U <POSTGRES_USER> -d <POSTGRES_DB> -c "UPDATE app_settings SET ai_emergency_stop = true"
   ```

   It has to print `UPDATE 1`. Time and reason are filled in by the database.
2. If the database does not answer either: stop what asks the AI.

   ```sh
   sudo docker compose --profile prod stop review-worker
   sudo systemctl stop codesage-sandbox-worker
   ```

3. Look at the usage page of OpenAI. If calls go on there, they are not from CodeSage:
   [a secret leaked](#a-secret-leaked).

**It stops** every new question to the AI, for everybody: reviews, writing tests, repairing
them. Reviews then end as `ai_unavailable`.

**It does not stop** a question that was sent already. That one can still cost money. Sign-in,
GitHub's events and the sandbox go on as well. The sandbox has a switch of its own, on the
page **Switches**.

**CodeSage may have pressed it itself.** The reason is next to the button. These words in
the log belong to it:

| Word | What happened |
| --- | --- |
| `budget_reservation_exceeded` | A call used more than was reserved for it. The real cost is in the books |
| `budget_late_answer_not_covered` | An answer came after its reservation was closed, and was dearer than what was charged |
| `budget_usage_unusable` | OpenAI reported numbers that cannot be true. The full reservation was charged |
| `budget_answer_without_reservation` | An answer for which nothing was reserved. Do not lift the stop before you know why |
| `budget_answer_still_unsaved` | A cost cannot be stored. The worker tries again every half minute: **do not stop it**, repair the database |

For the first three compare the price (`model-price`, below) with OpenAI's page.

**Lift it** when you know the reason, in this order. Each step is refused if it is not its
turn:

1. Page **Switches**, button **Switch AI off**.
2. Button **Lift the stop**. If it says that the stop has changed, there is a newer one: read
   its reason.
3. Button **Switch AI on**. This needs a price and something left of the day and the month.

**It is over** when the next review ends as "Reviewed" and there is no new word of the table
in the log.

## Reviews wait or end without a review

**You see** it on the page of the review. In the log it is `review_run_ended` with the
`outcome`.

### It stays on "Waiting"

Two reviews run at a time, the others wait. If nothing moves for some minutes, the review
worker does not run or cannot reach PostgreSQL or Redis.

```sh
sudo docker compose --profile prod ps --all
sudo docker compose --profile prod logs --tail 50 review-worker
```

If it ended at once after the start, the log says which setting is wrong. With
`OPENAI_LIVE=true` and no `OPENAI_API_KEY` it does not start. Look for
`review_recovery_error` and `review_queue_error` too. Start it:

```sh
sudo docker compose --profile prod up --detach review-worker
```

What waits is in PostgreSQL. The worker finds it when it starts, and then every minute.
What waited for more than an hour is not reviewed any more: `too_old`.

### It ended

| Word | Why | Do |
| --- | --- | --- |
| `ai_off` | AI is switched off, or `OPENAI_LIVE` is `false` | Nothing, if you want that. Otherwise page **Switches**, and step 10 of `docs/deploy.md` |
| `ai_unavailable` | No question could be sent. The reason is in the log, in `llm_call_refused` and `budget_refused` | See the next table |
| `ai_failed` | It was asked, and no answer was usable. `llm_call_finished` has the `outcome` and the `http_status` | 401: the key. 429 or 5xx: OpenAI, wait. It is charged in full, so do not repeat it many times |
| `not_published` | The review is stored, but GitHub did not take all of it: `review_not_published` | Look whether GitHub works and the App may still write. What is there already is not written twice |
| `interrupted` | The worker was stopped in the middle, or crashed. After a crash it says so about 20 minutes later | Nothing. If it happens without a new version, look why the worker ends |

The `reason` in `budget_refused`:

| Word | Do |
| --- | --- |
| `emergency_stop` | [Lift it](#the-ai-or-the-money-stop-it), when you know why it is on |
| `no_price`, `price_does_not_cover` | [Enter a price](#a-new-price-or-the-budget-is-used-up) |
| `global_day_exhausted`, `global_month_exhausted`, `account_month_exhausted` | Wait for the next day or month (UTC), [or read this](#a-new-price-or-the-budget-is-used-up) |
| `unsaved_answer` | The worker could not store a cost. Repair the database, do not stop the worker |

**Afterwards:** nothing that may have cost money is tried again by itself. Somebody who may
write to the repository opens the review, button **Review again**. That works for the newest
review of a pull request, if it failed or left files out. After `ai_off` and `too_old` the
button is not there: push a commit, or close the pull request and open it again.

**It is over** when a new review ends as "Reviewed".

## Nothing arrives from GitHub

**You see** no new review for a new pull request, not even a skipped one.

**Do**

1. At GitHub: settings of the App, "Advanced", "Recent Deliveries". What did CodeSage answer?

   | Answer | Why | Do |
   | --- | --- | --- |
   | No delivery there | GitHub sends nothing | Is the webhook active, is the event ticked, is the App installed for this repository? |
   | None, or a timeout | Nobody answers | `sudo docker compose --profile prod ps --all`: `caddy` and `api` have to run |
   | 401 | Wrong signature: `webhook_signature_invalid` | `GITHUB_WEBHOOK_SECRET` in `.env` and the secret at GitHub differ. Put the same one in both and start again |
   | 503 | No secret is set, or the database does not answer: `webhook_record_failed` | Look at PostgreSQL |
   | 409 | This id came before with other content: `webhook_delivery_conflict` | Not a fault of GitHub. Somebody may have the secret: [a secret leaked](#a-secret-leaked) |
   | 429 | Too many from one address | Wait a minute |
   | 202 | It arrived | Step 2 |

2. It arrived, and nothing happens. This shows ids and states, never content:

   ```sh
   sudo docker compose --profile prod exec api python -m app.cli.deliveries
   ```

   ```powershell
   uv run poe deliveries
   ```

   - `queued`, and it stays so: the `worker` does not run. Start it, it finds them.
   - `dead`: given up after 5 attempts or 24 hours. The reason is `webhook_job_failed` or
     `webhook_delivery_given_up` in the log.
   - `processed`: then it is not GitHub. Look at the page of the repository: without consent
     a pull request is only listed as skipped.

3. When the reason is gone, press "Redeliver" at GitHub for each one that is missing. GitHub
   does not do that by itself, and keeps them for 3 days. A `dead` one gets new attempts; one
   that was processed is not done twice.

**It is over** when a new delivery is answered with 202 and is `processed` a moment later.

## A new price, or the budget is used up

### OpenAI changed its price

**You see** it on OpenAI's page, or the month costs more there than in CodeSage (page
**State and budget**). Nothing in CodeSage notices it. With a price that is too low every
budget allows too much.

**Do**

1. If it became dearer and is valid already: button **Stop all AI calls**.
2. Look at what is entered:

   ```sh
   sudo docker compose --profile prod exec api python -m app.cli.model_prices
   ```

   ```powershell
   uv run poe model-price
   ```

3. Enter the new one, with the numbers of OpenAI's page, for a million tokens. Without
   `--yes` it only shows what it would do:

   ```sh
   sudo docker compose --profile prod exec api python -m app.cli.model_prices add --input <USD> --cached-input <USD> --cache-write <USD> --output <USD> --max-input-tokens <N>
   ```

   ```powershell
   uv run poe model-price add --input <USD> --cached-input <USD> --cache-write <USD> --output <USD> --max-input-tokens <N>
   ```

   Look at the line "one call costs at most": a comma in the wrong place shows there. Then the
   same again with `--yes`. If the price starts later, add
   `--effective-from <2027-02-01T00:00:00Z>`.

A price is never changed or removed. A mistake is corrected with another one. What was
reserved before keeps its old price.

**It is over** when the command of step 2 shows the new price as the one in force. Then lift
the stop.

### The budget is used up

**You see** reviews that end as `ai_unavailable`, and `budget_refused` with one of the three
words that end with `_exhausted`. Page **State and budget** shows what is left.

**Why:** this is what the limit is for. Reviews go on by themselves when the next day or
month begins (UTC).

**There is no way to raise the limit of a day or a month that has begun.** PostgreSQL refuses
it. Do not switch that off. For the next ones change `.env`, and start again before they
begin: `BUDGET_GLOBAL_DAILY_USD`, `BUDGET_GLOBAL_MONTHLY_USD`, `BUDGET_ACCOUNT_MONTHLY_USD`.
Lower is possible at once, on the same page.

If the money went faster than you expect, look at the usage page of OpenAI before you change
anything.

## A secret leaked

A secret that was in a chat, a commit, a log or a picture has leaked. Do not wait for a proof.
Deleting the commit does not help.

`sudo nano .env` opens the settings. "Start again" is
[at the top of this file](#runbook). Never print `.env`, and use `docker compose config` only
with `--quiet`.

### The key of OpenAI (`OPENAI_API_KEY`)

Somebody can spend your money, past all limits of CodeSage.

1. In the OpenAI dashboard delete the key. This comes first: only this stops a stranger.
2. Page **Switches**, button **Switch AI off**. Otherwise each review tries the dead key, and
   its books are charged.
3. Look at the usage page of OpenAI for what is not yours.
4. Make a new key in the same project, put it into `.env`, start again, switch AI on.

Users notice: reviews end as `ai_off` in between.
Over: a review ends as "Reviewed", and the old key is gone from the dashboard.

### The secret of the webhook (`GITHUB_WEBHOOK_SECRET`)

Somebody can send events that look like GitHub's.

1. Make a new one. The PowerShell command for it is in `.env.example`.
2. Put it into `.env` and start again.
3. Put the same one into the settings of the App at GitHub.
4. Between 2 and 3 GitHub gets 401. Press "Redeliver" for those.
5. Look at `deliveries` (above) for ids that GitHub does not know. An event that took
   something away, for example a consent, has to be made good by hand.

Users notice: a review that starts a little later.
Over: new deliveries are answered with 202.

### The private key of the App (`GITHUB_APP_PRIVATE_KEY_PATH`)

The worst one: with it somebody can read the code of every repository in which the App is
installed, and write there what the App may write.

1. At GitHub, in the settings of the App, make a new private key and **delete the old one**.
   Deleting comes first if you know that somebody has it.
2. Put the new file in the place of the old one, and delete the download:

   ```sh
   sudo install -m 0440 -o root -g codesage-key <downloaded file> /etc/codesage/github-app.pem
   sudo docker compose --profile prod up --detach --force-recreate api worker review-worker
   sudo systemctl restart codesage-sandbox-worker
   ```

   On the development machine: the file that `GITHUB_APP_PRIVATE_KEY_PATH` names, outside of
   the repository. `uv run poe github-check` says if it works.
3. Tokens that were made with the old key stay valid for up to one hour. CodeSage cannot call
   them back.

Users notice: between the two, reviews end as `github_refused`. They can be repeated. If
somebody had the key, tell the owners of the repositories.
Over: a new review ends as "Reviewed", and GitHub lists only the new key.

### The OAuth secret (`GITHUB_APP_CLIENT_SECRET`)

Alone it opens nothing, but it helps to misuse a stolen sign-in.

1. At GitHub make a second client secret. Both are valid now.
2. Put it into `.env`, start again, sign out and in once.
3. Delete the old one at GitHub.

Users notice: nothing in this order. If the old one is deleted too early, nobody can sign in
(`github_login_failed`) and stored tokens are not renewed (`user_token_refresh_refused`). No
token is lost by that.
Over: you can sign in, and GitHub lists only the new one.

### The keys for stored tokens (`TOKEN_ENCRYPTION_KEYS`)

They open the GitHub tokens of the users, but only together with a copy of the database.

1. Make a new key. It is shown once:

   ```sh
   sudo docker compose --profile prod exec api python -m app.cli.new_key
   ```

   ```powershell
   uv run poe new-encryption-key
   ```

2. In `.env` put it **in front** of the old one, with a comma: `<new>,<old>`. Start again.
3. Encrypt what is stored with the new one:

   ```sh
   sudo docker compose --profile prod exec api python -m app.cli.rotate_keys
   ```

   ```powershell
   uv run poe rotate-encryption-keys
   ```

4. Only when it says that every key but the first can be removed: remove the old one from
   `.env` and start again.

**If the database or a backup leaked as well, this is not enough:** the copy can still be
read with the old key. Then the tokens have to end at GitHub: in the settings of the App,
revoke all user tokens. (That is a function of GitHub and was not tried.) Old backups need
the old key for the tokens in them, and restoring one deletes those anyway.

Users notice: nothing. After revoking everybody has to sign in again.
Over: the command of step 3 shows one key and nothing unreadable.

### The password of the database (`POSTGRES_PASSWORD`)

PostgreSQL answers only on the machine itself, so a stranger needs the machine too. If
somebody was on the machine, all secrets of this part have leaked.

A new value in `.env` alone **locks CodeSage out**: PostgreSQL keeps the password it was made
with. So change it in both places. (This order was not tried.)

1. Stop what uses it:

   ```sh
   sudo systemctl stop codesage-sandbox-worker
   sudo docker compose --profile prod stop api worker review-worker
   ```

2. Make a new password with the PowerShell command in `.env.example` (32 characters or
   more, letters and digits only). Then type
   `\password codesage` here. It asks for it twice and does not show it:

   ```sh
   sudo docker exec -it codesage_postgres psql -U codesage -d codesage
   ```

   ```powershell
   docker exec -it codesage_postgres psql -U <POSTGRES_USER> -d <POSTGRES_DB>
   ```

3. Put the same one into `.env` and start again.

`REDIS_PASSWORD` is easier: a new value in `.env` and a new start are enough. Redis holds
tokens of GitHub that are valid for up to one hour.

Users notice: some minutes without CodeSage. Nobody is signed out.
Over: `sudo docker compose --profile prod ps --all` shows all as running, and the pages load.
If not, the two passwords differ: repeat step 2.

## A new consent text

**When:** CodeSage is going to do something with code that the present text does not say. Then
the text comes first.

**What it does:** every consent ends, for good. Reviews are off everywhere until an
administrator of each repository has agreed to the new text. Tell them before.

1. In the code: a **new** entry in `backend/src/app/core/consent_text.py` and its copy in
   `backend/tests/golden/`. Never change an old one. Bring this version onto the server ("A new
   version" in `docs/deploy.md`).
2. In `.env`: `CONSENT_TEXT_VERSION=v2`. Start again, **every** process.
3. Put it into force. There is no way back to an older version:

   ```sh
   sudo docker compose --profile prod exec api python -m app.cli.activate_consent_text v2
   ```

   ```powershell
   uv run poe consent-text-activate v2
   ```

Between 2 and 3 no consent counts and nobody can give one: `consent_text_not_in_force` in the
log. That is the safe side, so do not hurry, but do not stop there.

**It is over** when the same command without `v2` shows the same version twice, as configured
and as in force. Then give consent for a repository of your own and open a pull request.

## The sandbox runs nothing

**You see** generated tests on the page of a review that were never run.

**Most often nothing is broken.** All of this has to be true: the sandbox is on (page
**Switches**), the repository is approved (page **Sandbox**) and private, its consent is
valid, the review is complete and the newest of its pull request, and it ended less than two
hours ago.

**Otherwise the log of the sandbox worker says what is missing**, every minute:

| Word | Do |
| --- | --- |
| No line at all | The worker does not run: `sudo systemctl status codesage-sandbox-worker`. It does not start if a firewall rule is missing: `sudo systemctl restart codesage-firewall`, then start it |
| `sandbox_docker_missing` | Docker does not answer. `problem` says how |
| `sandbox_incomplete` with `image` | `sudo docker build --tag codesage_sandbox:local sandbox-image` |
| `sandbox_incomplete` with `network` | `sudo docker compose --profile prod up --detach egress-proxy` |
| `sandbox_incomplete` with `network_is_open` | The network has a way out. Switch the sandbox off and find out who changed it. Never run anything in it |
| `sandbox_incomplete` with `runtime` | gVisor is not registered: step 1 of `docs/deploy.md`. Never go around it |
| `sandbox_not_private`, `sandbox_visibility_unknown` | GitHub says public, or gives no answer. Public ended the approval |
| `sandbox_source_missing` | GitHub did not give the files |
| `sandbox_run_failed` | The run was ended: `error_type` says by what. It stays `interrupted` and is not run again |

Nothing is lost while something is missing: the tests wait, for two hours.

**Containers are left over.** The worker removes its own ones when they are older than 15
minutes: `sandbox_tidied`. If it does not run, or says `sandbox_not_swept`, look:

```sh
sudo docker ps --all --filter label=codesage.sandbox=true
```

```powershell
docker ps --all --filter label=codesage.sandbox=true
```

Stop the worker. Remove only what has a name that begins with `codesage_sandbox_`, one by one,
with `docker rm --force <name>`. Never use `docker system prune`.

**It is over** when the log has no new word of the table, and `sandbox_run_ended` comes after
the next review with a generated test.

## Somebody wants their data deleted

**Say it honestly: there is no button and no command for that.** CodeSage cannot delete an
account or everything about a repository. `docs/privacy.md` says so too.

What they can do themselves, and what it does:

| Step | Ends | Stays |
| --- | --- | --- |
| Withdraw the consent, on the page of the repository | New reviews, at once | Everything that is stored, with its normal times |
| Uninstall the App at GitHub | Consents, approvals, access to its repositories, stored tokens of the installation | The same |
| Revoke the authorization at GitHub (Settings, Applications) | Their sign-ins, their stored tokens, their access | The row with their number, login, name and picture address |

Code in findings and in tests is deleted after 30 days in any case. Names, the list of
reviews, the consents, the cost and the audit log have no end. What OpenAI got and what is
written at GitHub cannot be taken back from here. The exact times are in `docs/privacy.md`.

**Do**

1. Answer with the table above, and with what stays.
2. Write down the request and its date, outside of CodeSage.
3. **Do not delete rows by hand.** The audit log and the consents refuse it, other tables hang
   together, and no way to do it was tested. If it has to be done, it needs code and tests
   first. That is a decision of the owner.

**It is over** when they have your answer and the steps they chose are done. Not before, and do
not say "deleted" about something that is still there.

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
