-- Checkpoint before displaying a review. A restart cannot mint a second deadline.
BEGIN;
CREATE TABLE safety.review_checkpoints (
    review_id text PRIMARY KEY CHECK (review_id ~ '^[0-9a-f]{64}$'),
    candidate_id text NOT NULL UNIQUE CHECK (candidate_id ~ '^[0-9a-f]{64}$'),
    reviewer text NOT NULL CHECK (reviewer ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$'),
    scan_id uuid NOT NULL,
    workload_id uuid NOT NULL,
    ticket jsonb NOT NULL CHECK (jsonb_typeof(ticket) = 'object'),
    opened_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (scan_id,workload_id) REFERENCES inventory.planning_evidence(scan_id,workload_id),
    CHECK (ticket->>'candidate_id' IS NOT DISTINCT FROM candidate_id),
    CHECK (ticket->>'scan_id' IS NOT DISTINCT FROM scan_id::text),
    CHECK (ticket->>'workload_id' IS NOT DISTINCT FROM workload_id::text)
);
CREATE TABLE safety.review_cancellations (
    review_id text PRIMARY KEY REFERENCES safety.review_checkpoints,
    cancelled_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
GRANT SELECT, INSERT ON safety.review_checkpoints, safety.review_cancellations
    TO cloudshift_reviewer;
COMMIT;
