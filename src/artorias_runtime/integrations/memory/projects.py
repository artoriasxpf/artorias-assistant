"""User-confirmed project boundaries and execution-scoped memory selection."""

import asyncio
import hashlib
import json
from pathlib import Path

from artorias_shared.ids import uid
from artorias_shared.workspace import ConnectorUnavailable, UnsupportedCapability
from .client import Unavailable
from .sources import ScopeResolver

UNAVAILABLE = (*Unavailable, KeyError, ValueError, PermissionError, OSError,
               ConnectorUnavailable, UnsupportedCapability)
_EMPTY = {'auto': None, 'searches': {}, 'reads': {}, 'read_count': 0, 'injected': [], 'used_tokens': 0}


class ProjectMemory:
    def __init__(self, store, client, workspace_factory):
        self.store, self.client, self.workspace_factory = store, client, workspace_factory
        self.scope = ScopeResolver(store)

    def _owner(self, run):
        scope = self.scope.resolve(run['session'], run=run['id'], task=run.get('task_id'))
        return {key: scope[key] for key in ('source', 'owner')}

    @staticmethod
    def _target(ws, path):
        workspace, target = ws._target(path, directory=True)
        ws._authorize(workspace, target, 'read', directory=True)
        return workspace, target

    def _match(self, ws, owner, path):
        workspace, target = self._target(ws, path)
        rows = self.store.query('SELECT * FROM memory_projects WHERE owner=? AND location=?',
                                (owner, workspace['location_id']))
        project = max((row for row in rows if target.is_relative_to(Path(row['root']))),
                      key=lambda row: len(Path(row['root']).parts), default=None)
        if project:
            registered = ws.catalog.get(project['workspace'])
            root = Path(project['root'])
            if registered['location_id'] != project['location'] or not root.is_relative_to(Path(registered['root'])):
                raise PermissionError('Project registration no longer matches its workspace')
            ws._authorize(registered, root, 'read', directory=True)
        return project

    async def apply(self, run):
        text = run['input'].strip()
        if text != '/project' and not text.startswith('/project '):
            return None
        try:
            return await asyncio.to_thread(self._apply, run, text)
        except UNAVAILABLE:
            return '项目记忆请求未完成。请检查目录授权、登记状态和 Memory 服务后重试。'

    def _apply(self, run, text):
        action, _, arguments = text[len('/project'):].strip().partition(' ')
        path, separator, value = arguments.partition(' :: ')
        path, value = path.strip(), value.strip()
        with self.store.tx() as db:
            message = db.execute('''SELECT id FROM messages WHERE run=? AND session=? AND role='user'
                ORDER BY rowid LIMIT 1''', (run['id'], run['session'])).fetchone()
            if message is None:
                raise KeyError(run['id'])
            db.execute('INSERT OR IGNORE INTO memory_command_runs(run) VALUES(?)', (run['id'],))
        if not path or action not in ('register', 'remember', 'forget', 'list') or (
            action in ('remember', 'forget') and (not separator or not 1 <= len(value) <= 800)
        ) or (action in ('register', 'list') and separator):
            return ('用法：/project register <目录>；/project remember <目录> :: <约定>；'
                    '/project list <目录>；/project forget <目录> :: <记忆 ID>。')
        owner = self._owner(run)
        ws = self.workspace_factory(run)
        if action == 'register':
            workspace, root = self._target(ws, path)
            if not workspace.get('id'):
                return '请先把目标目录放在一个已授权的 Workspace 内，再登记为项目。'
            ws.tree(path, max_depth=1, max_entries=1, include_hidden=False)
            with self.store.tx() as db:
                values = (owner['owner'], workspace['location_id'], str(root))
                db.execute('''INSERT OR IGNORE INTO memory_projects(id,owner,workspace,location,root)
                    VALUES(?,?,?,?,?)''', (uid(), values[0], workspace['id'], *values[1:]))
                project = db.execute('SELECT id FROM memory_projects WHERE owner=? AND location=? AND root=?',
                                     values).fetchone()
            return f"项目已登记，ID 为 {project['id']}。"
        project = self._match(ws, owner['owner'], path)
        if not project:
            return '这个目录没有匹配的项目。请先用 /project register 登记。'
        scope = dict(owner, project=project['id'])
        if action == 'remember':
            identifier = message['id']
            with self.store.tx() as db:
                db.execute('''INSERT OR IGNORE INTO memory_project_sources(id,project,session,run)
                    VALUES(?,?,?,?)''', (identifier, project['id'], run['session'], run['id']))
                origin = db.execute('SELECT project FROM memory_project_sources WHERE id=?', (identifier,)).fetchone()
                if origin['project'] != project['id']:
                    raise ValueError('A replay cannot change the source project')
            result = self.client.project_request('remember', scope, id=identifier, text=value)
            return f"已记住项目约定，ID 为 {identifier}。" if result['active'] else '这项记忆已被撤销。'
        if action == 'forget':
            if not self.store.query('SELECT 1 FROM memory_project_sources WHERE id=? AND project=?',
                                    (value, project['id'])):
                return '这个项目没有这条记忆。'
            self.client.project_request('forget', scope, id=value)
            return '这项项目记忆已撤销或原本就不存在。'
        hits = self.client.project_request('search', scope, query='', limit=25)['hits']
        hits = self._filter(scope, hits)
        return '\n'.join(f"{item['id']}  {item['text']}" for item in hits) or '这个项目尚无已确认的约定。'

    def _filter(self, scope, hits, *, run_id=None):
        if not hits:
            return []
        ids = [hit['id'] for hit in hits]
        marks = ','.join('?' for _ in ids)
        rows = self.store.query(f'''SELECT s.id,s.session,s.run,m.content,o.principal,mr.mode
            FROM memory_project_sources s
            JOIN messages m ON m.id=s.id AND m.session=s.session AND m.run=s.run AND m.role='user'
            JOIN memory_command_runs c ON c.run=s.run
            LEFT JOIN session_owners o ON o.session=s.session
            LEFT JOIN deployment_identity_mode mr ON mr.id=1
            WHERE s.project=? AND s.id IN ({marks})''', (scope['project'], *ids))
        sources = {}
        for row in rows:
            principal = row['principal']
            if principal is None and row['mode'] != 'users':
                principal = 'local-' + scope['source']
            if principal == scope['owner'] and row['run'] != run_id:
                _, _, fact = row['content'].strip().partition(' :: ')
                sources[row['id']] = fact.strip()
        return [hit for hit in hits if hit['id'] in sources and sources[hit['id']] == hit['text']]

    def execution(self, run, ws, thread, goal):
        return ProjectExecution(self, run, ws, thread, goal)


