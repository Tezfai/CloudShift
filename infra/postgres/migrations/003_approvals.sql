-- The operator owns the schema. Separate append-only review state from telemetry.
BEGIN;
CREATE SCHEMA safety;
REVOKE ALL ON SCHEMA safety FROM PUBLIC;
CREATE TABLE safety.decisions (
    id uuid PRIMARY KEY,
    candidate_id text NOT NULL UNIQUE CHECK (candidate_id ~ '^[0-9a-f]{64}$'),
    review_id text NOT NULL UNIQUE CHECK (review_id ~ '^[0-9a-f]{64}$'),
    scan_id uuid NOT NULL,
    workload_id uuid NOT NULL,
    reviewer text NOT NULL CHECK (length(reviewer) BETWEEN 1 AND 64),
    action text NOT NULL CHECK (action IN ('approve-experiment', 'reject')),
    decided_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at timestamptz NOT NULL CHECK (expires_at > decided_at),
    ticket jsonb NOT NULL CHECK (jsonb_typeof(ticket) = 'object'),
    FOREIGN KEY (scan_id,workload_id) REFERENCES inventory.planning_evidence(scan_id,workload_id)
);
CREATE TABLE safety.consumed (
    id uuid PRIMARY KEY REFERENCES safety.decisions(id),
    consumed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
GRANT USAGE ON SCHEMA safety,inventory TO cloudshift_reviewer;
GRANT SELECT ON inventory.scans,inventory.workload_versions,inventory.planning_evidence
    TO cloudshift_reviewer;
GRANT SELECT, INSERT ON safety.decisions,safety.consumed TO cloudshift_reviewer;
COMMIT;
