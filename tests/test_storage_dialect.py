import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from artorias_api.catalog_api import ModelForm, save_model
from artorias_api.user_app import user_app
from artorias_cloud_app.accounts import CloudAccounts
from artorias_runtime.application.service import AssistantService
from artorias_runtime.application.user_sessions import UserCommands
from artorias_runtime.model_provider.user_credentials import UserModelCredentials
from artorias_runtime.storage.sqlite import Store
from artorias_runtime.storage.timeline import historical_work
from artorias_runtime.tools.schemas.work import WorkProposal
from artorias_runtime.work import repository as work


@pytest.fixture(params=['sqlite', 'postgres'])
def store(request, tmp_path):
    path = tmp_path/'app.sqlite'
    if request.param == 'sqlite':
        yield Store(path, seed_provider_keys=False)
        return

    dsn = os.getenv('ARTORIAS_TEST_POSTGRES_DSN')
    if not dsn:
        pytest.skip('ARTORIAS_TEST_POSTGRES_DSN not configured')
    import psycopg
    from psycopg import sql
    from artorias_runtime.storage.postgres.store import PostgresStore

    schema = 'test_dialect_' + uuid4().hex
    try:
        yield PostgresStore(dsn, path, schema=schema, seed_provider_keys=False)
    finally:
        with psycopg.connect(dsn, autocommit=True) as conn:
            conn.execute(sql.SQL('DROP SCHEMA IF EXISTS {} CASCADE').format(sql.Identifier(schema)))


def test_cloud_message_uses_default_or_selected_model(store, monkeypatch):
    monkeypatch.setenv('ARTORIAS_PROVIDER_VAULT_SECRET', 'test-secret-'*4)
    accounts = CloudAccounts(store, 'account-secret')
    credentials = UserModelCredentials(store)
    form = ModelForm(model='alpha', protocol='chat_completions', context_window_tokens=16000,
                     max_output_tokens=2048, body_mode='json_schema', tool_mode='strict',
                     supports_reasoning=True, reasoning_levels=['high', 'low'])
    with store.tx() as db:
        db.execute('INSERT INTO model_provider(id,name,base_url,api_key) VALUES(?,?,?,?)',
                   ('test', 'Test', 'https://example.test', ''))
        save_model(db, 'test', form, 'alpha')
        save_model(db, 'test', form.model_copy(update={'model': 'beta'}), 'beta')
    used = []
    commands = UserCommands(store, AssistantService(store),
                            before_submit=lambda _, sid: used.append(credentials.model(sid)['model_id']))
    app = user_app(commands, accounts)
    app.include_router(accounts.router())
    with TestClient(app) as client:
        account = client.post('/api/auth/register', json={
            'username': 'dialect', 'email': 'dialect@example.com', 'password': 'test-password',
        }).raise_for_status().json()
        user = account['user']['id']
        credentials.save(user, 'test', 'fake-provider-key')
        headers = {'Authorization': f"Bearer {account['access_token']}"}
        sid = client.post('/api/sessions', headers=headers).raise_for_status().json()['id']
        for request_key, expected in [('first', 'alpha'), ('second', 'beta')]:
            if expected == 'beta':
                credentials.select(user, sid, 'beta', 'high')
            client.post(f'/api/sessions/{sid}/messages', headers=headers, json={
                'text': 'Hello', 'request_key': request_key,
            }).raise_for_status()
        assert used == ['alpha', 'beta']
        with store.tx() as db:
            save_model(db, 'test', form.model_copy(update={'model': 'beta', 'reasoning_levels': ['low']}), 'beta')
        assert credentials.model(sid)['reasoning_level'] is None


def test_work_plan_dependencies_review_and_history(store):
    session = store.session()
    run = dict(store.submit(session, 'Read and summarize', 'plan'), session=session)
    proposal = WorkProposal.model_validate({
        'units': [{'key': 'read', 'goal': 'Read documents', 'output': 'notes'},
                  {'key': 'summarize', 'goal': 'Summarize notes', 'output': 'summary', 'depends_on': ['read']}],
        'combine': 'Deliver the summary',
    })
    step = 'step'
    with store.tx() as db:
        db.execute('INSERT INTO execution_steps(id,origin_run,step_key) VALUES(?,?,?)', (step, run['id'], 'plan'))
        root = work._add_unit(db, step, 'root', '')
        work.install(db, step, root, proposal)
        db.execute("UPDATE runs SET status='work_active' WHERE id=?", (run['id'],))
        db.execute('INSERT INTO execution_limits(step_id,call_limit) VALUES(?,?)', (step, 10))
        attempt = work.claim(db)
    assert store.query('SELECT name FROM execution_units WHERE id=?', (attempt['unit_id'],)) == [{'name': 'read'}]

    def update(facts, reason):
        facts['rounds'] = facts.get('rounds', 0) + 1
        return reason, reason

    assert work.record_plan_review(store, attempt, 'first', lambda facts: update(facts, None)) is None
    assert work.record_plan_review(store, attempt, 'second', lambda facts: update(facts, 'size')) == 'size'
    assert work.record_plan_review(store, attempt, 'third', lambda facts: update(facts, 'size')) is None

    store.emit(session, run['id'], 'work.plan.created', {'plan_id': step, 'steps': '[string]'})
    with store.snapshot() as db:
        assert historical_work(db, session, run['id'])[0]['payload']['plan_id'] == step
    store.emit(session, run['id'], 'work.plan.updated', {'plan_id': step, 'steps': []})
    with store.snapshot() as db:
        assert historical_work(db, session, run['id']) == []
