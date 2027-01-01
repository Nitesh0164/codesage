-- After a backup was restored and BEFORE anything is started again (docs/runbook.md,
-- "Restoring a backup"). A backup brings back what was ended since: a consent that was
-- withdrawn, sessions, approvals, an emergency stop that was not on yet, and less spending
-- than there was. So everything is closed here, and people open it again.
--
-- One transaction, with every trigger on. It can be run as often as you like.

BEGIN;

-- Everything that spends money or runs code. A stop that came with the backup gets a new
-- time and this reason, so nobody lifts it who thinks of the old one.
UPDATE app_settings
   SET ai_emergency_stop = true,
       ai_emergency_stopped_at = now(),
       ai_emergency_stop_reason = 'a backup was restored, see docs/runbook.md',
       ai_enabled = false,
       sandbox_enabled = false,
       signups_enabled = false,
       updated_at = now();

-- Everybody signs in again.
UPDATE sessions SET revoked_at = greatest(now(), created_at) WHERE revoked_at IS NULL;

-- What somebody revoked at GitHub since, or lost there. CodeSage asks GitHub again after
-- the next sign-in. Until then nobody sees a repository.
DELETE FROM user_credentials;
DELETE FROM repo_access;
UPDATE users SET access_synced_at = NULL WHERE access_synced_at IS NOT NULL;

-- Nobody knows which consents were withdrawn since. None counts, and it has to be given
-- again. The reason is the one CodeSage itself writes for a consent that
-- agreements_void_until makes void; there is none of its own for a backup.
UPDATE repo_consents
   SET revoked_at = greatest(now(), granted_at), revoke_reason = 'repository_removed'
 WHERE revoked_at IS NULL;

UPDATE repositories
   SET reviews_enabled = false,
       sandbox_approved = false,
       reviews_disabled_at = now(),
       agreements_void_until = greatest(agreements_void_until, now()),
       updated_at = now();

-- The limits of this UTC day and month go down to what the books say was spent, so there
-- is no room for a call. (The spending cannot be raised instead: PostgreSQL holds it
-- against the sum of the reservations.) A limit never goes up again within its period, so
-- NOTHING CAN BE SPENT BEFORE THE NEXT UTC MONTH. The smallest amount stands for zero,
-- which a limit cannot be.
INSERT INTO budget_periods AS b (scope, period, starts_on, limit_usd)
SELECT 'global', p.period, date_trunc(p.period, now() AT TIME ZONE 'UTC')::date, 0.00000001
  FROM (VALUES ('month'), ('day')) AS p (period)
    ON CONFLICT ON CONSTRAINT uq_budget_periods_scope_period_starts_on_account
    DO UPDATE SET limit_usd = least(b.limit_usd, greatest(b.spent_usd, 0.00000001));

-- The proof. If one thing is still open, nothing of the above is kept.
DO $$
BEGIN
    IF (SELECT count(*) FROM app_settings
         WHERE ai_emergency_stop AND NOT ai_enabled AND NOT sandbox_enabled
           AND NOT signups_enabled) <> 1
       OR EXISTS (SELECT 1 FROM sessions WHERE revoked_at IS NULL)
       OR EXISTS (SELECT 1 FROM user_credentials)
       OR EXISTS (SELECT 1 FROM repo_access)
       OR EXISTS (SELECT 1 FROM users WHERE access_synced_at IS NOT NULL)
       OR EXISTS (SELECT 1 FROM repo_consents WHERE revoked_at IS NULL)
       OR EXISTS (SELECT 1 FROM repositories WHERE reviews_enabled OR sandbox_approved)
       OR (SELECT count(*) FROM budget_periods
            WHERE scope = 'global'
              AND starts_on = date_trunc(period, now() AT TIME ZONE 'UTC')::date
              AND limit_usd <= greatest(spent_usd, 0.00000001)) <> 2 THEN
        RAISE EXCEPTION 'after-restore: something is still open, nothing was changed';
    END IF;
END;
$$;

COMMIT;
