"""Database-owned spelling preparation and projection primitives.

The migration installs these in the public schema under the protected owner.
All routines that mutate protocol state have private execution by default.
"""

from server.services.spelling import NORMALIZE_SPELLING_SQL, SPELLING_FAMILY_KEY_SQL

SCHEMA_SQL = NORMALIZE_SPELLING_SQL + "\n" + SPELLING_FAMILY_KEY_SQL + """
CREATE TABLE public.spelling_registry (
    spelling text COLLATE "C" PRIMARY KEY,
    principal_id uuid REFERENCES public.principals(id),
    UNIQUE (spelling, principal_id)
);

CREATE TABLE public.spelling_claims (
    kind text NOT NULL CHECK (kind IN ('canonical', 'alias', 'role', 'live-seat', 'durable-seat')),
    source_id text COLLATE "C" NOT NULL,
    full_spelling text COLLATE "C" NOT NULL,
    spelling text COLLATE "C" NOT NULL,
    principal_id uuid NOT NULL,
    PRIMARY KEY (kind, source_id),
    FOREIGN KEY (spelling, principal_id)
        REFERENCES public.spelling_registry (spelling, principal_id),
    CHECK (full_spelling IS NOT DISTINCT FROM public.normalize_spelling(full_spelling)),
    CHECK (spelling = public.spelling_family_key(full_spelling))
);

CREATE INDEX spelling_claims_owner_idx ON public.spelling_claims (spelling, principal_id);

CREATE INDEX spelling_claims_login_probe_idx ON public.spelling_claims (full_spelling)
    WHERE kind IN ('canonical', 'alias');

CREATE TABLE public.spelling_preparation (
    xid xid8 PRIMARY KEY,
    route_keys text[] COLLATE "C" NOT NULL,
    owner_keys text[] COLLATE "C" NOT NULL,
    credential_ids uuid[],
    finished boolean NOT NULL DEFAULT false
);

CREATE FUNCTION public.lock_inbox_names(kind text, names text[]) RETURNS void
LANGUAGE plpgsql VOLATILE SET search_path = pg_catalog AS $$
DECLARE
    item text;
BEGIN
    FOR item IN SELECT DISTINCT name COLLATE "C" FROM unnest(names) AS n(name) ORDER BY 1
    LOOP
        PERFORM pg_advisory_xact_lock(hashtextextended('inbox-authz:' || kind || ':' || item, 0));
    END LOOP;
END;
$$;

CREATE FUNCTION public.prepare_spellings(own text[], routes text[]) RETURNS void
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    family text;
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'spelling_requires_read_committed';
    END IF;
    IF EXISTS (
        SELECT 1 FROM unnest(own || routes) AS keys(key)
        WHERE key IS NULL OR key COLLATE "C" IS DISTINCT FROM
              public.spelling_family_key(public.normalize_spelling(key))
    ) THEN
        RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'spelling_invalid';
    END IF;

    INSERT INTO public.spelling_preparation (xid, route_keys, owner_keys)
        VALUES (pg_current_xact_id(), own || routes, own)
        ON CONFLICT DO NOTHING;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'spelling_already_prepared';
    END IF;

    PERFORM public.lock_inbox_names('spelling', own || routes);
    FOR family IN SELECT DISTINCT key COLLATE "C" FROM unnest(own) AS keys(key) ORDER BY 1
    LOOP
        LOOP
            INSERT INTO public.spelling_registry (spelling, principal_id)
                VALUES (family, NULL) ON CONFLICT (spelling) DO NOTHING;
            PERFORM 1 FROM public.spelling_registry WHERE spelling = family FOR UPDATE;
            EXIT WHEN FOUND;
        END LOOP;
    END LOOP;
END;
$$;

CREATE FUNCTION public.require_spelling_prepared(full_key text, ownership boolean) RETURNS text
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    family text := public.spelling_family_key(full_key);
BEGIN
    IF family IS NULL THEN
        RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'spelling_invalid';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM public.spelling_preparation
        WHERE xid = pg_current_xact_id_if_assigned() AND NOT finished
          AND family COLLATE "C" = ANY (CASE WHEN ownership THEN owner_keys ELSE route_keys END)
    ) THEN
        RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'spelling_unprepared';
    END IF;
    RETURN family;
END;
$$;

CREATE FUNCTION public.prelock_spelling_credentials(ids uuid[]) RETURNS void
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    UPDATE public.spelling_preparation SET credential_ids = ids
    WHERE xid = pg_current_xact_id_if_assigned() AND NOT finished AND credential_ids IS NULL;
    IF NOT FOUND OR ids IS NULL OR array_position(ids, NULL::uuid) IS NOT NULL THEN
        RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'spelling_credentials_unprepared';
    END IF;
    PERFORM 1 FROM public.principal_keys WHERE id = ANY(ids) ORDER BY id FOR NO KEY UPDATE;
END;
$$;

CREATE FUNCTION public.finish_spellings() RETURNS void
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    keys text[];
BEGIN
    UPDATE public.spelling_preparation SET finished = true
        WHERE xid = pg_current_xact_id_if_assigned() AND NOT finished
        RETURNING owner_keys INTO keys;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'spelling_unprepared';
    END IF;
    DELETE FROM public.spelling_registry r
        WHERE r.spelling = ANY(keys)
          AND NOT EXISTS (SELECT 1 FROM public.spelling_claims c WHERE c.spelling = r.spelling);
END;
$$;

CREATE FUNCTION public.clear_spelling_preparation() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    DELETE FROM public.spelling_preparation WHERE xid = NEW.xid AND finished;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'spelling_unfinished';
    END IF;
    RETURN NULL;
END;
$$;

CREATE CONSTRAINT TRIGGER spelling_preparation_finished AFTER INSERT ON public.spelling_preparation
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.clear_spelling_preparation();

CREATE FUNCTION public.validate_spelling_claims() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    affected text[];
BEGIN
    IF TG_OP = 'INSERT' THEN
        affected := ARRAY[NEW.spelling];
    ELSIF TG_OP = 'DELETE' THEN
        affected := ARRAY[OLD.spelling];
    ELSE
        affected := ARRAY[OLD.spelling, NEW.spelling];
    END IF;
    IF EXISTS (
        SELECT 1 FROM public.spelling_registry r
        WHERE r.spelling = ANY(affected)
          AND (r.principal_id IS NULL OR NOT EXISTS (
              SELECT 1 FROM public.spelling_claims c
              WHERE (c.spelling, c.principal_id) = (r.spelling, r.principal_id)
          ))
    ) THEN
        RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'spelling_without_claim';
    END IF;
    RETURN NULL;
END;
$$;

CREATE CONSTRAINT TRIGGER spelling_registry_claim_required
    AFTER INSERT OR UPDATE OR DELETE ON public.spelling_registry
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.validate_spelling_claims();
CREATE CONSTRAINT TRIGGER spelling_claims_claim_required
    AFTER INSERT OR UPDATE OR DELETE ON public.spelling_claims
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION public.validate_spelling_claims();

CREATE FUNCTION public.put_spelling_claim(
    claim_kind text, source_identity text, full_key text, claimant uuid
) RETURNS void
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    family text := public.require_spelling_prepared(full_key, true);
BEGIN
    UPDATE public.spelling_registry SET principal_id = claimant
        WHERE spelling = family AND principal_id IS NULL;
    IF NOT EXISTS (
        SELECT 1 FROM public.spelling_registry WHERE spelling = family AND principal_id = claimant
    ) THEN
        RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'spelling_occupied';
    END IF;
    INSERT INTO public.spelling_claims (kind, source_id, full_spelling, spelling, principal_id)
        VALUES (claim_kind, source_identity, full_key, family, claimant)
        ON CONFLICT (kind, source_id) DO UPDATE SET
            full_spelling = EXCLUDED.full_spelling, spelling = EXCLUDED.spelling,
            principal_id = EXCLUDED.principal_id;
END;
$$;

REVOKE ALL ON public.spelling_registry, public.spelling_claims,
    public.spelling_preparation FROM PUBLIC;
REVOKE EXECUTE ON FUNCTION
    public.prepare_spellings(text[], text[]), public.require_spelling_prepared(text, boolean),
    public.finish_spellings(), public.prelock_spelling_credentials(uuid[]),
    public.clear_spelling_preparation(), public.validate_spelling_claims(),
    public.put_spelling_claim(text, text, text, uuid), public.lock_inbox_names(text, text[])
FROM PUBLIC;
"""

