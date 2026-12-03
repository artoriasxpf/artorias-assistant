import asyncio
import json
import sqlite3
import pytest
from artorias_server.storage.sqlite import Store
from artorias_server.tasks.repository import TaskRepository
from artorias_server.runtime.checkpoints import SQLiteCheckpointProvider
from artorias_server.runtime.budget import check_budget


def test_legacy_schema_and_all_timestamps(tmp_path):
    path=tmp_path/'app.db'
    with sqlite3.connect(path) as c:
        c.execute('CREATE TABLE sessions(id TEXT PRIMARY KEY)')
        c.execute("INSERT INTO sessions VALUES('legacy')")
    db=Store(path)
    TaskRepository(db)
    first=db.query('SELECT * FROM sessions')[0]
    assert first['created_at'].endswith('Z') and first['updated_at']
    with db.tx() as c:
        c.execute("UPDATE sessions SET updated_at='2000-01-01T00:00:00Z' WHERE id='legacy'")
        c.execute("UPDATE sessions SET id='renamed' WHERE id='legacy'")
    second=db.query('SELECT * FROM sessions')[0]
    assert second['created_at']==first['created_at']
    assert second['updated_at']!='2000-01-01T00:00:00Z'
    for table in db.query("SELECT name FROM pragma_table_list WHERE schema='main' AND type='table' AND name NOT LIKE 'sqlite_%'"):
        columns={r['name'] for r in db.query('PRAGMA table_info('+table['name']+')')}
        assert {'created_at','updated_at'} <= columns
    for table in db.query("SELECT name FROM pragma_table_list WHERE schema='main' AND type IN ('virtual','shadow')"):
        columns={r['name'] for r in db.query('PRAGMA table_info('+table['name']+')')}
        assert {'created_at','updated_at'}.isdisjoint(columns)
    Store(path)
    assert db.query('SELECT * FROM sessions')[0]['created_at']==first['created_at']


def test_task_columns_grouped_on_fresh_database(tmp_path):
    from artorias_server.tasks.repository import TaskRepository
    db=Store(tmp_path/'app.sqlite')
    TaskRepository(db)
    columns=[r['name'] for r in db.query('PRAGMA table_info(tasks)')]
    assert columns[:6]==['id','session','source_task','goal','constraints','criteria']
    assert columns[-2:]==['created_at','updated_at']


def test_rename_legacy_task_table_preserves_records_and_schema_objects(tmp_path):
    path = tmp_path / 'app.sqlite'
    original = Store(path)
    TaskRepository(original)
    with original.tx() as c:
        c.execute("""INSERT INTO tasks(id,session,goal,constraints,criteria,status,revision)
                     VALUES('task-1','session-1','goal','{}','{}','open',7)""")
        expected = dict(c.execute("SELECT * FROM tasks").fetchone())
        c.execute('DROP TRIGGER tasks_timestamps_insert')
        c.execute('DROP TRIGGER tasks_timestamps_update')
        c.execute('ALTER TABLE tasks RENAME TO business_tasks')
        c.execute('CREATE TABLE task_reference(task TEXT REFERENCES business_tasks(id))')
        c.execute("INSERT INTO task_reference VALUES('task-1')")

    for _ in range(2):
        store = Store(path)
        TaskRepository(store)
        task_tables = store.query("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('tasks','business_tasks')")
        assert task_tables == [{'name': 'tasks'}]
        assert store.query('SELECT * FROM tasks') == [expected]
        assert store.query("SELECT name FROM pragma_index_list('tasks') WHERE name='task_session'")
        assert {r['name'] for r in store.query("SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='tasks'")} == {
            'tasks_timestamps_insert', 'tasks_timestamps_update',
        }
        assert store.query('PRAGMA foreign_key_check') == []


def test_checkpointer_timestamps(tmp_path):
    path=tmp_path/'checkpoints.db'
    async def run():
        async with SQLiteCheckpointProvider(path).open(): pass
    asyncio.run(run())
    with sqlite3.connect(path) as c:
        for table in ('checkpoints','writes'):
            assert {'created_at','updated_at'} <= {r[1] for r in c.execute(f'PRAGMA table_info({table})')}


def test_budget_rejects_oversized_tools():
    with pytest.raises(ValueError): check_budget({'tools':[{'description':'大'*100}]},limit=100)
    assert check_budget({'input':'hello'},limit=100)<100


def test_budget_preserves_call_pairs_and_paging_context():
    import json
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from artorias_server.runtime.budget import _fit_messages

    def call(name, call_id, args):
        return AIMessage(content='', tool_calls=[{'name': name, 'id': call_id, 'args': args}])

    def read_result(call_id, offset):
        return ToolMessage(name='project_read', tool_call_id=call_id, content=json.dumps({
            'path': 'notes.md', 'version': 'v1', 'offset': offset, 'next_offset': offset + 2000,
            'has_more': True, 'content': '长' * 1400,
        }, ensure_ascii=False))

    original = [HumanMessage(content='Summarize notes.md')]
    for index in range(49):
        call_id = f'read-{index}'
        original += [call('project_read', call_id, {'path': 'notes.md', 'offset': index * 2000}),
                     read_result(call_id, index * 2000)]
    original += [call('project_write', 'write', {'path': 'report.md', 'content': '字' * 15000}),
                 ToolMessage(name='project_write', tool_call_id='write', content='saved')]
    latest = read_result('latest', 98000)
    pending = call('project_authorize', 'pending', {'path': '/other', 'access': 'read'})
    original += [call('project_read', 'latest', {'path': 'notes.md'}), latest, pending]
    with pytest.raises(ValueError):
        check_budget({'messages': [message.model_dump() for message in original]}, 160000)

    fitted = _fit_messages(original, {}, 160000)
    check_budget({'messages': [message.model_dump() for message in fitted]}, 160000)
    assert fitted[0] is original[0] and fitted[-1] is pending and fitted[-2] is latest
    assert '长' * 1400 in original[2].content
    assert any('next_offset' in str(message.content) for message in fitted[1:-3])
    for index, message in enumerate(fitted[:-1]):
        if isinstance(message, AIMessage) and message.tool_calls:
            results = fitted[index + 1:index + 1 + len(message.tool_calls)]
            assert {result.tool_call_id for result in results} == {call['id'] for call in message.tool_calls}


def test_web_modules_served(tmp_path):
    from fastapi.testclient import TestClient
    from artorias_server.api.app import create_http_app
    db=Store(tmp_path/'app.db')
    from artorias_local_app.bootstrap import create_app
    client=TestClient(create_app(tmp_path))
    page=client.get('/')
    assert page.status_code==200 and 'type="module"' in page.text
    assert '<style>' not in page.text and '<script>' not in page.text
    for file in ('app.js','api.js','events.js','workspace.js','reload.js','markdown.js',
                 'reply-markdown.js','mermaid-frame.js','styles.css'):
        assert client.get('/static/'+('css/' if file.endswith('.css') else 'js/')+file).status_code==200
    parser = client.get('/static/js/vendor/markdown-it-15.0.3.mjs')
    assert parser.status_code == 200
    assert 'javascript' in parser.headers['content-type']
    diagram = client.get('/static/diagrams/mermaid.html')
    assert diagram.status_code == 200 and 'Content-Security-Policy' in diagram.text
    for asset in ('mermaid-12.4.1.min.js', 'highlight-11.12.0.mjs', 'markdown-it-footnote-4.0.0.mjs'):
        library = client.get('/static/js/vendor/' + asset)
        assert library.status_code == 200 and 'javascript' in library.headers['content-type']
    assert client.get('/api/sessions').status_code==401
