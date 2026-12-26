-- A new scan without matching evidence must never reuse an older observation.
BEGIN;
CREATE TABLE inventory.planning_evidence (
    scan_id uuid NOT NULL,
    workload_id uuid NOT NULL,
    evidence_id text NOT NULL CHECK (evidence_id ~ '^[0-9a-f]{64}$'),
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    PRIMARY KEY (scan_id, workload_id),
    FOREIGN KEY (scan_id, workload_id)
        REFERENCES inventory.workload_versions(scan_id, workload_id)
);
GRANT SELECT ON inventory.planning_evidence TO cloudshift_api;
GRANT SELECT, INSERT ON inventory.planning_evidence TO cloudshift_inventory;
COMMIT;