IDENTITY_TRIGGER_SQL = """
CREATE TABLE public.spelling_role_handover (
    xid xid8 PRIMARY KEY,
    role text COLLATE "C" NOT NULL,
    old_holder uuid NOT NULL,
    new_holder uuid NOT NULL
);
REVOKE ALL ON public.spelling_role_handover FROM PUBLIC;

CREATE FUNCTION public.require_spelling_owner_prepared(claimant uuid) RETURNS void
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    PERFORM public.require_spelling_prepared(
        (SELECT public.normalize_spelling(name) FROM public.principals WHERE id = claimant),
        false
    );
END;
$$;

CREATE FUNCTION public.project_identity_spelling() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    claim_kind text := TG_ARGV[0];
    old_source text;
    new_source text;
    old_full text;
    new_full text;
    old_owner uuid;
    new_owner uuid;
    family text;
BEGIN
    IF claim_kind = 'canonical' THEN
        IF TG_OP <> 'INSERT' THEN
            old_source := OLD.id::text;
            old_owner := OLD.id;
            old_full := public.normalize_spelling(OLD.name);
        END IF;
        IF TG_OP <> 'DELETE' THEN
            new_source := NEW.id::text;
            new_owner := NEW.id;
            new_full := public.normalize_spelling(NEW.name);
            IF TG_OP = 'UPDATE' AND OLD.name IS DISTINCT FROM NEW.name THEN
                RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'rename_unavailable';
            END IF;
        END IF;
    ELSIF claim_kind = 'alias' THEN
        IF TG_OP = 'UPDATE' AND (OLD.alias, OLD.id, OLD.principal_id, OLD.source)
                            IS NOT DISTINCT FROM (NEW.alias, NEW.id, NEW.principal_id, NEW.source) THEN
            RETURN NULL;
        END IF;
        IF TG_OP <> 'INSERT' THEN
            old_source := OLD.id::text;
            old_owner := OLD.principal_id;
            old_full := public.normalize_spelling(OLD.alias);
        END IF;
        IF TG_OP <> 'DELETE' THEN
            new_source := NEW.id::text;
            new_owner := NEW.principal_id;
            new_full := public.normalize_spelling(NEW.alias);
        END IF;
    ELSE
        IF TG_OP <> 'INSERT' THEN
            old_full := public.normalize_spelling(OLD.role);
            old_source := old_full;
            old_owner := OLD.holder_id;
        END IF;
        IF TG_OP <> 'DELETE' THEN
            new_full := public.normalize_spelling(NEW.role);
            new_source := new_full;
            new_owner := NEW.holder_id;
            IF NEW.holder IS DISTINCT FROM
                (SELECT name FROM public.principals WHERE id = new_owner)
            THEN
                RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'spelling_invalid_holder';
            END IF;
        END IF;
    END IF;

    IF claim_kind <> 'alias' AND TG_OP = 'UPDATE'
       AND (old_source, old_full, old_owner) IS NOT DISTINCT FROM (new_source, new_full, new_owner)
    THEN
        RETURN NULL;
    END IF;
    IF claim_kind = 'canonical' AND TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'rename_unavailable';
    END IF;

    IF TG_OP <> 'INSERT' THEN
        PERFORM public.require_spelling_prepared(old_full, true);
        IF claim_kind <> 'canonical' THEN
            PERFORM public.require_spelling_owner_prepared(old_owner);
        END IF;
    END IF;
    IF TG_OP <> 'DELETE' THEN
        family := public.require_spelling_prepared(new_full, true);
        IF claim_kind <> 'canonical' THEN
            PERFORM public.require_spelling_owner_prepared(new_owner);
        END IF;
    END IF;

    IF TG_OP <> 'INSERT' THEN
        DELETE FROM public.spelling_claims WHERE kind = claim_kind AND source_id = old_source;
    END IF;
    IF TG_OP = 'UPDATE' AND claim_kind = 'role' AND old_owner IS DISTINCT FROM new_owner THEN
        DELETE FROM public.spelling_role_handover
          WHERE xid = pg_current_xact_id() AND role = new_full AND old_full = new_full
            AND old_holder = old_owner AND new_holder = new_owner;
        IF NOT FOUND OR EXISTS (SELECT 1 FROM public.spelling_claims WHERE spelling = family) THEN
            RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'spelling_occupied';
        END IF;
        UPDATE public.spelling_registry SET principal_id = new_owner
            WHERE spelling = family AND principal_id = old_owner;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'spelling_occupied';
        END IF;
    END IF;
    IF TG_OP <> 'DELETE' THEN
        PERFORM public.put_spelling_claim(claim_kind, new_source, new_full, new_owner);
    END IF;
    RETURN NULL;
END;
$$;

CREATE FUNCTION public.handover(role_name text, new_holder uuid, expected_owner uuid, actor text)
RETURNS boolean
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    full_key text := public.normalize_spelling(role_name);
    family text := public.require_spelling_prepared(full_key, true);
    role_row public.address_roles%ROWTYPE;
    holder_name text;
BEGIN
    PERFORM public.require_spelling_owner_prepared(expected_owner);
    PERFORM public.require_spelling_owner_prepared(new_holder);
    SELECT * INTO role_row FROM public.address_roles r
        WHERE public.normalize_spelling(r.role) COLLATE "C" = full_key FOR UPDATE;
    IF NOT FOUND OR role_row.holder_id IS DISTINCT FROM expected_owner
        OR NOT EXISTS (
            SELECT 1 FROM public.spelling_registry r
            WHERE r.spelling = family AND r.principal_id = expected_owner
        )
    THEN
        RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'spelling_occupied';
    END IF;
    IF new_holder = expected_owner THEN
        RETURN false;
    END IF;
    SELECT name INTO STRICT holder_name FROM public.principals WHERE id = new_holder;
    INSERT INTO public.spelling_role_handover VALUES (pg_current_xact_id(), full_key, expected_owner, new_holder);
    UPDATE public.address_roles r SET holder_id = new_holder, holder = holder_name,
        assigned_at = now(), assigned_by = actor WHERE r.role = role_row.role;
    UPDATE public.address_role_history h SET ended_at = now()
        WHERE h.role = role_row.role AND h.ended_at IS NULL;
    INSERT INTO public.address_role_history (role, holder, assigned_by)
        VALUES (role_row.role, holder_name, actor);
    RETURN true;
END;
$$;

CREATE FUNCTION public.transfer_alias(
    full_alias text, alias_source text, new_holder uuid, expected_owner uuid
) RETURNS uuid
LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    full_key text := public.normalize_spelling(full_alias);
    family text := public.require_spelling_prepared(full_key, true);
    alias_row public.principal_aliases%ROWTYPE;
BEGIN
    PERFORM public.require_spelling_owner_prepared(expected_owner);
    PERFORM public.require_spelling_owner_prepared(new_holder);
    SELECT * INTO alias_row FROM public.principal_aliases a
        WHERE public.normalize_spelling(a.alias) COLLATE "C" = full_key AND a.source = alias_source
        FOR UPDATE;
    IF NOT FOUND OR alias_row.principal_id IS DISTINCT FROM expected_owner
       OR NOT EXISTS (
           SELECT 1 FROM public.spelling_registry r
           WHERE r.spelling = family AND r.principal_id = expected_owner
       )
    THEN
        RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'spelling_occupied';
    END IF;
    IF new_holder = expected_owner THEN
        RETURN alias_row.id;
    END IF;
    DELETE FROM public.principal_aliases WHERE id = alias_row.id;
    IF EXISTS (SELECT 1 FROM public.spelling_claims WHERE spelling = family) THEN
        RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'spelling_occupied';
    END IF;
    UPDATE public.spelling_registry SET principal_id = new_holder WHERE spelling = family;
    INSERT INTO public.principal_aliases (id, principal_id, alias, source)
        VALUES (alias_row.id, new_holder, alias_row.alias, alias_row.source);
    RETURN alias_row.id;
END;
$$;

CREATE TRIGGER project_canonical_spelling AFTER INSERT OR UPDATE OR DELETE ON public.principals
    FOR EACH ROW EXECUTE FUNCTION public.project_identity_spelling('canonical');
CREATE TRIGGER project_alias_spelling AFTER INSERT OR UPDATE OR DELETE ON public.principal_aliases
    FOR EACH ROW EXECUTE FUNCTION public.project_identity_spelling('alias');
CREATE TRIGGER project_role_spelling AFTER INSERT OR UPDATE OR DELETE ON public.address_roles
    FOR EACH ROW EXECUTE FUNCTION public.project_identity_spelling('role');

REVOKE EXECUTE ON FUNCTION
    public.require_spelling_owner_prepared(uuid), public.project_identity_spelling(),
    public.handover(text, uuid, uuid, text), public.transfer_alias(text, text, uuid, uuid)
FROM PUBLIC;
"""

