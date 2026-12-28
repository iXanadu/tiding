-- Run with psql -v ON_ERROR_STOP=1 -f scripts/role-mail-indexes.sql.
-- Use autocommit. Never use --single-transaction.
DO $$
DECLARE invalid_index text;
BEGIN
    SELECT c.relname INTO invalid_index
    FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
    WHERE i.indrelid = 'public.memories'::regclass AND NOT i.indisvalid
      AND c.relname IN ('role_mail_inbox_recipient', 'role_mail_inbox_sent_occupancy')
    LIMIT 1;
    IF invalid_index IS NOT NULL THEN
        RAISE EXCEPTION 'Invalid role-mail index %. Drop it concurrently before retrying.', invalid_index;
    END IF;
END;
$$;

CREATE INDEX CONCURRENTLY IF NOT EXISTS role_mail_inbox_recipient
    ON memories (namespace, (metadata->>'recipient_role_occupancy_id'))
    WHERE scope = 'inbox' AND metadata->>'recipient_role_occupancy_id' IS NOT NULL;
CREATE INDEX CONCURRENTLY IF NOT EXISTS role_mail_inbox_sent_occupancy
    ON memories (namespace, (metadata->>'sender_role_occupancy_id'))
    WHERE scope = 'inbox' AND metadata->>'sender_role_occupancy_id' IS NOT NULL;
