# Privacy

Which data CodeSage has, who gets it, and when it is deleted. Written for somebody who
has not seen the code. Behind every claim is the file that shows it.

Paths that begin with `app/` are in `backend/src/`, and `migrations/` is
`backend/src/app/migrations/versions/`. This describes what the code does. It is not a
legal document. CodeSage is under construction and not deployed (`README.md`), and **so
far nothing was ever sent to OpenAI**: every test used simulated answers (`NOTES.md`,
Phase 6).

## In short

- Without consent no code of your repository is read or sent.
- With consent, the changed lines and some code around them go to OpenAI.
- Code that CodeSage stores is deleted after 30 days.
- Withdrawing stops everything that has not been sent yet. What was sent stays sent.

## Consent comes first

Reviews are off until an administrator of the repository accepts the consent text and
switches them on. GitHub is asked at that moment whether the person really is one
(`app/services/consents.py`). The full text is in `app/core/consent_text.py`.

A consent counts only for the text that was accepted. With a new text, reviews stop until
somebody accepts it (`app/repositories/consents.py`).

**Without consent** CodeSage notes that there was a pull request, and its number. It does
not ask GitHub for the code, and it writes nothing on the pull request
(`app/models/review_run.py`). One thing cannot be avoided: GitHub sends the event itself,
and it contains for example the title and the text of the pull request. It is stored until
it has been processed, usually for seconds, and never for longer than 24 hours
(`app/services/webhook_deliveries.py`, `app/models/webhook_delivery.py`).

The consent is asked for again before every request to GitHub for code and before every
call to OpenAI, not only at the beginning (`may_process_run` in
`app/repositories/review_runs.py`, `app/llm/client.py`).

## What is sent to OpenAI

Only with consent, and only if the server and an administrator have switched on real calls
(`app/llm/client.py`):

- **For a review:** the changed lines of Python files with at most 60 lines around each
  change, the path of the file, and hints from ruff and bandit (`app/review/context.py`,
  `app/review/agent.py`).
- **If the model asks for more:** at most 120 lines at a time, or the matches of a search.
  This can be any file of the repository, not only Python and not only changed ones, except
  those with the names of secrets (`app/review/tools.py`).
- **For generated tests**, if they are switched on (they are off by default,
  `app/core/config.py`): the changed function, what it needs to be called, and a short
  example of an existing test (`app/testgen/targets.py`). If a test fails, the test and a
  short part of what pytest said (`app/testgen/generate.py`).

Secrets are looked for first, in the whole file, and replaced by `[REDACTED:...]`
(`app/review/redaction.py`). **This can miss a secret.** The same file lists what it does
not find. If your code contains secrets that must not get out, do not give consent.

OpenAI is told not to store the request and the answer (`store=False` in
`app/llm/openai_provider.py`). A part of the text may be kept there for a short time to
make the next call cheaper; 30 minutes are asked for (`prompt_cache_options`, same file).
What OpenAI really does is decided by its terms, and CodeSage cannot check it.

## What is never sent to OpenAI

- Files with the names of secrets: `.env`, `*.pem`, `*.key`, `id_rsa`, `secrets.*` and
  others. They are not even fetched (`app/review/filters.py`).
- The whole repository. Files are fetched one by one (`app/services/pull_reader.py`).
- The title, the text, the author and the branch of the pull request. CodeSage does not
  put them into the request (`app/review/agent.py`, `app/testgen/generate.py`). A name
  that is written in the code itself is sent with the code.
- Tokens, keys and sessions. No header names a user or a repository either
  (`_own_headers` in `app/llm/openai_provider.py`).

## Who else gets something

- **GitHub:** the review, as comments and a check on your pull request. Everybody who can
  see the pull request can see it (`app/services/publisher.py`). If the quota is used up,
  one short comment that says so (`app/services/quota_notice.py`).
- **PyPI**, only if tests are run in the sandbox: names and versions of the packages in
  your `requirements.txt`, no code (`app/sandbox/requirements.py`, `app/sandbox/specs.py`).
- **Langfuse**, only if it is set up. For each call: our number of the review, the
  kind of task, the model, tokens, cost, duration and how it ended. There is no field for
  code, paths or names (`app/llm/tracing.py`).

## What is stored, and for how long

