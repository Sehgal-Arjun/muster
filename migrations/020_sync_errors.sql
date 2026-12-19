-- Why a source is not syncing, kept beside where it got to.
--
-- A month of mail once went missing in silence: the sync was stuck, and nothing
-- that could have said so was recorded anywhere a person looks. `error_kind` is
-- 'auth' when only the account's owner can fix it and 'other' when the next run
-- may well succeed, because those two ask for completely different things.
ALTER TABLE sync_state ADD COLUMN error TEXT;
ALTER TABLE sync_state ADD COLUMN error_kind TEXT;
ALTER TABLE sync_state ADD COLUMN error_at TEXT;
