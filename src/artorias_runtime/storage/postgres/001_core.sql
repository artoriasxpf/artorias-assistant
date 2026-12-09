-- Core records used by both command handling and run scheduling.
CREATE TABLE sessions (
    id text PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp()
);

CREATE TABLE session_owners (
    session text PRIMARY KEY REFERENCES sessions(id),
    principal text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp()
);
CREATE INDEX session_owner_lookup ON session_owners(principal, session);

CREATE TABLE runs (
    id text PRIMARY KEY,
    session text NOT NULL REFERENCES sessions(id),
    turn text NOT NULL,
    request_key text NOT NULL,
    input text NOT NULL,
    status text NOT NULL,
    position bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    UNIQUE(session, request_key),
    UNIQUE(session, id)
);

CREATE TABLE messages (
    id text PRIMARY KEY,
    session text NOT NULL REFERENCES sessions(id),
    run text,
    role text NOT NULL,
    content text NOT NULL,
    position bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    FOREIGN KEY(session, run) REFERENCES runs(session, id)
);
CREATE INDEX messages_session_order ON messages(session, position);

CREATE TABLE jobs (
    id text PRIMARY KEY,
    run text NOT NULL UNIQUE REFERENCES runs(id),
    status text NOT NULL,
    position bigint GENERATED ALWAYS AS IDENTITY UNIQUE,
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp()
);
CREATE INDEX queued_job_order ON jobs(position) WHERE status='queued';

CREATE TABLE runtime_leases (
    resource text PRIMARY KEY,
    run_id text NOT NULL REFERENCES runs(id),
    owner text NOT NULL,
    token text NOT NULL UNIQUE,
    expires timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp()
);
CREATE INDEX runtime_leases_run ON runtime_leases(run_id);
CREATE INDEX runtime_leases_expiry ON runtime_leases(expires);

CREATE SEQUENCE event_sequence AS bigint;
CREATE TABLE events (
    seq bigint PRIMARY KEY,
    session text NOT NULL REFERENCES sessions(id),
    run text,
    kind text NOT NULL,
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT transaction_timestamp(),
    FOREIGN KEY(session, run) REFERENCES runs(session, id)
);
ALTER SEQUENCE event_sequence OWNED BY events.seq;
CREATE INDEX event_session ON events(session, seq);
CREATE INDEX event_run_seq ON events(run, seq);

-- A subscriber must not advance past a lower uncommitted event in this session.
-- Allocate its sequence only after obtaining the transaction-scoped session lock.
CREATE FUNCTION assign_event_sequence() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM id FROM sessions WHERE id=NEW.session FOR NO KEY UPDATE;
    NEW.seq := nextval('event_sequence'::regclass);
    RETURN NEW;
END
$$;
CREATE TRIGGER assign_event_sequence BEFORE INSERT ON events
    FOR EACH ROW EXECUTE FUNCTION assign_event_sequence();

CREATE FUNCTION touch_updated_at() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.updated_at := clock_timestamp();
    RETURN NEW;
END
$$;
DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['sessions','session_owners','messages','runs','jobs','runtime_leases','events']
    LOOP
        EXECUTE format('CREATE TRIGGER touch_updated_at BEFORE UPDATE ON %I FOR EACH ROW EXECUTE FUNCTION touch_updated_at()', t);
    END LOOP;
END
$$;