| What | How long | Shown in |
| --- | --- | --- |
| Findings: title, text, suggestion and at most 5 lines of code | these parts 30 days | `app/services/retention.py`, `app/models/finding.py` |
| ... where it was (path, line), how severe, a fingerprint | no end | `app/models/finding.py` |
| Generated tests, and what pytest said | code and output 30 days, the rest no end | `app/services/retention.py`, `app/models/sandbox_execution.py` |
| Events of GitHub with their content | until processed, at most 24 hours | `app/services/webhook_deliveries.py` |
| ... without content (ids, time, result) | 30 days | `app/services/webhook_deliveries.py` |
| Events that were skipped (no consent, or reviews off) | 90 days | `app/services/retention.py` |
| Reviews: number of the pull request, commits, times, result | no end | `app/models/review_run.py`, `app/models/pull_request.py` |
| What the model looked at: tool, path, lines, a hash, no content | no end | `app/models/tool_call.py` |
| Calls and their cost | no end | `app/models/usage_ledger.py`, `app/models/budget_reservation.py` |
| Consents: who, when, which text, how it ended | no end, as a proof | `app/models/repo_consent.py` |
| Audit log: ids and what was done, no names | no end, the database refuses to delete | `migrations/0005_audit_log.py` |
| You: GitHub number, login, name, address of your picture, last sign-in. No e-mail address | no end | `app/models/user.py` |
| Your GitHub tokens, encrypted | until they are replaced, or you revoke the app at GitHub | `app/models/user_credential.py`, `app/services/revocation.py` |
| Your sessions, only as a hash | 7 days after they ended | `app/services/sessions.py` |
| Accounts and repositories with the app: numbers and names | no end | `app/models/installation.py`, `app/models/repository.py` |

If an administrator has closed CodeSage for new people and you have never signed in, nothing
of the last sign-in step is stored: no user, no token, no session
(`app/services/accounts.py`). GitHub still lists CodeSage among the apps you have
authorized, until you remove it there.

"No end" means: today nothing deletes it by itself. The worker deletes once an hour, so 30
days can be an hour more (`app/jobs/retention.py`), and longer if it does not run.

**Backups keep everything longer.** Nothing is deleted inside of a copy of the database. The
server makes one every night, encrypted, and keeps 14 (`infra/backup-postgres.sh`). So code
that was deleted after 30 days is in the backups for up to 14 more days, and longer in a
copy that somebody took away by hand. If a backup is ever restored, all consents end and
have to be given again, and an encrypted copy of the database before is kept for 30 days (`infra/after-restore.sql`, `docs/runbook.md`).

While a review runs, its code is in memory (`app/services/pull_reader.py`). ruff and
bandit get a copy in a temporary folder that is deleted afterwards
(`app/review/static_analysis.py`), and so does the sandbox (`app/sandbox/source.py`). After
a crash the folder of the sandbox can stay until the worker runs again
(`app/sandbox/__init__.py`).

## What the logs contain

Ids, numbers, durations, our own words for what happened, and the address that was called
at CodeSage. An error is logged with its type and place, without its text, because that
often quotes the data. Values whose name sounds like a secret or like code are removed
(`app/core/logging.py`). The web server in front keeps no access log
(`frontend/Caddyfile`).

Your network address is not stored by CodeSage. To count requests, Redis gets a value
that is calculated from it with a secret key and expires by itself
(`app/api/rate_limits.py`).

## If you withdraw consent

An administrator of the repository can do it in the dashboard. It also works while GitHub
cannot be reached, as long as the permission that CodeSage has stored is still fresh: 45
minutes by default (`app/services/consents.py`, `app/core/config.py`).

- **At once:** no new request for code, no new call to OpenAI, no new comment. A review
  that is running stops at its next step (`app/services/run_processing.py`). Tests in the
  sandbox are stopped within seconds (`app/sandbox/runner.py`).
- **Not stopped:** a request that is already on its way.
- **Not undone:** what OpenAI has received, and comments on GitHub. You can delete those
  yourself at GitHub.
- **Still kept:** everything in the table above, with the same times. Findings stay visible
  to everybody who may read the repository until their text is deleted after 30 days.
  Withdrawing does **not** delete them earlier.

## If you uninstall the app

As soon as GitHub's event has been processed (`app/services/installations.py`):

- All consents and approvals of the installation end. They do not come back if you
  install the app again.
- Nobody can see its repositories in CodeSage any more.
- The stored tokens for the installation are deleted. GitHub refuses them anyway.

**Still kept:** the same as above, with the same times: findings without their text after 30
days, the list of reviews, the cost, the consents, the names of the account and of the
repositories. Uninstalling deletes none of it by itself.

Suspending the app or removing one repository ends consent and approval in the same way.

Uninstalling the app and your own sign-in are two things. If you revoke the authorization of
CodeSage at GitHub (Settings, Applications), your stored tokens, your access and your
sessions are deleted or ended (`app/services/revocation.py`). The row with your number,
login, name and picture address stays.

## What is missing

- There is **no button and no command that deletes your account** or everything about one
  repository. Whoever runs the server would have to do it by hand in the database, and the
  audit log and the consents refuse to be deleted (`migrations/0005_audit_log.py`,
  `migrations/0006_repo_consents.py`).
- There is no export of your data.
- Names of accounts and repositories, and the list of reviews, have no end date.
