-- Memories indexes. Autocommit only; never --single-transaction.
-- CREATE INDEX CONCURRENTLY IF NOT EXISTS.
-- Invalid indexes: DROP INDEX CONCURRENTLY, retry once, stop on a second
-- failure — run scripts/memories-indexes.py (startup uses the same apply
-- path when memories is empty). psql -f this file builds missing indexes
-- but cannot DROP CONCURRENTLY inside a DO block.
--
-- IDLE-CPU-1: ns_scope_uid_created lets inbox/wake `created_at > cursor`
-- walk the index instead of sorting the reader's whole inbox.
-- INBOX-HANDLED-SCAN-1: in_reply_to and thread_id lookups on listing.

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_memories_embedding_hnsw ON memories
    USING hnsw (embedding vector_cosine_ops) WITH (m=16, ef_construction=64);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_memories_key ON memories (key);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_memories_scope ON memories (scope);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_memories_seat_project ON memories (namespace, project)
    WHERE scope IN ('project-root', 'seat') AND project IS NOT NULL;
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_memories_user_id ON memories (user_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_memories_namespace ON memories (namespace);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_memories_ns_scope_uid ON memories (namespace, scope, user_id);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_memories_ns_scope_uid_base
    ON memories (namespace, scope, lower(split_part(user_id, '@', 1)));
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_memories_ns_scope_uid_created
    ON memories (namespace, scope, user_id, created_at DESC);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_memories_ns_scope_in_reply_to
    ON memories (namespace, scope, (metadata->>'in_reply_to'));
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_memories_ns_scope_thread
    ON memories (namespace, scope, (metadata->>'thread_id'));
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_memories_search_text_trgm ON memories
    USING gin (search_text gin_trgm_ops);
CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_memories_expires_at ON memories (expires_at)
    WHERE expires_at IS NOT NULL;
