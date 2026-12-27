-- Only the image's bootstrap user reads the temporary secret.
DO $bootstrap$
BEGIN
    EXECUTE format(
        'CREATE ROLE cloudshift_api LOGIN PASSWORD %L',
        pg_read_file('/run/secrets/api_password')
    );
    EXECUTE format(
        'CREATE ROLE cloudshift_inventory LOGIN PASSWORD %L',
        pg_read_file('/run/secrets/inventory_password')
    );
    EXECUTE format(
        'CREATE ROLE cloudshift_reviewer LOGIN PASSWORD %L',
        pg_read_file('/run/secrets/reviewer_password')
    );
END
$bootstrap$;

REVOKE ALL ON DATABASE cloudshift FROM PUBLIC;
GRANT CONNECT ON DATABASE cloudshift TO cloudshift_api, cloudshift_inventory, cloudshift_reviewer;