SEAT_TRIGGER_SQL = """
CREATE FUNCTION public.seat_guard_fields(meta jsonb) RETURNS jsonb
LANGUAGE sql IMMUTABLE PARALLEL SAFE SET search_path = pg_catalog AS $$
    SELECT jsonb_build_array(
        meta->>'claimant_principal_id', meta->>'claimant_principal', meta->>'host',
        meta->>'inherited_mail_blocked', meta->>'session_key', meta->>'session_nonce',
        meta->>'session_credential_id', meta->'superseded_nonces', meta->>'provider',
        meta->>'lane', meta->>'runtime', meta->>'assigned_by'
    )
$$;

CREATE FUNCTION public.project_memory_spelling() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    old_seat boolean := TG_OP <> 'INSERT' AND OLD.scope = 'seat';
    new_seat boolean := TG_OP <> 'DELETE' AND NEW.scope = 'seat';
    old_presence boolean := TG_OP <> 'INSERT' AND OLD.scope = 'presence' AND OLD.key LIKE 'presence/%';
    new_presence boolean := TG_OP <> 'DELETE' AND NEW.scope = 'presence' AND NEW.key LIKE 'presence/%';
    old_project text;
    new_project text;
    full_key text;
    family text;
    reserved_owner uuid;
    durable public.seat_claimants%ROWTYPE;
    claimant_name text;
    durable_raw text;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        old_project := public.normalize_spelling(OLD.project);
    END IF;
    IF TG_OP <> 'DELETE' THEN
        new_project := public.normalize_spelling(NEW.project);
    END IF;
    IF old_project IS DISTINCT FROM new_project THEN
        IF old_project IS NOT NULL THEN
            PERFORM public.require_spelling_prepared(old_project, false);
        END IF;
        IF new_project IS NOT NULL THEN
            PERFORM public.require_spelling_prepared(new_project, false);
        END IF;
    END IF;
    IF (old_presence OR new_presence) AND (
        TG_OP <> 'UPDATE' OR (OLD.namespace, OLD.scope, OLD.key, OLD.user_id, OLD.project)
            IS DISTINCT FROM (NEW.namespace, NEW.scope, NEW.key, NEW.user_id, NEW.project)
    ) THEN
        IF old_presence THEN
            PERFORM public.require_spelling_prepared(public.normalize_spelling(substr(OLD.key, 10)), false);
        END IF;
        IF new_presence THEN
            PERFORM public.require_spelling_prepared(public.normalize_spelling(substr(NEW.key, 10)), false);
        END IF;
    END IF;
    IF NOT (old_seat OR new_seat) THEN
        RETURN NULL;
    END IF;
    IF old_seat AND new_seat AND
       (OLD.id, OLD.namespace, OLD.scope, OLD.key, OLD.user_id, OLD.project, OLD.claimant_id,
        public.seat_guard_fields(OLD.metadata))
       IS NOT DISTINCT FROM
       (NEW.id, NEW.namespace, NEW.scope, NEW.key, NEW.user_id, NEW.project, NEW.claimant_id,
        public.seat_guard_fields(NEW.metadata))
    THEN
        RETURN NULL;
    END IF;

    IF old_seat THEN
        PERFORM public.require_spelling_prepared(
            public.normalize_spelling(substr(OLD.key, 6)), OLD.claimant_id IS NOT NULL
        );
        IF OLD.claimant_id IS NOT NULL THEN
            PERFORM public.require_spelling_owner_prepared(OLD.claimant_id);
        END IF;
        DELETE FROM public.spelling_claims WHERE kind = 'live-seat' AND source_id = OLD.id::text;
    END IF;
    IF NOT new_seat THEN
        RETURN NULL;
    END IF;

    IF NEW.project IS NULL OR NEW.key NOT LIKE 'seat/%' THEN
        RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'spelling_invalid_seat';
    END IF;
    IF old_seat AND OLD.claimant_id IS NOT NULL AND OLD.claimant_id IS DISTINCT FROM NEW.claimant_id THEN
        RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'spelling_occupied';
    END IF;
    full_key := public.normalize_spelling(substr(NEW.key, 6));
    family := public.require_spelling_prepared(full_key, NEW.claimant_id IS NOT NULL);
    SELECT principal_id INTO reserved_owner FROM public.spelling_registry WHERE spelling = family;
    IF reserved_owner IS NOT NULL AND reserved_owner IS DISTINCT FROM NEW.claimant_id THEN
        RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'spelling_occupied';
    END IF;
    IF NEW.claimant_id IS NOT NULL THEN
        PERFORM public.require_spelling_owner_prepared(NEW.claimant_id);
        SELECT name INTO claimant_name FROM public.principals WHERE id = NEW.claimant_id;
    END IF;
    IF (NEW.metadata->>'claimant_principal_id') IS DISTINCT FROM NEW.claimant_id::text
       OR (NEW.metadata->>'claimant_principal') IS DISTINCT FROM claimant_name
    THEN
        RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'spelling_invalid_holder';
    END IF;

    IF NEW.claimant_id IS NOT NULL THEN
        PERFORM public.put_spelling_claim('live-seat', NEW.id::text, full_key, NEW.claimant_id);
    END IF;
    IF NEW.claimant_id IS NOT NULL OR NEW.metadata->>'inherited_mail_blocked' = 'true' THEN
        SELECT seat INTO durable_raw FROM public.seat_claimants
        WHERE namespace = NEW.namespace AND project = NEW.project
              AND public.normalize_spelling(seat) COLLATE "C" = full_key;
        INSERT INTO public.seat_claimants (namespace, seat, project, claimant, claimant_id, host, mail_blocked)
        VALUES (NEW.namespace, coalesce(durable_raw, substr(NEW.key, 6)), NEW.project,
                claimant_name, NEW.claimant_id,
                NEW.metadata->>'host', coalesce(NEW.metadata->>'inherited_mail_blocked' = 'true', false))
        ON CONFLICT (namespace, seat, project) DO UPDATE SET
            claimant = coalesce(EXCLUDED.claimant, seat_claimants.claimant),
            claimant_id = coalesce(EXCLUDED.claimant_id, seat_claimants.claimant_id),
            host = coalesce(EXCLUDED.host, seat_claimants.host),
            mail_blocked = EXCLUDED.mail_blocked OR seat_claimants.mail_blocked
        RETURNING * INTO durable;
        IF durable.claimant_id IS NOT NULL THEN
            PERFORM public.put_spelling_claim(
                'durable-seat', jsonb_build_array(durable.namespace, durable.project, durable.seat)::text,
                full_key, durable.claimant_id
            );
        END IF;
    END IF;
    RETURN NULL;
END;
$$;

DROP TRIGGER remember_seat_claimant ON public.memories;
DROP FUNCTION public.remember_seat_claimant();
CREATE TRIGGER project_memory_spelling AFTER INSERT OR UPDATE OR DELETE ON public.memories
    FOR EACH ROW EXECUTE FUNCTION public.project_memory_spelling();

-- The nested legacy audit trigger runs as this definer. Its fixed path must
-- resolve the audit and principal tables even when the caller has temp tables.
ALTER FUNCTION public.audit_session_key_deactivation() SET search_path = pg_catalog, public, pg_temp;

CREATE OR REPLACE FUNCTION public.revoke_displaced_session_key() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    child uuid := (OLD.metadata->>'session_credential_id')::uuid;
BEGIN
    IF TG_OP = 'UPDATE' AND
       (NEW.namespace, NEW.scope, NEW.user_id, NEW.project, NEW.key,
        NEW.metadata->>'session_key', NEW.metadata->>'session_nonce', NEW.metadata->>'session_credential_id')
       IS NOT DISTINCT FROM
       (OLD.namespace, OLD.scope, OLD.user_id, OLD.project, OLD.key,
        OLD.metadata->>'session_key', OLD.metadata->>'session_nonce', OLD.metadata->>'session_credential_id')
    THEN
        RETURN NULL;
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM public.spelling_preparation WHERE xid = pg_current_xact_id_if_assigned()
          AND NOT finished AND child = ANY(credential_ids)
    ) THEN
        RAISE EXCEPTION USING ERRCODE = 'P0001', MESSAGE = 'spelling_credentials_unprepared';
    END IF;
    UPDATE public.principal_keys SET active = false
    WHERE id = child AND kind = 'session' AND active
      AND bound_project = OLD.project AND bound_seat = substr(OLD.key, 6)
      AND bound_session_key = OLD.metadata->>'session_key'
      AND bound_nonce = OLD.metadata->>'session_nonce';
    RETURN NULL;
END;
$$;
CREATE OR REPLACE TRIGGER revoke_displaced_session_key AFTER UPDATE OR DELETE ON public.memories
    FOR EACH ROW WHEN (OLD.scope = 'seat' AND OLD.user_id = 'global'
        AND OLD.metadata->>'session_credential_id' IS NOT NULL)
    EXECUTE FUNCTION public.revoke_displaced_session_key();

CREATE FUNCTION public.guard_route_spelling() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    IF TG_TABLE_NAME = 'seat_homes' THEN
        IF TG_OP <> 'INSERT' THEN
            PERFORM public.require_spelling_prepared(public.normalize_spelling(OLD.seat), false);
        END IF;
        IF TG_OP <> 'DELETE' THEN
            PERFORM public.require_spelling_prepared(public.normalize_spelling(NEW.seat), false);
        END IF;
    ELSE
        IF TG_OP <> 'INSERT' THEN
            PERFORM public.require_spelling_prepared(public.normalize_spelling(OLD.old_name), false);
            PERFORM public.require_spelling_prepared(public.normalize_spelling(OLD.new_name), false);
        END IF;
        IF TG_OP <> 'DELETE' THEN
            PERFORM public.require_spelling_prepared(public.normalize_spelling(NEW.old_name), false);
            PERFORM public.require_spelling_prepared(public.normalize_spelling(NEW.new_name), false);
        END IF;
    END IF;
    RETURN NULL;
END;
$$;

CREATE TRIGGER guard_home_spelling AFTER INSERT OR UPDATE OR DELETE ON public.seat_homes
    FOR EACH ROW EXECUTE FUNCTION public.guard_route_spelling();
CREATE TRIGGER guard_project_alias_spelling AFTER INSERT OR UPDATE OR DELETE ON public.project_aliases
    FOR EACH ROW EXECUTE FUNCTION public.guard_route_spelling();

REVOKE EXECUTE ON FUNCTION
    public.seat_guard_fields(jsonb), public.project_memory_spelling(), public.guard_route_spelling(),
    public.revoke_displaced_session_key()
FROM PUBLIC;
"""
