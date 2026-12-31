BEGIN;
CREATE TABLE safety.experiments (
    run_id text PRIMARY KEY CHECK (run_id ~ '^[a-f0-9]{64}$'),
    approval_id uuid NOT NULL UNIQUE REFERENCES safety.consumed(id),
    protocol_digest text NOT NULL CHECK (protocol_digest ~ '^[a-f0-9]{64}$'),
    setup jsonb NOT NULL CHECK (jsonb_typeof(setup) = 'object'),
    started_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE safety.trials (
    run_id text NOT NULL REFERENCES safety.experiments,
    ordinal integer NOT NULL CHECK (ordinal BETWEEN 0 AND 23),
    arm text NOT NULL CHECK (arm IN ('baseline','candidate')),
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (run_id, ordinal)
);
CREATE TABLE safety.trial_results (
    run_id text NOT NULL,
    ordinal integer NOT NULL,
    measurements jsonb NOT NULL CHECK (jsonb_typeof(measurements) = 'object'),
    cleaned_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (run_id,ordinal),
    FOREIGN KEY (run_id,ordinal) REFERENCES safety.trials
);
CREATE TABLE safety.outcomes (
    run_id text PRIMARY KEY REFERENCES safety.experiments,
    result jsonb NOT NULL CHECK (jsonb_typeof(result) = 'object'),
    finished_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
GRANT SELECT, INSERT ON safety.experiments, safety.trials, safety.trial_results,
    safety.outcomes TO cloudshift_reviewer;
COMMIT;
