import json
from pathlib import Path
import runpy

from artorias_memory_service.memory.storage import MemoryDatabase
from artorias_runtime.integrations.memory.sources import ScopeResolver
from artorias_runtime.storage.sqlite import Store


def test_backfill_preserves_summary_prefix_and_reorders_only_uncovered_runs(tmp_path, monkeypatch):
    script = Path(__file__).resolve().parents[1] / 'scripts' / 'backfill_session_memory.py'
    backfill = runpy.run_path(str(script))['backfill']
    store = Store(tmp_path / 'app.sqlite')
    memory = MemoryDatabase(tmp_path / 'memory.sqlite')
    session = store.session()

    def finish(key, enable, status='completed'):
        monkeypatch.setenv('ARTORIAS_MEMORY_ENABLED', enable)
        run = store.submit(session, key, key)
        store.finish(dict(run, session=session), status, 'reply' if status == 'completed' else None)
        return run['id']

    older = finish('older', '0')
    covered = finish('covered', '1')
    missing = finish('missing', '0')
    newest = finish('newest', '1')
    finish('failed', '0', status='failed')
    monkeypatch.setenv('ARTORIAS_MEMORY_ENABLED', '1')
    scope = ScopeResolver(store).resolve(session)
    key = scope['source'], scope['owner'], session
    prefix, = store.query('SELECT * FROM interaction_commits WHERE ordinal=1')
    with memory.transaction(write=True) as db:
        db.execute('INSERT INTO memory_summary_jobs(source,owner,session,target,settled) VALUES(?,?,?,2,2)', key)
        db.execute("""INSERT INTO memory_session_summaries(source,owner,session,covered_ordinal,version,body)
            VALUES(?,?,?,1,3,'{}')""", key)

    with store.snapshot() as db, memory.transaction() as mem:
        assert backfill(db, mem, session) == (2, 1)
    assert len(store.query('SELECT * FROM interaction_commits')) == 2

    with store.tx() as db, memory.transaction() as mem:
        assert backfill(db, mem, session, apply=True) == (2, 1)
    commits = store.query('SELECT * FROM interaction_commits ORDER BY ordinal')
    assert commits[0] == prefix
    assert [row['run'] for row in commits] == [covered, older, missing, newest]
    assert [row['ordinal'] for row in commits] == [1, 2, 3, 4]
    events = [json.loads(row['payload']) for row in store.query('SELECT payload FROM memory_outbox ORDER BY rowid')]
    assert [event['ordinal'] for event in events] == [1, 2, 4]
    assert events[-1]['ref']['run'] == newest
    with store.tx() as db, memory.transaction() as mem:
        assert tuple(mem.execute('SELECT covered_ordinal,version FROM memory_session_summaries').fetchone()) == (1, 3)
        assert backfill(db, mem, session, apply=True) == (0, 1)
