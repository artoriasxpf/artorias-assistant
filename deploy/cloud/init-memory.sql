-- Serialize database creation across concurrent launches on the same instance.
SELECT pg_advisory_lock(1902040711, 18766);
SELECT 'CREATE DATABASE artorias_memory OWNER artorias'
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = 'artorias_memory')
\gexec
SELECT pg_advisory_unlock(1902040711, 18766);
