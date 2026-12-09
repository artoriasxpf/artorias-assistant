CREATE OR REPLACE FUNCTION unixepoch() RETURNS bigint LANGUAGE sql VOLATILE AS $$
    SELECT floor(extract(epoch FROM clock_timestamp()))::bigint
$$;

CREATE OR REPLACE FUNCTION runtime_utc() RETURNS text LANGUAGE sql VOLATILE AS $$
    SELECT to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"')
$$;

CREATE OR REPLACE FUNCTION json_valid(value text) RETURNS boolean LANGUAGE plpgsql IMMUTABLE AS $$
BEGIN
    PERFORM value::jsonb;
    RETURN true;
EXCEPTION WHEN invalid_text_representation THEN
    RETURN false;
END
$$;

CREATE OR REPLACE FUNCTION json_type(value text) RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT jsonb_typeof(value::jsonb)
$$;

CREATE OR REPLACE FUNCTION json_extract(value text, path text) RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE item WHEN 'true'::jsonb THEN '1' WHEN 'false'::jsonb THEN '0'
                   WHEN 'null'::jsonb THEN NULL ELSE item #>> '{}' END
      FROM (SELECT value::jsonb #> string_to_array(substr(path,3),'.') AS item) AS extraction
$$;

CREATE OR REPLACE FUNCTION runtime_timestamps() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        NEW.created_at := coalesce(nullif(NEW.created_at,''), runtime_utc());
        NEW.updated_at := coalesce(nullif(NEW.updated_at,''), NEW.created_at);
    ELSIF NEW.updated_at = OLD.updated_at THEN
        NEW.updated_at := runtime_utc();
    END IF;
    RETURN NEW;
END
$$;
