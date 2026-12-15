-- PostgreSQL 17.  This migration creates a new isolated schema and imports
-- no tables or data from any previous application.
BEGIN;

CREATE SCHEMA IF NOT EXISTS quant_v1;

CREATE TABLE quant_v1.ledger_events (
    event_id uuid PRIMARY KEY,
    stream text NOT NULL CHECK (length(stream) > 0),
    idempotency_key text NOT NULL CHECK (length(idempotency_key) > 0),
    kind text NOT NULL CHECK (length(kind) > 0),
    occurred_at_ms bigint NOT NULL CHECK (occurred_at_ms >= 0),
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    content_hash char(64) NOT NULL CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (stream, idempotency_key)
);

CREATE INDEX ledger_events_stream_time_idx
    ON quant_v1.ledger_events (stream, occurred_at_ms, event_id);

CREATE OR REPLACE FUNCTION quant_v1.reject_ledger_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'ledger_events are immutable';
END;
$$;

CREATE TRIGGER ledger_events_immutable_update
BEFORE UPDATE ON quant_v1.ledger_events
FOR EACH ROW EXECUTE FUNCTION quant_v1.reject_ledger_mutation();

CREATE TRIGGER ledger_events_immutable_delete
BEFORE DELETE ON quant_v1.ledger_events
FOR EACH ROW EXECUTE FUNCTION quant_v1.reject_ledger_mutation();

CREATE TRIGGER ledger_events_immutable_truncate
BEFORE TRUNCATE ON quant_v1.ledger_events
FOR EACH STATEMENT EXECUTE FUNCTION quant_v1.reject_ledger_mutation();

CREATE TABLE quant_v1.strategy_identities (
    strategy_id text NOT NULL,
    version text NOT NULL,
    universe_hash char(64) NOT NULL CHECK (universe_hash ~ '^[0-9a-f]{64}$'),
    features_hash char(64) NOT NULL CHECK (features_hash ~ '^[0-9a-f]{64}$'),
    portfolio_hash char(64) NOT NULL CHECK (portfolio_hash ~ '^[0-9a-f]{64}$'),
    costs_hash char(64) NOT NULL CHECK (costs_hash ~ '^[0-9a-f]{64}$'),
    risk_hash char(64) NOT NULL CHECK (risk_hash ~ '^[0-9a-f]{64}$'),
    data_manifest_hash char(64) NOT NULL CHECK (data_manifest_hash ~ '^[0-9a-f]{64}$'),
    created_at_ms bigint NOT NULL CHECK (created_at_ms > 0),
    status text NOT NULL DEFAULT 'frozen' CHECK (status = 'frozen'),
    identity_hash char(64) PRIMARY KEY CHECK (identity_hash ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (strategy_id, version)
);

CREATE OR REPLACE FUNCTION quant_v1.reject_strategy_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'strategy_identities are immutable';
END;
$$;

CREATE TRIGGER strategy_identities_immutable_update
BEFORE UPDATE ON quant_v1.strategy_identities
FOR EACH ROW EXECUTE FUNCTION quant_v1.reject_strategy_mutation();

CREATE TRIGGER strategy_identities_immutable_delete
BEFORE DELETE ON quant_v1.strategy_identities
FOR EACH ROW EXECUTE FUNCTION quant_v1.reject_strategy_mutation();

CREATE TRIGGER strategy_identities_immutable_truncate
BEFORE TRUNCATE ON quant_v1.strategy_identities
FOR EACH STATEMENT EXECUTE FUNCTION quant_v1.reject_strategy_mutation();

CREATE TABLE quant_v1.research_runs (
    run_id uuid PRIMARY KEY,
    strategy_identity_hash char(64) NOT NULL REFERENCES quant_v1.strategy_identities(identity_hash),
    t0_ms bigint NOT NULL CHECK (t0_ms > 0),
    development_start_ms bigint NOT NULL,
    development_end_ms bigint NOT NULL,
    forward_start_ms bigint NOT NULL,
    forward_end_ms bigint NOT NULL,
    data_manifest_hash char(64) NOT NULL CHECK (data_manifest_hash ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (development_start_ms < development_end_ms
       AND development_end_ms = forward_start_ms
       AND forward_start_ms < forward_end_ms
       AND forward_end_ms = t0_ms)
);

CREATE OR REPLACE FUNCTION quant_v1.reject_research_run_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'research_runs are immutable';
END;
$$;

CREATE TRIGGER research_runs_immutable_update
BEFORE UPDATE ON quant_v1.research_runs
FOR EACH ROW EXECUTE FUNCTION quant_v1.reject_research_run_mutation();

CREATE TRIGGER research_runs_immutable_delete
BEFORE DELETE ON quant_v1.research_runs
FOR EACH ROW EXECUTE FUNCTION quant_v1.reject_research_run_mutation();

CREATE TRIGGER research_runs_immutable_truncate
BEFORE TRUNCATE ON quant_v1.research_runs
FOR EACH STATEMENT EXECUTE FUNCTION quant_v1.reject_research_run_mutation();

CREATE TABLE quant_v1.schema_migrations (
    version text PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

INSERT INTO quant_v1.schema_migrations(version) VALUES ('0001_initial');

COMMIT;
