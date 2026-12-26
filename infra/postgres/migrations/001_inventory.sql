-- Run once as the schema owner. Application roles never own inventory objects.
BEGIN;
CREATE SCHEMA inventory;
REVOKE ALL ON SCHEMA inventory FROM PUBLIC;

CREATE TABLE inventory.clusters (
    id uuid PRIMARY KEY,
    name text NOT NULL
);

CREATE TABLE inventory.workloads (
    id uuid PRIMARY KEY,
    cluster_id uuid NOT NULL REFERENCES inventory.clusters(id),
    namespace text NOT NULL,
    name text NOT NULL,
    deployment_uid uuid NOT NULL,
    UNIQUE (cluster_id, deployment_uid),
    UNIQUE (cluster_id, namespace, id)
);

-- Retain empty scans as well. A deleted Deployment must disappear from the latest list.
CREATE TABLE inventory.scans (
    id uuid PRIMARY KEY,
    cluster_id uuid NOT NULL REFERENCES inventory.clusters(id),
    namespace text NOT NULL,
    collected_at timestamptz NOT NULL,
    payload_digest text NOT NULL CHECK (payload_digest ~ '^[0-9a-f]{64}$'),
    UNIQUE (cluster_id, namespace, id)
);
CREATE INDEX scans_latest ON inventory.scans (cluster_id, namespace, collected_at DESC, id DESC);

CREATE TABLE inventory.workload_versions (
    scan_id uuid NOT NULL,
    cluster_id uuid NOT NULL,
    namespace text NOT NULL,
    workload_id uuid NOT NULL,
    resource_version text NOT NULL CHECK (resource_version <> ''),
    manifest_digest text NOT NULL CHECK (manifest_digest ~ '^[0-9a-f]{64}$'),
    details jsonb NOT NULL CHECK (jsonb_typeof(details) = 'object'),
    PRIMARY KEY (scan_id, workload_id),
    FOREIGN KEY (cluster_id, namespace, scan_id)
        REFERENCES inventory.scans(cluster_id, namespace, id),
    FOREIGN KEY (cluster_id, namespace, workload_id)
        REFERENCES inventory.workloads(cluster_id, namespace, id)
);
CREATE INDEX versions_workload ON inventory.workload_versions (workload_id, scan_id);

GRANT USAGE ON SCHEMA inventory TO cloudshift_api, cloudshift_inventory;
GRANT SELECT ON ALL TABLES IN SCHEMA inventory TO cloudshift_api, cloudshift_inventory;
GRANT INSERT ON ALL TABLES IN SCHEMA inventory TO cloudshift_inventory;
COMMIT;
