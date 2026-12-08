"""Device registrations and location associations shared by Cloud services."""
from artorias_shared.schema import rename_table, table_exists


def initialize_devices(db):
    migrated_devices = rename_table(db, 'cloud_devices', 'devices')
    if migrated_devices:
        db.execute('ALTER TABLE devices RENAME COLUMN owner TO owner_user_id')
    if rename_table(db, 'cloud_device_links', 'device_link_tickets'):
        db.execute('ALTER TABLE device_link_tickets RENAME COLUMN owner TO owner_user_id')
    rename_table(db, 'cloud_device_workspaces', 'device_workspace_access')
    db.executescript("""
        CREATE TABLE IF NOT EXISTS devices (
            id TEXT PRIMARY KEY, owner_user_id TEXT NOT NULL, name TEXT NOT NULL, credential_hash TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS device_link_tickets (
            ticket_hash TEXT PRIMARY KEY, owner_user_id TEXT NOT NULL, challenge TEXT NOT NULL, expires INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS device_workspace_access (
            workspace_id TEXT PRIMARY KEY, device_id TEXT NOT NULL, access TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS workspace_locations (
            id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('device_fs','cloud_storage')),
            root TEXT NOT NULL, blob_root TEXT NOT NULL, device_id TEXT REFERENCES devices(id)
        );
    """)
    columns = {row[1] for row in db.execute('PRAGMA table_info(workspace_locations)')}
    if 'device_id' not in columns:
        db.execute('ALTER TABLE workspace_locations ADD COLUMN device_id TEXT REFERENCES devices(id)')
    db.execute('CREATE INDEX IF NOT EXISTS workspace_locations_device ON workspace_locations(device_id)')
    legacy_owners = table_exists(db, 'device_location_owners')
    if migrated_devices or legacy_owners:
        db.execute("""UPDATE workspace_locations SET device_id=id WHERE device_id IS NULL AND kind='device_fs'
                      AND id IN (SELECT id FROM devices)""")
    if legacy_owners:
        db.execute('DROP TABLE device_location_owners')
