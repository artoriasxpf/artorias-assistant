"""Execution status and artifact reads through the configured Runner route."""
import hashlib
from pathlib import Path

import httpx

from artorias_shared.workspace import ConnectorUnavailable
from ..storage.executions import ExecutionRepository


class ExecutionQueries:
    def __init__(self, store, data, workspaces, runner_for=None):
        self.store = store
        self.data = Path(data)
        self.workspaces = workspaces
        self.runner_for = runner_for

    def row_for(self, session, execution_id):
        self.store.require(session)
        row = ExecutionRepository(self.store).get(execution_id)
        if not row or row['session_id'] != session:
            raise KeyError(execution_id)
        return row

    def runner(self, row):
        plan = row['plan']
        return self.runner_for(plan['kind'], plan['location_id']) if self.runner_for else None

    async def status(self, session, execution_id):
        row = self.row_for(session, execution_id)
        if row['status'] == 'running' and 'runner' in row['plan'] and (runner := self.runner(row)):
            try:
                result = await runner.status(execution_id)
            except (httpx.HTTPError, KeyError, PermissionError, ValueError):
                return {'id': execution_id, 'status': 'unknown', 'result': {'error': '暂时无法联系执行器'}}
            status = result['execution_status']
            if status not in ('running', 'prepared', 'unknown'):
                ExecutionRepository(self.store).save(execution_id, 'completed', result)
                status = 'completed'
            return {'id': execution_id, 'status': status, 'result': result}
        return {'id': execution_id, 'status': row['status'], 'result': row['result']}

    def logs(self, session, execution_id):
        row = self.row_for(session, execution_id)
        if 'runner' in row['plan']:
            result = row['result'] or {}
            return {'text': 'STDOUT\n' + result.get('stdout_tail', '') + '\nSTDERR\n' + result.get('stderr_tail', '')}
        path = self.data / 'executions' / row['id'] / 'logs.txt'
        if not path.is_file():
            raise FileNotFoundError(execution_id)
        return {'path': path}

    def artifact(self, session, execution_id, ref):
        row = self.row_for(session, execution_id)
        result = row['result'] or {}
        item = next((item for item in result.get('artifacts', ()) if item['id'] == ref and item['action'] == 'write'), None)
        if item is None:
            raise KeyError(ref)
        if any(published['artifact_id'] == ref for published in result.get('published', ())):
            return {'published': self.workspaces.artifact(session, ref, expected=item['sha256'])}
        if 'runner' in row['plan']:
            runner = self.runner(row)
            if not runner or not hasattr(runner, 'fetch'):
                raise ConnectorUnavailable('执行器未连接')
            content = runner.fetch(row['id'], 'artifacts/' + item['id'])
            if hashlib.sha256(content).hexdigest() != item['sha256']:
                raise ValueError('远程产物校验失败')
            return {'content': content}
        return {'path': self.data / 'executions' / row['id'] / 'artifacts' / item['id'],
                'filename': Path(item['path']).name}
