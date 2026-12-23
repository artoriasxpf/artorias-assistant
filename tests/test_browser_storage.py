import sqlite3
from contextlib import closing

import pytest

from artorias_device.cur.migration import migrate
from artorias_device.cur.queue import DeviceQueue
from artorias_local_app.browser_service import bind_browser_state
from artorias_runtime.permissions import Permissions
from artorias_runtime.storage.sqlite import Store
from artorias_device.browser.schema import TABLES, initialize_browser_tables


def test_browser_migration_preserves_site_grants_and_screenshots(tmp_path):
    main = tmp_path / "app.sqlite"
    device = tmp_path / "cur.sqlite"
    store = Store(main)
    DeviceQueue(device)
    with store.tx() as db:
        initialize_browser_tables(db)
        db.execute("""INSERT INTO browser_site_grants (id,session_id,task_id,origin,created_at)
                      VALUES ('g','s','t','https://example.com','original')""")
        db.execute("""INSERT INTO browser_approval_intents (unit_id,call_id,intent_hash)
                      VALUES ('u','call','intent')""")
        db.execute("""INSERT INTO browser_screenshots (id,session_id,run_id,unit_id,sha256,png)
                      VALUES ('image','s','r','u','digest',X'0102')""")

    with pytest.raises(ValueError, match="migrate_cur_context"):
        bind_browser_state(store, device)

    migrate(device, main)
    migrate(device, main)
    assert not store.query("SELECT name FROM main.sqlite_master WHERE name LIKE 'browser_%'")
    state = bind_browser_state(store, device)
    assert state.query("SELECT id,created_at FROM browser_site_grants") == [
        {"id": "g", "created_at": "original"},
    ]
    assert state.query("SELECT intent_hash FROM browser_approval_intents") == [
        {"intent_hash": "intent"},
    ]
    assert state.query("SELECT png FROM browser_screenshots") == [{"png": b"\x01\x02"}]
    permissions = Permissions(store)
    assert [grant["id"] for grant in permissions.active_grants("s")] == ["g"]
    assert permissions.revoke("another-session", "g") == {"revoked": False}
    assert permissions.revoke("s", "g") == {"revoked": True}
    assert not permissions.active_grants("s")


def test_browser_migration_rolls_back_if_grant_identity_conflicts(tmp_path):
    main = tmp_path / "app.sqlite"
    device = tmp_path / "cur.sqlite"
    DeviceQueue(device)
    for path, grant_id in ((main, "old"), (device, "new")):
        with closing(sqlite3.connect(path)) as db, db:
            initialize_browser_tables(db)
            db.execute("""INSERT INTO browser_site_grants (id,session_id,task_id,origin)
                          VALUES (?,'s','t','https://example.com')""", (grant_id,))

    with pytest.raises(ValueError, match="Conflicting browser migration"):
        migrate(device, main)

    for path, grant_id in ((main, "old"), (device, "new")):
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT id FROM browser_site_grants").fetchall() == [(grant_id,)]
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert set(TABLES) <= tables