class ProjectExecution:
    def __init__(self, memory, run, workspace, thread, goal):
        self.memory, self.run, self.workspace, self.thread = memory, run, workspace, thread
        self.goal = goal

    def _scope(self):
        ws = self.workspace
        owner = self.memory._owner(self.run)
        paths = []
        locations = self.run.get('interaction_locations', ())
        if self.run.get('project_locations_unresolved'):
            return None
        for location in locations:
            if location.get('device_id') not in (None, ws.catalog.device_id, ws.workspace.get('device_id')):
                return None
            intent = location['intent']
            path = intent if Path(intent).is_absolute() or intent.startswith('workspace://') else (
                location.get('resolved_path') or intent
            )
            if location.get('workspace_id') and not Path(path).is_absolute() and not path.startswith('workspace://'):
                path = f"workspace://{location['workspace_id']}/{path}"
            paths.append(path)
        matches = [self.memory._match(ws, owner['owner'], path) for path in paths or ['.']]
        if not all(matches) or len({match['id'] for match in matches}) != 1:
            return None
        return dict(owner, project=matches[0]['id'])

    def _state(self, db, scope):
        row = db.execute('SELECT project,body FROM memory_project_threads WHERE thread=?',
                         (self.thread,)).fetchone()
        if row is None or row['project'] != scope['project']:
            return None
        return json.loads(row['body'])

    def _save(self, db, state):
        db.execute('UPDATE memory_project_threads SET body=? WHERE thread=?', (json.dumps(state), self.thread))

    def _search(self, scope, query, limit):
        hits = self.memory.client.project_request('search', scope, query=query, limit=limit)['hits']
        return self.memory._filter(scope, hits, run_id=self.run['id'])

    @staticmethod
    def _handle(hit):
        return {key: hit[key] for key in ('id', 'version')}

    def _initial_selection(self, scope):
        with self.memory.store.snapshot() as db:
            state = self._state(db, scope)
        if state is not None and state['auto'] is not None:
            return
        hits = self._search(scope, self.goal[:1024], 4) if self.goal else []
        with self.memory.store.tx() as db:
            db.execute('''INSERT OR IGNORE INTO memory_project_threads(thread,project,body)
                VALUES(?,?,?)''', (self.thread, scope['project'], json.dumps(_EMPTY)))
            state = self._state(db, scope)
            if state is not None and state['auto'] is None:
                state['auto'] = [self._handle(hit) for hit in hits]
                self._save(db, state)

    def search(self, query, limit):
        scope = self._scope()
        if not scope:
            return {'hits': [], 'status': 'project_unavailable'}
        self._initial_selection(scope)
        digest = hashlib.sha256(query.casefold().encode()).hexdigest()
        with self.memory.store.tx() as db:
            state = self._state(db, scope)
            if state is None:
                return {'hits': [], 'status': 'project_unavailable'}
            searches = state['searches']
            cached = searches.get(digest)
            if cached is None:
                if len(searches) >= 4:
                    return {'hits': [], 'status': 'query_limit'}
                searches[digest] = []
                self._save(db, state)
        if cached is not None:
            live = self._current(scope, cached) if cached else {}
            hits = [ref for ref in cached if live.get(ref['id'], {}).get('version') == ref['version']]
            return {'hits': hits[:limit], 'status': 'previous_query'}
        hits = [self._handle(hit) for hit in self._search(scope, query, limit)]
        with self.memory.store.tx() as db:
            state = self._state(db, scope)
            state['searches'][digest] = hits
            self._save(db, state)
        return {'hits': hits, 'status': 'ready'}

    def _current(self, scope, refs):
        hits = self.memory.client.project_request('read', scope, ids=list(dict.fromkeys(ref['id'] for ref in refs)))['hits']
        return {hit['id']: hit for hit in self.memory._filter(scope, hits, run_id=self.run['id'])}

    def read(self, ref, version, offset, limit):
        scope = self._scope()
        if not scope:
            return {'status': 'unavailable'}
        with self.memory.store.snapshot() as db:
            state = self._state(db, scope)
        if state is None or not any(
            match['id'] == ref and match['version'] == version
            for hits in state['searches'].values() for match in hits
        ):
            return {'status': 'unavailable'}
        item = self._current(scope, [{'id': ref}]).get(ref)
        if not item or item['version'] != version or offset >= len(item['text']):
            return {'status': 'unavailable'}
        with self.memory.store.tx() as db:
            state = self._state(db, scope)
            if state['read_count'] >= 8 or (ref not in state['reads'] and len(state['reads']) >= 4):
                return {'status': 'read_limit'}
            state['read_count'] += 1
            state['reads'][ref] = dict(id=ref, version=version, offset=offset, limit=limit)
            self._save(db, state)
        return {'status': 'queued_for_context', 'id': ref, 'version': version,
                'offset': offset, 'has_more': offset + limit < len(item['text'])}

    def current(self):
        scope = self._scope()
        if not scope:
            return []
        self._initial_selection(scope)
        with self.memory.store.snapshot() as db:
            state = self._state(db, scope)
        if state is None:
            return []
        reads = state['reads']
        refs = list(reads.values()) + [ref for ref in state['auto'] if ref['id'] not in reads]
        if not refs:
            return []
        live = self._current(scope, refs)
        result = []
        for ref in refs:
            item = live.get(ref['id'])
            if item and item['version'] == ref['version']:
                offset = ref.get('offset', 0)
                text = item['text'][offset:offset + ref.get('limit', 400)]
                result.append(dict(self._handle(item), text=text, offset=offset, project=scope['project'],
                                   mode='active' if ref['id'] in reads else 'automatic', source_kind='user_message'))
        return result

    def record(self, chosen, used_tokens=0):
        selected = [{key: item[key] for key in ('id', 'version', 'mode', 'offset')} for item in chosen]
        query = 'SELECT body FROM memory_project_threads WHERE thread=?'
        rows = self.memory.store.query(query, (self.thread,))
        if not rows:
            return
        previous = json.loads(rows[0]['body'])
        if previous['injected'] == selected and previous.get('used_tokens', 0) == used_tokens:
            return
        with self.memory.store.tx() as db:
            state = json.loads(db.execute(query, (self.thread,)).fetchone()['body'])
            state['injected'] = selected
            state['used_tokens'] = used_tokens
            self._save(db, state)
