import os

from artorias_runtime.integrations.memory.sources import ScopeResolver

from ..client import SearchClient
from ..conversation import OWNER_TASKS, owner_partition
from ..models import Scope, TextIndex
from ..outbox import OutboxTextIndex
from .projection import COLLECTION, PROJECTION_VERSION, project
from .recall import recall_candidates


class TaskSearch:
    def __init__(self, store, index: TextIndex | None = None):
        self.store = store
        if index is not None:
            self.index = index
        elif os.getenv('ARTORIAS_MEMORY_MODE', 'remote') == 'embedded':
            from ..embedded import EmbeddedTextIndex
            self.index = EmbeddedTextIndex()
        elif os.getenv('ARTORIAS_MEMORY_MODE', 'remote') == 'remote':
            self.index = OutboxTextIndex(SearchClient())
        else:
            raise ValueError('ARTORIAS_MEMORY_MODE must be remote or embedded')

    def prepare(self, *, force=False, collection=COLLECTION) -> int | None:
        with self.store.tx() as conn:
            self.index.initialize(conn)
            if force or not self.index.is_current(conn, collection, PROJECTION_VERSION):
                def documents():
                    partitions = {}
                    cursor = conn.execute('SELECT * FROM tasks ORDER BY rowid')
                    while rows := cursor.fetchmany(200):
                        for row in rows:
                            session = row['session']
                            if session not in partitions:
                                partitions[session] = session if collection == COLLECTION else self._owner(conn, session)
                            if partitions[session] is not None:
                                yield partitions[session], project(row)
                return self.index.rebuild(conn, collection, documents(), projection_version=PROJECTION_VERSION)
        return None

    def update(self, conn, task_id):
        row = conn.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
        document = project(row)
        result = self.index.upsert(conn, Scope(COLLECTION, row['session']), [document],
                                   projection_version=PROJECTION_VERSION)
        if self.index.is_current(conn, OWNER_TASKS, PROJECTION_VERSION):
            partition = self._owner(conn, row['session'])
            if partition is not None:
                self.index.upsert(conn, Scope(OWNER_TASKS, partition), [document], projection_version=PROJECTION_VERSION)
        return result

    @staticmethod
    def _owner(conn, session):
        try:
            return owner_partition(ScopeResolver.session(conn, session))
        except KeyError:
            return None

    def candidates(self, session, text):
        return recall_candidates(self.store, self.index, session, text)
