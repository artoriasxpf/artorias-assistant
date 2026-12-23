from contextlib import closing
import sqlite3

from artorias_device.storage.journal import SQLiteWorkspaceJournal
from artorias_device.workspace.migration import migrate_workspace_journal
from artorias_local_app.bootstrap import create_app, create_workspace
from artorias_runtime.storage.sqlite import Store


def test_migrated_local_app_reads_and_writes_device_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv('ARTORIAS_CUR_ENABLED', '0')
    monkeypatch.setattr('artorias_local_app.bootstrap.load_dotenv', lambda: None)
    data = tmp_path / 'data'
    data.mkdir()
    main = data / 'app.sqlite'
    device = data / 'workspace.sqlite'
    store = Store(main)
    store.workspace_journal = SQLiteWorkspaceJournal(main)
    session = store.session()
    legacy = create_workspace(store, session)
    receipt = legacy.write('hello.txt', 'legacy')

    migrate_workspace_journal(main, device)
    migrate_workspace_journal(main, device)

    app = create_app(data, runtime_factory=lambda *_: object())
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        headers = {'x-artorias-token': client.get('/bootstrap').json()['token']}
        assert client.get(f'/api/sessions/{session}/file', params={'path': 'hello.txt'}, headers=headers).json() == {
            'content': 'legacy',
        }
        changes = client.get(f'/api/sessions/{session}/changes', headers=headers).json()
        assert changes[0]['id'] == receipt['change_id']

    with closing(sqlite3.connect(device)) as db:
        assert db.execute('SELECT id FROM workspace_operations').fetchall() == [(receipt['change_id'],)]
    assert not store.query("SELECT name FROM sqlite_master WHERE name='workspace_operations'")
